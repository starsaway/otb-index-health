# 检查项说明

每条发现都包含 `check`、`severity`、`object`、`summary`、`evidence`、`recommendation`、`suggested_sql`。`evidence.stats_window_hours` 是本次判断所依据的统计窗口。

## 统计窗口

`pg_stat_*` 的计数从 DN 启动或 `pg_stat_reset()` 开始累计。工具对每个 DN 取 `max(pg_postmaster_start_time(), pg_stat_database.stats_reset)` 作为起点，再取所有 DN 中最短的窗口。窗口越短，"未使用"的结论越不可靠。

## invalid-index（critical）

**判定**：CN 或任一 DN 上 `pg_index.indisvalid = false`。

**原因**：`CREATE INDEX CONCURRENTLY` 中途失败（例如唯一索引遇到重复值、被取消），会残留一个 INVALID 索引。查询不能用它，但在 `indisready = true` 的节点上写入仍要维护它。

**实测**（V5.21.8）：CN 上残留索引为 `indisvalid=f, indisready=t`，DN 上为 `f, f`。只看 CN 或只看 DN 都会得到不同结论，所以工具会分别给出各 DN 的状态。

**建议 SQL**：`DROP INDEX CONCURRENTLY IF EXISTS ...;`，并附上修正数据后用 CONCURRENTLY 重建的语句。

## unused-index（warning / info）

**判定**：所有可达 DN 上 `idx_scan` 之和为 0，且索引总大小不小于 `--min-index-size-kb`（默认 1024 kB）。

**不报**：主键；支撑约束（`pg_constraint`）的索引；INVALID 索引（已在 invalid-index 中报告）。

**降级为 info**：统计窗口小于 `--min-stats-age-hours`（默认 24），或有 DN 采集失败。

**注意**：
- CN 上的 `pg_stat_user_indexes` 不反映下推到 DN 的扫描，必须看 DN。
- 只执行 `EXPLAIN` 不会增加 `idx_scan`。
- 唯一索引的唯一性检查也不增加 `idx_scan`（实测：插入 2000 行并触发一次唯一冲突后，`idx_scan` 仍为 0）。所以未被扫描的唯一索引仍可能在承担约束，报告里会提醒。

## redundant-index（warning）

只比较同一张表上、有效的 B-tree 索引，并且要求两个索引的部分索引谓词完全相同。

1. **键完全相同**：`indkey`（含顺序）、`indclass`（操作符类）、`indcollation`（排序规则）、`indoption`（ASC/DESC、NULLS）、表达式全部相同。保留主键、约束、唯一索引或先建的索引，删除另一个。如果被删的是唯一索引而保留的不是，则不报。
2. **最左前缀**：A 的键是 B 的最左前缀，并且对应位置的操作符类、排序规则、排序选项也相同，同时 A 不是唯一索引。此时 B 可以覆盖 A 的查询。

**不报的情况**（都有测试覆盖）：
- 列集合相同但顺序不同，例如 `(order_id, buyer_id)` 和 `(buyer_id, order_id)`，前导列不同，服务的查询不同；
- 排序规则不同，例如 `remark` 和 `remark COLLATE "C"`，后者能服务 `LIKE '前缀%'`；
- 操作符类不同，例如 `text_pattern_ops`；
- 部分索引谓词不同；
- 唯一索引是另一个索引的前缀（唯一约束更强）；
- 非 B-tree 索引。

## too-many-indexes（warning）

**判定**：单表索引数大于 `--max-indexes`（默认 6）。

**依据**：课程4作业实测，同样插入 10 万行，7 个索引的表耗时约为 1 个索引的 5.5 倍，索引体积约为 6.4 倍。

## missing-stats（critical）

**判定**：表在某个 DN 上有数据页，但 `pg_statistic` 中没有任何列统计信息；且估算行数（各 DN 上 `max(n_live_tup, reltuples)` 之和）不少于 `--min-rows`（默认 1000）。

**说明**：以 `pg_statistic` 为准，而不是 `last_analyze`。`pg_stat` 计数在非正常停机后会清零，`pg_statistic` 是持久化的。如果当前用户无权读取列统计信息（非超级用户且没有表的 SELECT 权限），该表进入 `skipped`，不做判断。

## stale-stats（critical / warning / info）

- **critical**：某个 DN 上 `reltuples = -1` 但已有数据页，且仍有旧的列统计信息。这是 `TRUNCATE` 后重新装数而没有 `ANALYZE` 的现场：表大小被重置，旧的值分布还在被优化器使用。实测（`examples/demo/01-before-and-fix.txt`）：某 DN 上 `status='0'` 只有约 500 行（1%），优化器沿用旧的 50% 频率，乘以按页数推算的行数，估算成 27500 行，偏差约 55 倍，有索引也走全表扫描。
- **warning**：各 DN 的 `n_mod_since_analyze` 之和除以 `n_live_tup` 之和，大于等于 `--stale-ratio`（默认 0.2）。
- **info**：比例超过阈值，但某个 DN 的计数器明显偏大（物理页数自上次 ANALYZE 以来增长不超过 10%，`n_live_tup` 却超过 `reltuples` 的 1.5 倍）。这是 V5.21.8 上可复现的计数重复累加现象，见 `opentenbase-notes.md`。

**注意**：`CREATE INDEX` 也会刷新 `reltuples`，所以"TRUNCATE 后建索引"的表不会出现 critical 的那种现场。
