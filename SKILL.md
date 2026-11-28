---
name: otb-index-health
description: 对 OpenTenBase 分布式集群做只读的索引与统计信息体检：逐个 DN 汇总索引扫描次数，找出 INVALID 索引、未使用索引、冗余索引、单表索引过多、统计信息缺失或过期（含 TRUNCATE 后未 ANALYZE），并给出可回滚的修复 SQL。用户询问 OpenTenBase/TDSQL-PG 的索引是否该删、为什么不走索引、估算行数严重偏差、索引体检或统计信息是否需要 ANALYZE 时使用。
license: MIT
compatibility: 需要 Python 3.8+ 与 psql 客户端，目标为 OpenTenBase V5（已在 V5.21.8 上验证）
metadata:
  version: "0.1.0"
---

# OpenTenBase 索引与统计信息体检

## 为什么需要这个 Skill

OpenTenBase 的 CN 只存元数据，查询被下推到 DN 执行。所以：

- 在 CN 上查 `pg_stat_user_indexes`，几乎所有索引的 `idx_scan` 都是 0，**不能据此判断索引没用**；
- 行数、列统计信息、`reltuples` 都分别保存在每个 DN 上；
- `EXECUTE DIRECT` 只允许 SELECT，而且要求超级用户。

本工具从 CN 读取 DN 列表和索引定义，再逐个 DN 采集运行时统计并汇总判断。

## 使用步骤

所有命令都从本 Skill 目录运行。连接参数可以用环境变量 `PGHOST`、`PGPORT`、`PGUSER`、`PGDATABASE` 提供，口令只从 `PGPASSWORD` 或 `~/.pgpass` 读取。**不要把口令写进命令行。**

1. 先确认连接和权限：

   ```bash
   python3 scripts/otb_index_health.py doctor --format text
   ```

   `doctor` 退出码非 0 时停止，把 `[FAIL]` 行原样告诉用户。

2. 运行体检（默认 JSON，适合解析）：

   ```bash
   python3 scripts/otb_index_health.py check
   python3 scripts/otb_index_health.py check --table public.orders      # 只看一张表
   python3 scripts/otb_index_health.py check --only redundant-index     # 只跑一项
   ```

3. 需要逐个索引看各 DN 扫描次数时：

   ```bash
   python3 scripts/otb_index_health.py index-usage --table public.orders --format text
   ```

4. 向用户汇报时，按 `findings` 的 `severity` 从高到低列出，每条都要带上 `evidence` 中的关键数字（各 DN 的 idx_scan、reltuples、n_mod_since_analyze 等），并原样给出 `suggested_sql`。

## 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 没有 warning / critical |
| 1 | 有 warning |
| 2 | 有 critical |
| 3 | 参数错误或连接失败（输出 `{"status": "error", "error": ...}`） |

## 必须遵守

- **只读**。工具在只读事务里执行并设置了 statement_timeout / lock_timeout。`suggested_sql` 里的 `DROP INDEX` 和 `ANALYZE` 只是建议，**不要自己执行**，交给用户确认后由用户执行。
- `unused-index` 为 `info` 级别时，说明统计窗口太短（默认少于 24 小时）或有 DN 采集失败。此时必须向用户说明结论不可靠，不要建议删除。
- 唯一索引即使 `idx_scan = 0` 也在承担唯一性约束，删除前必须提醒用户确认。
- `errors` 非空表示有 DN 采集失败，汇报时要指出是哪个 DN，并说明相关结论只基于其余 DN。
- `skipped` 非空表示当前用户无权读取部分表的列统计信息，告诉用户需要给 pg_monitor 角色授予这些表的 SELECT，或改用超级用户。
- 不要用 `--mode execute-direct`，除非用户明确说明 DN 端口不可达且使用的是超级用户。

## 更多说明

- 每项检查的判定规则和阈值：`references/checks.md`
- 权限、采集方式、已知的 OpenTenBase 版本差异：`references/opentenbase-notes.md`
