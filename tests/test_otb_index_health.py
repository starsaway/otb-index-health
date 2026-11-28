"""otb-index-health 离线单元测试：用假的 runner 代替 psql，不需要数据库。

运行：python3 -m unittest discover -s tests -v
"""
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import otb_index_health as ih  # noqa: E402

T0 = "2026-11-20T10:00:00+08:00"
NOW = "2026-11-25T10:00:00+08:00"


def idx(oid, table_oid, name, indkey, *, table="t", unique=False, primary=False, valid=True, ready=True,
        constraint=False, indclass=None, indcollation=None, indoption=None, exprs=None, predicate=None, am="btree"):
    n = len(indkey.split())
    return {
        "oid": oid, "table_oid": table_oid, "schema": "public", "table_name": table, "name": name, "am": am,
        "is_unique": unique, "is_primary": primary, "is_valid": valid, "is_ready": ready,
        "backs_constraint": constraint or primary, "indkey": indkey,
        "indclass": indclass or " ".join(["3124"] * n), "indcollation": indcollation or " ".join(["0"] * n),
        "indoption": indoption or " ".join(["0"] * n), "exprs": exprs, "predicate": predicate,
        "columns": [f"c{k}" for k in indkey.split()],
        "definition": f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON public.{table} USING btree (...)",
    }


def ist(oid, scan=0, size=2 * 1024 * 1024, valid=True, ready=True):
    return {"oid": oid, "idx_scan": scan, "idx_tup_read": 0, "idx_tup_fetch": 0, "size_bytes": size,
            "is_valid": valid, "is_ready": ready}


def tst(oid, live=50000, mod=0, analyzed=True, reltuples=None, relpages=100, cur_pages=100, stats_cols=3):
    return {"oid": oid, "n_live_tup": live, "n_dead_tup": 0, "n_mod_since_analyze": mod,
            "last_analyze": T0 if analyzed else None, "last_autoanalyze": None,
            "reltuples": float(live if reltuples is None else reltuples), "relpages": relpages,
            "cur_pages": cur_pages, "size_bytes": cur_pages * 8192, "can_read_stats": True,
            "stats_cols_raw": stats_cols, "stats_cols": stats_cols}


def base_snapshot():
    tables = [{"oid": 100, "schema": "public", "name": "t", "relkind": "r", "is_partition": False,
               "locator": "S", "dist_cols": ["c1"]}]
    indexes = [idx(1000, 100, "t_pkey", "1 2", unique=True, primary=True)]
    dn_info = {dn: {"started_at": T0, "stats_reset": None, "now": NOW, "autovacuum": "on"} for dn in ("dn1", "dn2")}
    return ih.Snapshot(
        cn={"version": "OpenTenBase test", "dbname": "db", "user_name": "u", "is_superuser": True},
        nodes=[{"node_name": "cn1", "node_type": "C", "node_host": "h0", "node_port": 1},
               {"node_name": "dn1", "node_type": "D", "node_host": "h1", "node_port": 1},
               {"node_name": "dn2", "node_type": "D", "node_host": "h2", "node_port": 1}],
        tables=tables, indexes=indexes,
        dn_index_stats={"dn1": {1000: ist(1000, scan=5)}, "dn2": {1000: ist(1000, scan=3)}},
        dn_table_stats={"dn1": {100: tst(100)}, "dn2": {100: tst(100)}},
        dn_info=dn_info)


def add_index(snap, ix, scans=(0, 0), size=2 * 1024 * 1024, dn_valid=(True, True)):
    snap.indexes.append(ix)
    for dn, sc, v in zip(("dn1", "dn2"), scans, dn_valid):
        snap.dn_index_stats[dn][ix["oid"]] = ist(ix["oid"], scan=sc, size=size, valid=v)


def findings(snap, **kw):
    return ih.analyze(snap, ih.Options(**kw))["findings"]


def keys(fs):
    return {(f["check"], f["object"], f["severity"]) for f in fs}


class TestInvalidIndex(unittest.TestCase):
    def test_invalid_on_cn(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_bad", "1 3", unique=True, valid=False), dn_valid=(False, False))
        f = [x for x in findings(s) if x["check"] == "invalid-index"]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["severity"], "critical")
        self.assertIn("DROP INDEX CONCURRENTLY", f[0]["suggested_sql"][0])

    def test_invalid_only_on_one_dn(self):
        """CN 上 valid，但某个 DN 上 invalid，也要报出来并指明是哪个 DN。"""
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_half", "3"), scans=(4, 0), dn_valid=(True, False))
        f = [x for x in findings(s) if x["check"] == "invalid-index"]
        self.assertEqual(f[0]["evidence"]["invalid_on_dn"], ["dn2"])

    def test_invalid_not_double_reported_as_unused_or_redundant(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_dup_invalid", "1 2", valid=False), dn_valid=(False, False))
        checks = {x["check"] for x in findings(s) if x["object"] == "public.t_dup_invalid"}
        self.assertEqual(checks, {"invalid-index"})


class TestUnusedIndex(unittest.TestCase):
    def test_unused_after_long_window_is_warning(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c3", "3"))
        self.assertIn(("unused-index", "public.t_c3", "warning"), keys(findings(s)))

    def test_short_window_downgrades_to_info(self):
        s = base_snapshot()
        for dn in s.dn_info.values():
            dn["started_at"] = "2026-11-25T09:00:00+08:00"
        add_index(s, idx(1001, 100, "t_c3", "3"))
        self.assertIn(("unused-index", "public.t_c3", "info"), keys(findings(s)))

    def test_stats_reset_counts_as_window_start(self):
        s = base_snapshot()
        s.dn_info["dn2"]["stats_reset"] = "2026-11-25T09:30:00+08:00"
        rep = ih.analyze(s, ih.Options())
        self.assertEqual(rep["cluster"]["stats_window_hours"], 0.5)

    def test_scanned_on_any_dn_is_used(self):
        """CN 上的 pg_stat 是 0 没关系；只要任一 DN 扫描过就不是未使用。"""
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c3", "3"), scans=(0, 1))
        self.assertNotIn("public.t_c3", {f["object"] for f in findings(s) if f["check"] == "unused-index"})

    def test_primary_and_constraint_never_unused(self):
        s = base_snapshot()
        s.dn_index_stats["dn1"][1000]["idx_scan"] = 0
        s.dn_index_stats["dn2"][1000]["idx_scan"] = 0
        add_index(s, idx(1001, 100, "t_uk", "3", unique=True, constraint=True))
        self.assertEqual([f for f in findings(s) if f["check"] == "unused-index"], [])

    def test_small_index_ignored(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_tiny", "3"), size=16384)
        self.assertEqual([f for f in findings(s) if f["check"] == "unused-index"], [])

    def test_partial_collection_downgrades(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c3", "3"))
        del s.dn_index_stats["dn2"]
        del s.dn_table_stats["dn2"]
        s.errors.append({"node": "dn2", "error": "timeout"})
        f = [x for x in findings(s) if x["check"] == "unused-index"][0]
        self.assertEqual(f["severity"], "info")
        self.assertIn("dn2", f["summary"])


class TestRedundantIndex(unittest.TestCase):
    def test_identical_keys(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_a", "3 4"), scans=(1, 1))
        add_index(s, idx(1002, 100, "t_b", "3 4"))
        f = [x for x in findings(s) if x["check"] == "redundant-index"]
        self.assertEqual([x["object"] for x in f], ["public.t_b"])  # 保留先建的 t_a

    def test_unique_same_keys_as_pk_reports_unique(self):
        """课程4作业的实际情况：uk(order_id, buyer_id) 与 pk(buyer_id, order_id) 列集合相同但顺序不同，
        不是同一个键，不应判冗余；而 uk(buyer_id, order_id) 与 pk 完全相同才判。"""
        s = base_snapshot()
        add_index(s, idx(1001, 100, "uk_reorder", "2 1", unique=True))
        add_index(s, idx(1002, 100, "uk_same", "1 2", unique=True))
        objs = {x["object"] for x in findings(s) if x["check"] == "redundant-index"}
        self.assertEqual(objs, {"public.uk_same"})

    def test_prefix_is_redundant(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c1", "1"))
        f = [x for x in findings(s) if x["check"] == "redundant-index"]
        self.assertEqual(f[0]["object"], "public.t_c1")
        self.assertIn("t_pkey", f[0]["summary"])

    def test_unique_prefix_not_redundant(self):
        """唯一索引 (c1) 的约束比 (c1, c2) 更强，不能因为是前缀就删。"""
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c1_uk", "1", unique=True))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])

    def test_different_collation_not_redundant(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_r", "5", indcollation="100"))
        add_index(s, idx(1002, 100, "t_r_c", "5", indcollation="950"))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])

    def test_different_opclass_not_redundant(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_r", "5", indclass="3126"))
        add_index(s, idx(1002, 100, "t_r_pattern", "5", indclass="10049"))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])

    def test_different_predicate_not_redundant(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_a", "3"))
        add_index(s, idx(1002, 100, "t_a_part", "3", predicate="(c3 > 0)"))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])

    def test_expression_indexes_compared_by_expression(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_up", "0", exprs="upper(c5)"))
        add_index(s, idx(1002, 100, "t_low", "0", exprs="lower(c5)"))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])
        add_index(s, idx(1003, 100, "t_up2", "0", exprs="upper(c5)"))
        self.assertEqual({x["object"] for x in findings(s) if x["check"] == "redundant-index"}, {"public.t_up2"})

    def test_non_btree_ignored(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_g1", "3", am="gin"))
        add_index(s, idx(1002, 100, "t_g2", "3", am="gin"))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])

    def test_desc_option_not_prefix(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c1_desc", "1", indoption="3"))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])

    def test_prefix_with_different_collation_not_redundant(self):
        """(c1 COLLATE "C") 能服务 like '前缀%'，默认排序规则的 (c1, c2) 不能，所以不是冗余。"""
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c1_c", "1", indcollation="950"))
        self.assertEqual([x for x in findings(s) if x["check"] == "redundant-index"], [])


class TestTooManyIndexes(unittest.TestCase):
    def test_limit(self):
        s = base_snapshot()
        for i in range(6):
            add_index(s, idx(1100 + i, 100, f"t_i{i}", str(3 + i)), scans=(1, 1))
        self.assertIn(("too-many-indexes", "public.t", "warning"), keys(findings(s)))
        self.assertNotIn("too-many-indexes", {f["check"] for f in findings(s, max_indexes=7)})


class TestStats(unittest.TestCase):
    def test_missing_stats(self):
        s = base_snapshot()
        for dn in ("dn1", "dn2"):
            s.dn_table_stats[dn][100] = tst(100, live=100000, mod=100000, analyzed=False, reltuples=-1,
                                            relpages=0, cur_pages=800, stats_cols=0)
        f = [x for x in findings(s) if x["check"] == "missing-stats"]
        self.assertEqual(f[0]["severity"], "critical")
        self.assertEqual(f[0]["suggested_sql"], ['ANALYZE "public"."t";'])

    def test_missing_stats_even_when_counters_lost(self):
        """非正常停机后 pg_stat 计数清零（n_live_tup=0），仍应根据 reltuples/页数和 pg_statistic 判断。"""
        s = base_snapshot()
        for dn in ("dn1", "dn2"):
            s.dn_table_stats[dn][100] = tst(100, live=0, mod=0, analyzed=False, reltuples=50000,
                                            relpages=400, cur_pages=400, stats_cols=0)
        self.assertIn(("missing-stats", "public.t", "critical"), keys(findings(s)))

    def test_truncate_reset(self):
        s = base_snapshot()
        for dn in ("dn1", "dn2"):
            s.dn_table_stats[dn][100] = tst(100, live=50000, mod=50000, reltuples=-1, relpages=0,
                                            cur_pages=420, stats_cols=2)
        self.assertIn(("stale-stats", "public.t", "critical"), keys(findings(s)))

    def test_stale_ratio(self):
        s = base_snapshot()
        for dn in ("dn1", "dn2"):
            s.dn_table_stats[dn][100] = tst(100, live=25000, mod=12500, relpages=211, cur_pages=316)
        self.assertIn(("stale-stats", "public.t", "warning"), keys(findings(s)))
        self.assertNotIn("stale-stats", {f["check"] for f in findings(s, stale_ratio=0.6)})

    def test_inflated_counters_downgraded(self):
        """同会话写入后立即 ANALYZE 导致的重复计数：页数没变但 n_live_tup 翻倍，只报 info。"""
        s = base_snapshot()
        for dn in ("dn1", "dn2"):
            s.dn_table_stats[dn][100] = tst(100, live=984, mod=492, reltuples=492, relpages=4, cur_pages=4)
        f = [x for x in findings(s, min_rows=100) if x["check"] == "stale-stats"]
        self.assertEqual(f[0]["severity"], "info")
        self.assertIn("counter_check", f[0]["evidence"])

    def test_small_table_ignored(self):
        s = base_snapshot()
        for dn in ("dn1", "dn2"):
            s.dn_table_stats[dn][100] = tst(100, live=100, mod=100, analyzed=False, reltuples=-1,
                                            relpages=0, cur_pages=1, stats_cols=0)
        self.assertNotIn("missing-stats", {f["check"] for f in findings(s)})

    def test_partition_parent_skipped(self):
        s = base_snapshot()
        s.tables[0]["relkind"] = "p"
        for dn in ("dn1", "dn2"):
            s.dn_table_stats[dn][100] = tst(100, live=0, analyzed=False, reltuples=-1, relpages=0,
                                            cur_pages=0, stats_cols=0)
        self.assertEqual([f for f in findings(s) if f["check"] in ("missing-stats", "stale-stats")], [])

    def test_no_privilege_is_skipped_not_reported(self):
        s = base_snapshot()
        for dn in ("dn1", "dn2"):
            r = tst(100, live=100000, analyzed=False, reltuples=-1, relpages=0, cur_pages=800, stats_cols=0)
            r["stats_cols_raw"] = None
            r["can_read_stats"] = False
            s.dn_table_stats[dn][100] = r
        rep = ih.analyze(s, ih.Options())
        self.assertEqual([f for f in rep["findings"] if f["check"] == "missing-stats"], [])
        self.assertEqual(rep["skipped"][0]["object"], "public.t")


class TestReportAndCli(unittest.TestCase):
    def test_healthy_exit_code(self):
        rep = ih.analyze(base_snapshot(), ih.Options())
        self.assertEqual(rep["status"], "healthy")
        self.assertEqual(ih.exit_code_for(rep), 0)

    def test_table_filter(self):
        s = base_snapshot()
        with self.assertRaises(ih.ToolError):
            ih.analyze(s, ih.Options(table=("public", "nope")))

    def test_snapshot_roundtrip_and_replay(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c1", "1"))
        expected = keys(findings(copy.deepcopy(s)))
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(s.to_json(), fh)
            path = fh.name
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ih.main(["check", "--from-snapshot", path])
            rep = json.loads(buf.getvalue())
            self.assertEqual(rc, 1)
            self.assertEqual(keys(rep["findings"]), expected)
        finally:
            os.unlink(path)

    def test_text_render(self):
        s = base_snapshot()
        add_index(s, idx(1001, 100, "t_c1", "1"))
        text = ih.render_text(ih.analyze(s, ih.Options()))
        self.assertIn("[WARNING] redundant-index  public.t_c1", text)

    def test_suggested_sql_is_quoted(self):
        s = base_snapshot()
        ix = idx(1001, 100, 'we"ird', "1")
        add_index(s, ix)
        f = [x for x in findings(s) if x["check"] == "redundant-index"][0]
        self.assertEqual(f["suggested_sql"][0], 'DROP INDEX CONCURRENTLY IF EXISTS "public"."we""ird";')

    def test_rejects_bad_identifiers(self):
        for argv in (["check", "--table", "a;drop"], ["check", "--schema", "x'y"], ["check", "--dbname", "d b"],
                     ["check", "--dn-host", "dn1=1.2.3.4;rm"], ["check", "--host", "h;rm"]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ih.main(argv, runner=lambda t, sql: self.fail("不应发出任何查询"))
            self.assertEqual(rc, 3, argv)
            self.assertEqual(json.loads(buf.getvalue())["status"], "error")


class TestCollect(unittest.TestCase):
    """用记录型 runner 验证采集流程：连到哪里、发了什么 SQL。"""

    def make_runner(self, superuser=True, fail_dn=None):
        calls = []
        snap = getattr(self, "snap", None) or base_snapshot()

        def runner(target, sql):
            calls.append((target.label, target.host, sql))
            if fail_dn and target.label == fail_dn:
                raise ih.ToolError(f"{fail_dn} down")
            if sql == ih.SQL_CN_INFO:
                return [dict(snap.cn, is_superuser=superuser)]
            if sql == ih.SQL_NODES:
                return snap.nodes
            if "FROM pgxc_class" in sql or "LEFT JOIN pgxc_class" in sql:
                return snap.tables
            if "pg_get_indexdef" in sql:
                return snap.indexes
            dn = target.label
            if "pg_stat_database" in sql:
                return [snap.dn_info[dn]]
            # 模拟真实集群：DN 上的 OID 与 CN 不同（各节点独立分配），只有 schema + 名字一致
            if "pg_stat_user_indexes" in sql:
                names = {int(i["oid"]): (i["schema"], i["name"]) for i in snap.indexes}
                return [dict(r, oid=int(r["oid"]) + 7000, schema=names[int(r["oid"])][0], name=names[int(r["oid"])][1])
                        for r in snap.dn_index_stats[dn].values()]
            if "pg_stat_user_tables" in sql:
                names = {int(t["oid"]): (t["schema"], t["name"]) for t in snap.tables}
                return [dict(r, oid=int(r["oid"]) + 9000, schema=names[int(r["oid"])][0], name=names[int(r["oid"])][1])
                        for r in snap.dn_table_stats[dn].values()]
            raise AssertionError(sql[:80])
        return runner, calls

    def test_direct_mode_connects_to_each_dn(self):
        runner, calls = self.make_runner()
        ih.collect(runner, ih.Target("cnhost", 1, "u", "db"), "direct", [], {"dn2": "override"})
        hosts = {(label, host) for label, host, _ in calls}
        self.assertIn(("dn1", "h1"), hosts)
        self.assertIn(("dn2", "override"), hosts)
        self.assertFalse(any("EXECUTE DIRECT" in sql for _, _, sql in calls))

    def test_execute_direct_mode_goes_through_cn(self):
        runner, calls = self.make_runner()

        def unwrap(target, sql):
            if sql.startswith("EXECUTE DIRECT ON ("):
                self.assertEqual(target.host, "cnhost")
                inner = sql[sql.index("'") + 1:-1].replace("''", "'")
                return runner(target, inner)
            return runner(target, sql)
        snap = ih.collect(unwrap, ih.Target("cnhost", 1, "u", "db"), "execute-direct", [])
        self.assertEqual(set(snap.dn_index_stats), {"dn1", "dn2"})

    def test_dn_stats_mapped_by_name_when_oids_differ(self):
        """回归：DN 上的 OID 与 CN 不同时，统计信息必须按 schema + 名字对应回 CN 的对象。"""
        src = base_snapshot()
        for dn in ("dn1", "dn2"):
            src.dn_table_stats[dn][100] = tst(100, live=100000, mod=100000, analyzed=False, reltuples=-1,
                                              stats_cols=0, cur_pages=500)
        self.snap = src
        runner, _ = self.make_runner()
        snap = ih.collect(runner, ih.Target("cnhost", 1, "u", "db"), "direct", [])
        self.assertEqual(set(snap.dn_table_stats["dn1"]), {100})
        self.assertEqual(set(snap.dn_index_stats["dn1"]), {1000})
        self.assertEqual(snap.dn_table_stats["dn1"][100]["dn_oid"], 9100)
        rep = ih.analyze(snap, ih.Options())
        self.assertIn(("missing-stats", "public.t"), {(f["check"], f["object"]) for f in rep["findings"]})

    def test_execute_direct_requires_superuser(self):
        runner, _ = self.make_runner(superuser=False)
        with self.assertRaises(ih.ToolError):
            ih.collect(runner, ih.Target("cnhost", 1, "u", "db"), "execute-direct", [])

    def test_one_dn_down_is_recorded(self):
        runner, _ = self.make_runner(fail_dn="dn2")
        snap = ih.collect(runner, ih.Target("cnhost", 1, "u", "db"), "direct", [])
        self.assertEqual([e["node"] for e in snap.errors], ["dn2"])

    def test_schema_filter_is_literal_quoted(self):
        runner, calls = self.make_runner()
        ih.collect(runner, ih.Target("cnhost", 1, "u", "db"), "direct", ["app"])
        self.assertTrue(any("n.nspname IN ('app')" in sql for _, _, sql in calls))


class TestPsqlRunner(unittest.TestCase):
    def test_script_is_read_only_with_timeouts(self):
        script = ih.PsqlRunner(["psql"], 1234, 5, 60).build_script("SELECT 1;")
        self.assertIn("BEGIN TRANSACTION READ ONLY;", script)
        self.assertIn("SET LOCAL statement_timeout = 1234;", script)
        self.assertIn("SET LOCAL lock_timeout", script)
        self.assertTrue(script.rstrip().endswith("COMMIT;"))

    def test_real_subprocess_error_is_reported(self):
        """用 sh 冒充 psql：返回非 0 时报告 stderr 中的 ERROR 行，不把整段输出暴露出去。"""
        fake = ["sh", "-c", 'cat >/dev/null; echo "ERROR:  (42501) permission denied" >&2; exit 1', "fake"]
        with self.assertRaises(ih.ToolError) as cm:
            ih.PsqlRunner(fake, 1000, 1, 10)(ih.Target("h", 1, "u", "d", "dn1"), "SELECT 1")
        self.assertIn("permission denied", str(cm.exception))

    def test_real_subprocess_json(self):
        fake = ["sh", "-c", 'cat >/dev/null; echo \'[{"a": 1}]\'', "fake"]
        self.assertEqual(ih.PsqlRunner(fake, 1000, 1, 10)(ih.Target("h", 1, "u", "d"), "SELECT 1"), [{"a": 1}])

    def test_missing_psql(self):
        with self.assertRaises(ih.ToolError):
            ih.PsqlRunner(["/nonexistent/psql"], 1000, 1, 10)(ih.Target("h", 1, "u", "d"), "SELECT 1")


class TestHelpers(unittest.TestCase):
    def test_parse_pg_ts(self):
        self.assertIsNotNone(ih.parse_pg_ts("2026-11-25T21:41:01.792386+08:00"))
        self.assertIsNotNone(ih.parse_pg_ts("2026-11-25 21:41:44.1228+08"))
        self.assertIsNone(ih.parse_pg_ts(None))

    def test_parse_pg_ts_pads_fraction(self):
        """PostgreSQL 会输出 4 位小数秒；在 Python 3.8~3.10 上不补位就解析失败。"""
        self.assertEqual(ih.parse_pg_ts("2026-11-25T22:56:12.6279+08:00").microsecond, 627900)
        self.assertEqual(ih.parse_pg_ts("2026-11-25T22:56:12.5+08:00").microsecond, 500000)
        self.assertEqual(ih.parse_pg_ts("2026-11-25T22:56:12+08:00").second, 12)

    def test_concurrently(self):
        self.assertEqual(ih._concurrently("CREATE UNIQUE INDEX a ON t (x)"), "CREATE UNIQUE INDEX CONCURRENTLY a ON t (x)")
        self.assertEqual(ih._concurrently("CREATE INDEX a ON t (x)"), "CREATE INDEX CONCURRENTLY a ON t (x)")

    def test_wrap_execute_direct_escapes(self):
        self.assertEqual(ih.wrap_execute_direct("dn1", "select 'x'"), "EXECUTE DIRECT ON (dn1) 'select ''x'''")
        with self.assertRaises(ih.ToolError):
            ih.wrap_execute_direct("dn1) x", "select 1")


if __name__ == "__main__":
    unittest.main()
