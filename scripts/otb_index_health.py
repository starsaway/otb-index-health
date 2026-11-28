#!/usr/bin/env python3
"""otb-index-health: OpenTenBase 分布式索引与统计信息只读体检 CLI。

设计要点
--------
* 只读：所有 SQL 都在 ``BEGIN TRANSACTION READ ONLY`` 中执行，并设置 statement_timeout /
  lock_timeout；工具只输出建议的修复 SQL，从不执行。
* 分布式：OpenTenBase 的 CN 只存元数据，索引扫描计数、存活行数、统计信息都在 DN 上。
  工具先从 CN 读取 DN 列表与表/索引元数据，再逐个 DN 采集运行时统计并汇总。
* 采集方式：
    - ``direct``（默认）：直接连接每个 DN 的 host:port（来自 pgxc_node），只需要 pg_monitor 级权限；
    - ``execute-direct``：通过 CN 执行 ``EXECUTE DIRECT ON (dn)``，需要超级用户，适合 DN 端口不可达的环境。
* 零第三方依赖：仅使用 Python 标准库，调用本机 ``psql`` 客户端。

退出码
------
0 = 无 warning/critical 发现；1 = 有 warning；2 = 有 critical；3 = 使用或连接错误。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "0.1.0"

EXIT_OK, EXIT_WARNING, EXIT_CRITICAL, EXIT_ERROR = 0, 1, 2, 3
SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}
ALL_CHECKS = (
    "invalid-index",
    "unused-index",
    "redundant-index",
    "too-many-indexes",
    "stale-stats",
    "missing-stats",
)

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")
NODE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
DEFAULT_EXCLUDED_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")


class ToolError(Exception):
    """可预期的使用或连接错误，转换为 exit code 3。"""


# --------------------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------------------

def quote_ident(name: str) -> str:
    """与 PostgreSQL quote_ident 等价：总是加双引号并转义内部双引号。"""
    return '"' + name.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def qualified(schema: str, name: str) -> str:
    return f"{quote_ident(schema)}.{quote_ident(name)}"


def validate_ident(value: str, what: str) -> str:
    if not IDENT_RE.match(value):
        raise ToolError(f"非法的{what}：{value!r}（只允许字母、数字、下划线、$，且不以数字开头）")
    return value


def parse_table_arg(value: str) -> Tuple[str, str]:
    if "." in value:
        schema, table = value.split(".", 1)
    else:
        schema, table = "public", value
    return validate_ident(schema, "schema 名"), validate_ident(table, "表名")


def human_bytes(n: Optional[int]) -> str:
    if n is None:
        return "-"
    size = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_pg_ts(value: Optional[str]) -> Optional[_dt.datetime]:
    """解析 json 中的 timestamptz，如 2026-11-25T21:41:01.792386+08:00。"""
    if not value:
        return None
    text = value.strip()
    m = re.match(r"^(.*[+-]\d{2})$", text)  # +08 -> +08:00
    if m:
        text = m.group(1) + ":00"
    text = text.replace(" ", "T", 1)
    # Python 3.11 之前的 fromisoformat 只接受 3 位或 6 位小数秒，而 PostgreSQL 输出 1~6 位（如 .6279）
    text = re.sub(r"\.(\d{1,6})(?=[+-]|$)", lambda m: "." + m.group(1).ljust(6, "0"), text)
    try:
        return _dt.datetime.fromisoformat(text)
    except ValueError:
        return None


# --------------------------------------------------------------------------------------
# 数据访问层
# --------------------------------------------------------------------------------------

@dataclass
class Target:
    host: str
    port: int
    user: str
    dbname: str
    label: str = "cn"


Runner = Callable[[Target, str], Any]


class PsqlRunner:
    """通过 psql 子进程执行只读 SQL，返回 SQL 最后一条 SELECT 输出的 JSON。

    psql 命令可以通过 ``--psql-cmd`` 定制，例如经 docker exec 调用容器内的 psql。
    口令只从 PGPASSWORD / ~/.pgpass 读取，工具本身不接受口令参数，避免出现在进程列表或日志里。
    """

    def __init__(self, psql_cmd: Sequence[str], statement_timeout_ms: int, connect_timeout_s: int,
                 process_timeout_s: int, trace: Optional[List[Dict[str, Any]]] = None):
        self.psql_cmd = list(psql_cmd)
        self.statement_timeout_ms = statement_timeout_ms
        self.connect_timeout_s = connect_timeout_s
        self.process_timeout_s = process_timeout_s
        self.trace = trace

    def build_script(self, sql: str) -> str:
        return (
            "\\set ON_ERROR_STOP on\n"
            "BEGIN TRANSACTION READ ONLY;\n"
            f"SET LOCAL statement_timeout = {int(self.statement_timeout_ms)};\n"
            "SET LOCAL lock_timeout = 1000;\n"
            f"{sql.strip().rstrip(';')};\n"
            "COMMIT;\n"
        )

    def __call__(self, target: Target, sql: str) -> Any:
        conninfo = (
            f"host={target.host} port={target.port} user={target.user} dbname={target.dbname} "
            f"connect_timeout={self.connect_timeout_s} application_name=otb-index-health"
        )
        cmd = self.psql_cmd + [conninfo, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]
        try:
            proc = subprocess.run(cmd, input=self.build_script(sql), capture_output=True, text=True,
                                  timeout=self.process_timeout_s)
        except FileNotFoundError as exc:
            raise ToolError(f"找不到 psql 命令：{self.psql_cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolError(f"{target.label}：psql 超过 {self.process_timeout_s}s 未返回") from exc
        if self.trace is not None:
            self.trace.append({"node": target.label, "returncode": proc.returncode})
        if proc.returncode != 0:
            err = _first_error_line(proc.stderr)
            raise ToolError(f"{target.label}（{target.host}:{target.port}）查询失败：{err}")
        out = proc.stdout.strip()
        if not out:
            return []
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise ToolError(f"{target.label}：无法解析 psql 输出为 JSON：{out[:200]!r}") from exc


def _first_error_line(stderr: str) -> str:
    for line in stderr.splitlines():
        if "ERROR" in line or "FATAL" in line or "could not" in line or "error" in line.lower():
            return line.strip()
    return stderr.strip().splitlines()[-1] if stderr.strip() else "未知错误"


def json_query(select_sql: str) -> str:
    """把一条 SELECT 包装成返回单个 JSON 数组的查询。"""
    return f"SELECT coalesce(json_agg(q), '[]'::json)::text FROM ({select_sql}) q"


# --------------------------------------------------------------------------------------
# SQL
# --------------------------------------------------------------------------------------

SQL_NODES = json_query(
    "SELECT node_name, node_type, node_host, node_port FROM pgxc_node "
    "WHERE node_type IN ('C','D') ORDER BY node_type, node_name"
)

SQL_CN_INFO = json_query(
    "SELECT version() AS version, current_database() AS dbname, current_user AS user_name, "
    "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS is_superuser, "
    "pg_postmaster_start_time() AS started_at, now() AS now"
)


def sql_tables(schema_filter: str) -> str:
    return json_query(f"""
SELECT c.oid::bigint AS oid, n.nspname AS schema, c.relname AS name, c.relkind::text AS relkind,
       c.relispartition AS is_partition,
       x.pclocatortype::text AS locator,
       array(SELECT a.attname::text FROM unnest(x.discolnums::int2[]) WITH ORDINALITY k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum ORDER BY k.ord) AS dist_cols
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pgxc_class x ON x.pcrelid = c.oid
WHERE c.relkind IN ('r','p','m') AND {schema_filter}
ORDER BY 2, 3""")


def sql_indexes(schema_filter: str) -> str:
    return json_query(f"""
SELECT i.indexrelid::bigint AS oid, i.indrelid::bigint AS table_oid,
       n.nspname AS schema, t.relname AS table_name, c.relname AS name,
       am.amname AS am, i.indisunique AS is_unique, i.indisprimary AS is_primary,
       i.indisvalid AS is_valid, i.indisready AS is_ready,
       (con.oid IS NOT NULL) AS backs_constraint,
       i.indkey::text AS indkey, i.indclass::text AS indclass, i.indcollation::text AS indcollation,
       i.indoption::text AS indoption,
       pg_get_expr(i.indexprs, i.indrelid) AS exprs,
       pg_get_expr(i.indpred, i.indrelid) AS predicate,
       array(SELECT CASE WHEN i.indkey[s] = 0 THEN '<expr>' ELSE a.attname::text END
             FROM generate_subscripts(i.indkey, 1) s
             LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[s]
             ORDER BY s) AS columns,
       pg_get_indexdef(i.indexrelid) AS definition
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
JOIN pg_am am ON am.oid = c.relam
LEFT JOIN pg_constraint con ON con.conindid = i.indexrelid AND con.contype IN ('p','u','x')
WHERE t.relkind IN ('r','p','m') AND {schema_filter}
ORDER BY 3, 4, 5""")


def sql_dn_index_stats(schema_filter: str) -> str:
    return json_query(f"""
SELECT s.indexrelid::bigint AS oid, s.schemaname::text AS schema, s.indexrelname::text AS name,
       s.idx_scan, s.idx_tup_read, s.idx_tup_fetch,
       pg_relation_size(s.indexrelid) AS size_bytes,
       i.indisvalid AS is_valid, i.indisready AS is_ready
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
JOIN pg_namespace n ON n.nspname = s.schemaname
WHERE {schema_filter}""")


def sql_dn_table_stats(schema_filter: str, raw_stats: bool = False) -> str:
    """raw_stats=True 时读 pg_statistic（仅超级用户可读，不受表权限过滤）；否则读 pg_stats。"""
    raw = ("(SELECT count(*) FROM pg_statistic st WHERE st.starelid = c.oid)" if raw_stats else "NULL::bigint")
    return json_query(f"""
SELECT s.relid::bigint AS oid, s.schemaname::text AS schema, s.relname::text AS name,
       s.n_live_tup, s.n_dead_tup, s.n_mod_since_analyze,
       s.last_analyze, s.last_autoanalyze,
       c.reltuples::float8 AS reltuples, c.relpages,
       (pg_relation_size(c.oid) / current_setting('block_size')::int) AS cur_pages,
       pg_relation_size(c.oid) AS size_bytes,
       has_table_privilege(c.oid, 'SELECT') AS can_read_stats,
       {raw} AS stats_cols_raw,
       (SELECT count(*) FROM pg_stats ps WHERE ps.schemaname = s.schemaname AND ps.tablename = s.relname) AS stats_cols
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {schema_filter}""")


SQL_DN_INFO = json_query(
    "SELECT pg_postmaster_start_time() AS started_at, "
    "(SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()) AS stats_reset, "
    "now() AS now, current_setting('autovacuum') AS autovacuum"
)


def schema_filter_sql(schemas: Sequence[str], alias: str = "n") -> str:
    if schemas:
        lits = ", ".join(quote_literal(s) for s in schemas)
        return f"{alias}.nspname IN ({lits})"
    lits = ", ".join(quote_literal(s) for s in DEFAULT_EXCLUDED_SCHEMAS)
    return f"{alias}.nspname NOT IN ({lits}) AND {alias}.nspname !~ '^pg_'"


def wrap_execute_direct(node: str, sql: str) -> str:
    if not NODE_RE.match(node):
        raise ToolError(f"非法的节点名：{node!r}")
    return f"EXECUTE DIRECT ON ({node}) {quote_literal(sql)}"


# --------------------------------------------------------------------------------------
# 采集
# --------------------------------------------------------------------------------------

@dataclass
class Snapshot:
    cn: Dict[str, Any]
    nodes: List[Dict[str, Any]]
    tables: List[Dict[str, Any]]
    indexes: List[Dict[str, Any]]
    dn_index_stats: Dict[str, Dict[int, Dict[str, Any]]]
    dn_table_stats: Dict[str, Dict[int, Dict[str, Any]]]
    dn_info: Dict[str, Dict[str, Any]]
    errors: List[Dict[str, str]] = field(default_factory=list)
    mode: str = "direct"

    def to_json(self) -> Dict[str, Any]:
        return {
            "cn": self.cn, "nodes": self.nodes, "tables": self.tables, "indexes": self.indexes,
            "dn_index_stats": {k: list(v.values()) for k, v in self.dn_index_stats.items()},
            "dn_table_stats": {k: list(v.values()) for k, v in self.dn_table_stats.items()},
            "dn_info": self.dn_info, "errors": self.errors, "mode": self.mode,
        }

    @classmethod
    def from_json(cls, data: Dict[str, Any]) -> "Snapshot":
        return cls(
            cn=data["cn"], nodes=data["nodes"], tables=data["tables"], indexes=data["indexes"],
            dn_index_stats={k: {int(r["oid"]): r for r in v} for k, v in data["dn_index_stats"].items()},
            dn_table_stats={k: {int(r["oid"]): r for r in v} for k, v in data["dn_table_stats"].items()},
            dn_info=data["dn_info"], errors=data.get("errors", []), mode=data.get("mode", "replay"),
        )


def remap_by_name(rows: Sequence[Dict[str, Any]], keys: Dict[Tuple[str, str], int]) -> Dict[int, Dict[str, Any]]:
    """把 DN 上的统计行按 (schema, name) 对应到 CN 的 OID；CN 上没有的对象丢弃。"""
    out: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        cn_oid = keys.get((r.get("schema"), r.get("name")))
        if cn_oid is not None:
            out[cn_oid] = dict(r, oid=cn_oid, dn_oid=r.get("oid"))
    return out


def collect(runner: Runner, cn: Target, mode: str, schemas: Sequence[str],
            dn_host_override: Optional[Dict[str, str]] = None) -> Snapshot:
    cn_info_rows = runner(cn, SQL_CN_INFO)
    cn_info = cn_info_rows[0] if cn_info_rows else {}
    nodes = runner(cn, SQL_NODES)
    dns = [n for n in nodes if n["node_type"] == "D"]
    if not dns:
        raise ToolError("pgxc_node 中没有数据节点（node_type='D'），确认连接的是 OpenTenBase CN")
    if mode == "execute-direct" and not cn_info.get("is_superuser"):
        raise ToolError("execute-direct 模式需要超级用户（OpenTenBase 报错 must be superuser to use EXECUTE DIRECT）；"
                        "请改用默认的 --mode direct")

    filt = schema_filter_sql(schemas)
    tables = runner(cn, sql_tables(filt))
    indexes = runner(cn, sql_indexes(filt))

    # CN 与各 DN 上同一对象的 OID 不一定相同（各节点独立分配），所以按 schema + 名字关联，
    # 再统一换成 CN 上的 OID 作为键
    table_keys = {(t["schema"], t["name"]): int(t["oid"]) for t in tables}
    index_keys = {(i["schema"], i["name"]): int(i["oid"]) for i in indexes}
    snap = Snapshot(cn=cn_info, nodes=nodes, tables=tables, indexes=indexes,
                    dn_index_stats={}, dn_table_stats={}, dn_info={}, mode=mode)
    for dn in dns:
        name = dn["node_name"]
        try:
            if mode == "direct":
                host = (dn_host_override or {}).get(name, dn["node_host"])
                target = Target(host=host, port=int(dn["node_port"]), user=cn.user, dbname=cn.dbname, label=name)
                q = lambda sql, t=target: runner(t, sql)  # noqa: E731
            else:
                via_cn = Target(cn.host, cn.port, cn.user, cn.dbname, label=name)
                q = lambda sql, t=via_cn, n=name: runner(t, wrap_execute_direct(n, sql))  # noqa: E731
            info = q(SQL_DN_INFO)
            snap.dn_info[name] = info[0] if info else {}
            snap.dn_index_stats[name] = remap_by_name(q(sql_dn_index_stats(filt)), index_keys)
            snap.dn_table_stats[name] = remap_by_name(
                q(sql_dn_table_stats(filt, bool(cn_info.get("is_superuser")))), table_keys)
        except ToolError as exc:
            snap.errors.append({"node": name, "error": str(exc)})
    if len(snap.errors) == len(dns):
        raise ToolError("所有 DN 都采集失败：" + "; ".join(e["error"] for e in snap.errors))
    return snap


# --------------------------------------------------------------------------------------
# 分析
# --------------------------------------------------------------------------------------

@dataclass
class Options:
    checks: Tuple[str, ...] = ALL_CHECKS
    min_stats_age_hours: float = 24.0
    min_index_bytes: int = 1024 * 1024
    max_indexes: int = 6
    stale_ratio: float = 0.2
    min_rows: int = 1000
    table: Optional[Tuple[str, str]] = None


def _finding(check: str, severity: str, obj: str, summary: str, evidence: Dict[str, Any],
             recommendation: str, sql: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"check": check, "severity": severity, "object": obj, "summary": summary,
            "evidence": evidence, "recommendation": recommendation, "suggested_sql": sql or []}


def _table_key(row: Dict[str, Any]) -> Tuple[str, str]:
    return row["schema"], row.get("table_name") or row["name"]


def _key_signature(idx: Dict[str, Any]) -> Tuple[Tuple[str, ...], str, str, str, str]:
    """用于判断两个索引“键完全相同”：列、opclass、collation、排序选项、表达式。"""
    keys = tuple(idx["indkey"].split())
    return (keys, idx["indclass"], idx["indcollation"], idx.get("indoption") or "", idx.get("exprs") or "")


def _is_prefix(short: Dict[str, Any], long: Dict[str, Any]) -> bool:
    s_keys, l_keys = short["indkey"].split(), long["indkey"].split()
    if len(s_keys) >= len(l_keys) or "0" in s_keys:
        return False
    n = len(s_keys)
    return (s_keys == l_keys[:n]
            and short["indclass"].split() == long["indclass"].split()[:n]
            and short["indcollation"].split() == long["indcollation"].split()[:n]
            and (short.get("indoption") or "").split() == (long.get("indoption") or "").split()[:n])


def analyze(snap: Snapshot, opts: Options) -> Dict[str, Any]:
    dn_names = [n["node_name"] for n in snap.nodes if n["node_type"] == "D" and n["node_name"] in snap.dn_index_stats]
    tables = {int(t["oid"]): t for t in snap.tables}
    indexes = list(snap.indexes)
    if opts.table:
        indexes = [i for i in indexes if (i["schema"], i["table_name"]) == opts.table]
        tables = {k: v for k, v in tables.items() if (v["schema"], v["name"]) == opts.table}
        if not tables:
            raise ToolError(f"未找到表 {opts.table[0]}.{opts.table[1]}")

    # 每个索引在各 DN 上的汇总
    per_index: Dict[int, Dict[str, Any]] = {}
    for idx in indexes:
        oid = int(idx["oid"])
        per_dn = {dn: snap.dn_index_stats[dn].get(oid) for dn in dn_names}
        present = {dn: r for dn, r in per_dn.items() if r is not None}
        per_index[oid] = {
            "idx_scan": sum(int(r["idx_scan"] or 0) for r in present.values()),
            "size_bytes": sum(int(r["size_bytes"] or 0) for r in present.values()),
            "per_dn": {dn: (None if r is None else {"idx_scan": r["idx_scan"], "size_bytes": r["size_bytes"],
                                                    "is_valid": r["is_valid"], "is_ready": r["is_ready"]})
                       for dn, r in per_dn.items()},
            "invalid_on": sorted(dn for dn, r in present.items() if not r["is_valid"]),
            "missing_on": sorted(dn for dn, r in per_dn.items() if r is None),
        }

    findings: List[Dict[str, Any]] = []
    checks = set(opts.checks)

    # 统计窗口：取各 DN 的“统计开始时间”中最晚的一个（max(stats_reset, postmaster_start)）
    window_hours = None
    windows = []
    for dn in dn_names:
        info = snap.dn_info.get(dn, {})
        starts = [parse_pg_ts(info.get("started_at")), parse_pg_ts(info.get("stats_reset"))]
        starts = [s for s in starts if s]
        now = parse_pg_ts(info.get("now"))
        if starts and now:
            windows.append((now - max(starts)).total_seconds() / 3600.0)
    if windows:
        window_hours = round(min(windows), 2)

    if "invalid-index" in checks:
        for idx in indexes:
            agg = per_index[int(idx["oid"])]
            invalid_cn = not idx["is_valid"]
            if invalid_cn or agg["invalid_on"]:
                name = qualified(idx["schema"], idx["name"])
                findings.append(_finding(
                    "invalid-index", "critical", f'{idx["schema"]}.{idx["name"]}',
                    "INVALID 索引：查询不能使用，但仍可能在写入时被维护；通常是 CREATE INDEX CONCURRENTLY 失败的残留",
                    {"table": f'{idx["schema"]}.{idx["table_name"]}', "cn_is_valid": idx["is_valid"],
                     "cn_is_ready": idx["is_ready"], "invalid_on_dn": agg["invalid_on"],
                     "per_dn": agg["per_dn"], "definition": idx["definition"]},
                    "确认失败原因（如唯一键存在重复值）后删除，需要时再用 CONCURRENTLY 重建",
                    [f"DROP INDEX CONCURRENTLY IF EXISTS {name};",
                     f"-- 修正数据后按需重建：{_concurrently(idx['definition'])};"]))

    if "unused-index" in checks:
        too_short = window_hours is not None and window_hours < opts.min_stats_age_hours
        partial = sorted(e["node"] for e in snap.errors)
        for idx in indexes:
            agg = per_index[int(idx["oid"])]
            if not idx["is_valid"] or agg["invalid_on"]:
                continue
            if idx["is_primary"] or idx["backs_constraint"]:
                continue
            if agg["idx_scan"] == 0 and agg["size_bytes"] >= opts.min_index_bytes:
                severity = "info" if (too_short or partial) else "warning"
                if partial:
                    note = f"DN {', '.join(partial)} 采集失败，未计入它们的扫描次数，结论仅供参考"
                elif too_short:
                    note = f"统计窗口只有 {window_hours} 小时，低于 {opts.min_stats_age_hours} 小时，结论仅供参考"
                else:
                    note = "统计窗口足够，可考虑删除"
                findings.append(_finding(
                    "unused-index", severity, f'{idx["schema"]}.{idx["name"]}',
                    f"所有 DN 上 idx_scan 均为 0（{human_bytes(agg['size_bytes'])}）；{note}",
                    {"table": f'{idx["schema"]}.{idx["table_name"]}', "idx_scan_total": 0,
                     "size_bytes": agg["size_bytes"], "per_dn": agg["per_dn"],
                     "stats_window_hours": window_hours, "unique": idx["is_unique"],
                     "definition": idx["definition"]},
                    "覆盖完整业务周期后再确认；唯一索引即使未被扫描也在承担约束，删除前确认业务不依赖其唯一性"
                    if idx["is_unique"] else "覆盖完整业务周期（含月结、报表）后再确认，删除前保留建索引语句以便回滚",
                    [f"DROP INDEX CONCURRENTLY IF EXISTS {qualified(idx['schema'], idx['name'])};",
                     f"-- 回滚：{_concurrently(idx['definition'])};"]))

    if "redundant-index" in checks:
        by_table: Dict[int, List[Dict[str, Any]]] = {}
        for idx in indexes:
            if idx["is_valid"] and not per_index[int(idx["oid"])]["invalid_on"] and idx["am"] == "btree":
                by_table.setdefault(int(idx["table_oid"]), []).append(idx)
        for tbl_idx in by_table.values():
            reported = set()
            for a in tbl_idx:
                for b in tbl_idx:
                    if a is b or (a["oid"], b["oid"]) in reported:
                        continue
                    if (a.get("predicate") or "") != (b.get("predicate") or ""):
                        continue
                    same = _key_signature(a) == _key_signature(b)
                    if same and int(a["oid"]) > int(b["oid"]):
                        continue  # 相同键只报一次
                    if same:
                        drop, keep = _pick_drop(a, b)
                        reason = "两个索引的键列、操作符类、排序规则完全相同"
                    elif _is_prefix(a, b) and not a["is_unique"]:
                        drop, keep = a, b
                        reason = "前者的键列是后者的最左前缀，后者可以覆盖前者的查询"
                    else:
                        continue
                    if drop is None:
                        continue
                    reported.add((a["oid"], b["oid"]))
                    reported.add((b["oid"], a["oid"]))
                    findings.append(_finding(
                        "redundant-index", "warning", f'{drop["schema"]}.{drop["name"]}',
                        f'与 {keep["name"]} 冗余：{reason}',
                        {"table": f'{drop["schema"]}.{drop["table_name"]}',
                         "redundant": {"name": drop["name"], "columns": drop["columns"], "definition": drop["definition"],
                                       "idx_scan_total": per_index[int(drop["oid"])]["idx_scan"],
                                       "size_bytes": per_index[int(drop["oid"])]["size_bytes"]},
                         "kept": {"name": keep["name"], "columns": keep["columns"], "definition": keep["definition"],
                                  "idx_scan_total": per_index[int(keep["oid"])]["idx_scan"]}},
                        "删除冗余索引以减少写入放大；若冗余索引支撑约束，先改约束再删",
                        [f"DROP INDEX CONCURRENTLY IF EXISTS {qualified(drop['schema'], drop['name'])};"
                         if not drop["backs_constraint"] else
                         f"-- {drop['name']} 支撑约束，需 ALTER TABLE ... DROP CONSTRAINT，请人工评估",
                         f"-- 回滚：{_concurrently(drop['definition'])};"]))

    if "too-many-indexes" in checks:
        counts: Dict[int, List[Dict[str, Any]]] = {}
        for idx in indexes:
            counts.setdefault(int(idx["table_oid"]), []).append(idx)
        for toid, lst in counts.items():
            if len(lst) > opts.max_indexes:
                t = tables.get(toid)
                if not t:
                    continue
                findings.append(_finding(
                    "too-many-indexes", "warning", f'{t["schema"]}.{t["name"]}',
                    f"单表 {len(lst)} 个索引，超过建议上限 {opts.max_indexes}；每次写入要维护全部索引",
                    {"index_count": len(lst), "limit": opts.max_indexes,
                     "indexes": [{"name": i["name"], "idx_scan_total": per_index[int(i['oid'])]["idx_scan"],
                                  "size_bytes": per_index[int(i['oid'])]["size_bytes"]} for i in lst]},
                    "结合 unused-index / redundant-index 的结果优先删除未使用和冗余的索引", []))

    skipped: List[Dict[str, str]] = []
    if "stale-stats" in checks or "missing-stats" in checks:
        for toid, t in tables.items():
            if t["relkind"] == "p":
                continue  # 分区父表本身没有数据，检查子表
            per_dn = {dn: snap.dn_table_stats[dn].get(toid) for dn in dn_names}
            present = {dn: r for dn, r in per_dn.items() if r is not None}
            if not present:
                continue
            obj = f'{t["schema"]}.{t["name"]}'
            # 行数估计：pg_stat 计数在非正常停机后会清零，所以同时参考持久化的 reltuples
            est_rows = sum(max(int(r["n_live_tup"] or 0), int(float(r["reltuples"]))) for r in present.values())
            live = sum(int(r["n_live_tup"] or 0) for r in present.values())
            mods = sum(int(r["n_mod_since_analyze"] or 0) for r in present.values())
            # 列统计信息是否存在：以 pg_statistic 为准（持久化，不受统计计数清零影响）
            no_colstats = [dn for dn, r in present.items()
                           if int(r["cur_pages"] or 0) > 0 and _colstats(r) == 0]
            # TRUNCATE 后重新装数：reltuples 被重置为 -1，但旧的列统计信息还在
            reset = [dn for dn, r in present.items()
                     if float(r["reltuples"]) < 0 and int(r["cur_pages"] or 0) > 0 and dn not in no_colstats]
            unknown = [dn for dn, r in present.items() if _colstats(r) is None]
            evidence = {"rows_estimate_total": est_rows, "n_live_tup_total": live, "n_mod_since_analyze_total": mods,
                        "per_dn": {dn: (None if r is None else {k: r.get(k) for k in (
                            "n_live_tup", "n_mod_since_analyze", "last_analyze", "last_autoanalyze",
                            "reltuples", "relpages", "cur_pages", "stats_cols")}) for dn, r in per_dn.items()}}
            fix = [f"ANALYZE {qualified(t['schema'], t['name'])};"]
            if unknown:
                skipped.append({"object": obj, "reason": f"当前用户无权读取 DN {', '.join(unknown)} 上的列统计信息"})
                continue
            big_enough = est_rows >= opts.min_rows or bool(reset)
            if "missing-stats" in checks and big_enough and no_colstats:
                findings.append(_finding(
                    "missing-stats", "critical", obj,
                    f"约 {est_rows} 行数据，但 DN {', '.join(no_colstats)} 上没有任何列统计信息（从未 ANALYZE），"
                    "优化器只能用默认选择率估算",
                    evidence, "立即 ANALYZE；大批量导入后应把 ANALYZE 作为导入流程的最后一步", fix))
                continue
            if "stale-stats" in checks and big_enough:
                ratio = mods / live if live else 0.0
                inflated = _inflated_counters(present)
                if reset:
                    findings.append(_finding(
                        "stale-stats", "critical", obj,
                        f"DN {', '.join(reset)} 上 reltuples = -1 但已有数据页（典型场景：TRUNCATE 后重新装数未 ANALYZE），"
                        "旧的列统计信息仍在被使用",
                        evidence, "立即 ANALYZE", fix))
                elif ratio >= opts.stale_ratio and inflated:
                    evidence["counter_check"] = inflated
                    findings.append(_finding(
                        "stale-stats", "info", obj,
                        f"计数器显示上次 ANALYZE 后修改了 {ratio:.0%}，但 DN {', '.join(sorted(inflated))} 的 n_live_tup "
                        "明显大于按物理大小推算的行数，计数器可能被重复累加（该版本在同一会话写入后再 ANALYZE 时可复现）",
                        evidence, "结论不可靠，可在业务低峰单独执行一次 ANALYZE 使计数器归位", fix))
                elif ratio >= opts.stale_ratio:
                    findings.append(_finding(
                        "stale-stats", "warning", obj,
                        f"上次 ANALYZE 后修改了 {mods} 行，占存活行的 {ratio:.0%}（阈值 {opts.stale_ratio:.0%}）",
                        evidence, "执行 ANALYZE；若频繁出现，调低该表的 autovacuum_analyze_scale_factor", fix))

    for f in findings:
        f["evidence"]["stats_window_hours"] = window_hours
    findings.sort(key=lambda f: (-SEVERITY_ORDER[f["severity"]], f["check"], f["object"]))
    counts_by_sev = {s: sum(1 for f in findings if f["severity"] == s) for s in ("critical", "warning", "info")}
    status = "critical" if counts_by_sev["critical"] else "warning" if counts_by_sev["warning"] else "healthy"
    return {
        "tool": "otb-index-health", "version": __version__, "generated_at": now_iso(),
        "status": status, "summary": counts_by_sev,
        "cluster": {"cn_version": snap.cn.get("version"), "database": snap.cn.get("dbname"),
                    "user": snap.cn.get("user_name"), "mode": snap.mode,
                    "datanodes": dn_names, "stats_window_hours": window_hours,
                    "tables_checked": len(tables), "indexes_checked": len(indexes)},
        "errors": snap.errors,
        "skipped": skipped,
        "findings": findings,
    }


def _inflated_counters(present: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """返回 pg_stat 计数明显偏大的 DN。

    判据：表的物理页数自上次 ANALYZE 以来几乎没有增长，但 n_live_tup 却远大于 reltuples。
    在 V5.21.8 上，同一会话写入后紧接着 ANALYZE 会把写入计数重复累加一次，导致误报“统计信息过期”。
    """
    out = {}
    for dn, r in present.items():
        relpages, cur_pages = int(r["relpages"] or 0), int(r["cur_pages"] or 0)
        reltuples, live = float(r["reltuples"]), int(r["n_live_tup"] or 0)
        if relpages > 0 and reltuples > 0 and cur_pages <= relpages * 1.1 and live > reltuples * 1.5:
            out[dn] = {"n_live_tup": live, "reltuples": reltuples, "relpages": relpages, "cur_pages": cur_pages}
    return out


def _colstats(row: Dict[str, Any]) -> Optional[int]:
    """返回该 DN 上的列统计条数；无权读取时返回 None。"""
    if row.get("stats_cols_raw") is not None:
        return int(row["stats_cols_raw"])
    if row.get("can_read_stats") is False:
        return None
    return int(row.get("stats_cols") or 0)


def _concurrently(definition: str) -> str:
    return re.sub(r"^CREATE (UNIQUE )?INDEX ", lambda m: f"CREATE {m.group(1) or ''}INDEX CONCURRENTLY ",
                  definition, count=1)


def _pick_drop(a: Dict[str, Any], b: Dict[str, Any]):
    """两个键完全相同的索引里选一个删：保留主键/约束/唯一，否则保留 oid 小（先建）的。"""
    def rank(i):
        return (i["is_primary"], i["backs_constraint"], i["is_unique"], -int(i["oid"]))
    keep, drop = (a, b) if rank(a) >= rank(b) else (b, a)
    if drop["is_unique"] and not keep["is_unique"]:
        return None, None
    return drop, keep


def index_usage(snap: Snapshot, table: Optional[Tuple[str, str]]) -> Dict[str, Any]:
    dn_names = [n["node_name"] for n in snap.nodes if n["node_type"] == "D" and n["node_name"] in snap.dn_index_stats]
    rows = []
    for idx in snap.indexes:
        if table and (idx["schema"], idx["table_name"]) != table:
            continue
        oid = int(idx["oid"])
        per = {dn: snap.dn_index_stats[dn].get(oid) for dn in dn_names}
        rows.append({
            "table": f'{idx["schema"]}.{idx["table_name"]}', "index": idx["name"],
            "columns": idx["columns"], "unique": idx["is_unique"], "primary": idx["is_primary"],
            "idx_scan_total": sum(int(r["idx_scan"] or 0) for r in per.values() if r),
            "size_bytes": sum(int(r["size_bytes"] or 0) for r in per.values() if r),
            "per_dn": {dn: (r["idx_scan"] if r else None) for dn, r in per.items()},
        })
    rows.sort(key=lambda r: (r["table"], -r["idx_scan_total"], r["index"]))
    return {"tool": "otb-index-health", "version": __version__, "generated_at": now_iso(),
            "cluster": {"database": snap.cn.get("dbname"), "mode": snap.mode, "datanodes": dn_names},
            "errors": snap.errors, "indexes": rows}


# --------------------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------------------

def render_text(report: Dict[str, Any]) -> str:
    out = []
    c = report["cluster"]
    out.append(f"otb-index-health {report['version']}  {report['generated_at']}")
    out.append(f"数据库 {c.get('database')}  采集方式 {c.get('mode')}  DN {', '.join(c.get('datanodes', []))}")
    if "status" in report:
        out.append(f"统计窗口 {c.get('stats_window_hours')} 小时  表 {c.get('tables_checked')}  索引 {c.get('indexes_checked')}")
        s = report["summary"]
        out.append(f"结论 {report['status'].upper()}  critical={s['critical']} warning={s['warning']} info={s['info']}")
    for e in report.get("errors", []):
        out.append(f"[采集失败] {e['node']}: {e['error']}")
    if "findings" in report:
        for f in report["findings"]:
            out.append("")
            out.append(f"[{f['severity'].upper()}] {f['check']}  {f['object']}")
            out.append(f"  {f['summary']}")
            out.append(f"  建议：{f['recommendation']}")
            for sql in f["suggested_sql"]:
                out.append(f"    {sql}")
    if "indexes" in report:
        out.append("")
        out.append(f"{'table':<28} {'index':<32} {'scan':>7} {'size':>9}  per_dn")
        for r in report["indexes"]:
            per = " ".join(f"{k}={v}" for k, v in r["per_dn"].items())
            out.append(f"{r['table']:<28} {r['index']:<32} {r['idx_scan_total']:>7} {human_bytes(r['size_bytes']):>9}  {per}")
    return "\n".join(out)


def exit_code_for(report: Dict[str, Any]) -> int:
    if report.get("status") == "critical":
        return EXIT_CRITICAL
    if report.get("status") == "warning":
        return EXIT_WARNING
    return EXIT_OK


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="otb-index-health",
        description="OpenTenBase 分布式索引与统计信息只读体检（只给建议，不执行任何修改）")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        g = sp.add_argument_group("连接（默认取 PGHOST/PGPORT/PGUSER/PGDATABASE；口令只从 PGPASSWORD 或 ~/.pgpass 读取）")
        g.add_argument("--host", default=os.environ.get("PGHOST", "127.0.0.1"), help="CN 地址")
        g.add_argument("--port", type=int, default=int(os.environ.get("PGPORT", "11000")), help="CN 端口")
        g.add_argument("--user", default=os.environ.get("PGUSER", "opentenbase"))
        g.add_argument("--dbname", default=os.environ.get("PGDATABASE", "postgres"))
        g.add_argument("--mode", choices=("direct", "execute-direct"), default="direct",
                       help="DN 采集方式：direct 直连各 DN（默认，pg_monitor 即可）；execute-direct 经 CN 转发（需超级用户）")
        g.add_argument("--dn-host", action="append", default=[], metavar="DN=HOST",
                       help="覆盖 pgxc_node 里的 DN 地址，可重复，如 --dn-host dn0001=10.0.0.4")
        g.add_argument("--psql-cmd", default=os.environ.get("OTB_PSQL", "psql"),
                       help="psql 命令，可包含前缀，如 'docker exec -i otb-cn psql'（按 shell 规则拆分）")
        g.add_argument("--schema", action="append", default=[], help="只检查指定 schema，可重复")
        g.add_argument("--statement-timeout-ms", type=int, default=15000)
        g.add_argument("--connect-timeout", type=int, default=5)
        g.add_argument("--process-timeout", type=int, default=60)
        o = sp.add_argument_group("输出")
        o.add_argument("--format", choices=("json", "text"), default="json")
        o.add_argument("--save-snapshot", metavar="FILE", help="把原始采集结果保存为 JSON，便于离线复现")
        o.add_argument("--from-snapshot", metavar="FILE", help="不连接数据库，读取之前保存的快照离线分析")

    sp = sub.add_parser("check", help="运行体检并输出发现与修复建议")
    common(sp)
    sp.add_argument("--only", action="append", choices=ALL_CHECKS, help="只运行指定检查，可重复")
    sp.add_argument("--table", help="只检查一张表，如 public.orders")
    sp.add_argument("--min-stats-age-hours", type=float, default=24.0,
                    help="统计窗口低于该值时，unused-index 只报 info（默认 24）")
    sp.add_argument("--min-index-size-kb", type=int, default=1024, help="unused-index 忽略小于该值的索引（默认 1024）")
    sp.add_argument("--max-indexes", type=int, default=6, help="单表索引数上限（默认 6）")
    sp.add_argument("--stale-ratio", type=float, default=0.2, help="n_mod_since_analyze / n_live_tup 超过该值报 stale（默认 0.2）")
    sp.add_argument("--min-rows", type=int, default=1000, help="统计信息检查忽略行数少于该值的表（默认 1000）")

    sp = sub.add_parser("index-usage", help="列出每个索引在各 DN 上的扫描次数和大小（CN 上的 pg_stat 统计不可用）")
    common(sp)
    sp.add_argument("--table", help="只看一张表，如 public.orders")

    sp = sub.add_parser("doctor", help="检查连接、权限、DN 可达性和统计窗口")
    common(sp)
    return p


def _parse_dn_hosts(values: Iterable[str]) -> Dict[str, str]:
    out = {}
    for v in values:
        if "=" not in v:
            raise ToolError(f"--dn-host 需要 DN=HOST 格式：{v!r}")
        k, h = v.split("=", 1)
        if not NODE_RE.match(k) or not re.match(r"^[A-Za-z0-9_.:-]+$", h):
            raise ToolError(f"--dn-host 非法：{v!r}")
        out[k] = h
    return out


def _snapshot_from_args(args: argparse.Namespace, runner: Optional[Runner]) -> Snapshot:
    if args.from_snapshot:
        with open(args.from_snapshot, encoding="utf-8") as fh:
            return Snapshot.from_json(json.load(fh))
    for s in args.schema:
        validate_ident(s, "schema 名")
    validate_ident(args.user, "用户名")
    validate_ident(args.dbname, "数据库名")
    if not re.match(r"^[A-Za-z0-9_.:-]+$", args.host):
        raise ToolError(f"非法的 --host：{args.host!r}")
    if runner is None:
        runner = PsqlRunner(shlex.split(args.psql_cmd), args.statement_timeout_ms, args.connect_timeout,
                            args.process_timeout)
    cn = Target(args.host, args.port, args.user, args.dbname, label="cn")
    snap = collect(runner, cn, args.mode, args.schema, _parse_dn_hosts(args.dn_host))
    if args.save_snapshot:
        with open(args.save_snapshot, "w", encoding="utf-8") as fh:
            json.dump(snap.to_json(), fh, ensure_ascii=False, indent=2, default=str)
    return snap


def run_doctor(args: argparse.Namespace, runner: Optional[Runner]) -> Dict[str, Any]:
    checks = []
    try:
        snap = _snapshot_from_args(args, runner)
    except ToolError as exc:
        return {"tool": "otb-index-health", "version": __version__, "status": "error",
                "checks": [{"name": "collect", "ok": False, "detail": str(exc)}]}
    dns = [n["node_name"] for n in snap.nodes if n["node_type"] == "D"]
    checks.append({"name": "cn", "ok": True, "detail": snap.cn.get("version")})
    checks.append({"name": "superuser", "ok": True,
                   "detail": f"is_superuser={snap.cn.get('is_superuser')}（direct 模式不要求超级用户）"})
    for dn in dns:
        err = next((e["error"] for e in snap.errors if e["node"] == dn), None)
        info = snap.dn_info.get(dn, {})
        checks.append({"name": f"dn:{dn}", "ok": err is None,
                       "detail": err or f"可达；autovacuum={info.get('autovacuum')} 统计开始于 "
                                        f"{max(filter(None, [info.get('started_at'), info.get('stats_reset')]), default=None)}"})
    rep = analyze(snap, Options(checks=()))
    checks.append({"name": "stats_window", "ok": True, "detail": f"{rep['cluster']['stats_window_hours']} 小时"})
    ok = all(c["ok"] for c in checks)
    return {"tool": "otb-index-health", "version": __version__, "generated_at": now_iso(),
            "status": "ok" if ok else "degraded", "mode": snap.mode, "checks": checks}


def main(argv: Optional[Sequence[str]] = None, runner: Optional[Runner] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            rep = run_doctor(args, runner)
            print(json.dumps(rep, ensure_ascii=False, indent=2) if args.format == "json" else
                  "\n".join(f"[{'OK' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}" for c in rep["checks"]))
            return EXIT_OK if rep["status"] == "ok" else EXIT_ERROR
        table = parse_table_arg(args.table) if getattr(args, "table", None) else None
        snap = _snapshot_from_args(args, runner)
        if args.command == "index-usage":
            rep = index_usage(snap, table)
            print(json.dumps(rep, ensure_ascii=False, indent=2, default=str) if args.format == "json" else render_text(rep))
            return EXIT_OK
        opts = Options(
            checks=tuple(args.only) if args.only else ALL_CHECKS,
            min_stats_age_hours=args.min_stats_age_hours, min_index_bytes=args.min_index_size_kb * 1024,
            max_indexes=args.max_indexes, stale_ratio=args.stale_ratio, min_rows=args.min_rows, table=table)
        rep = analyze(snap, opts)
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str) if args.format == "json" else render_text(rep))
        return exit_code_for(rep)
    except ToolError as exc:
        print(json.dumps({"tool": "otb-index-health", "status": "error", "error": str(exc)}, ensure_ascii=False),
              file=sys.stdout if getattr(args, "format", "json") == "json" else sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
