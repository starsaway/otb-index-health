# OpenTenBase 采集方式与版本差异

以下内容都是在 OpenTenBase V5.21.8（`PostgreSQL 10.0 @ OpenTenBase_v5.0 (commit: ac54d240f)`，1 GTM + 1 CN + 2 DN）上实测得到的。

## 两种采集方式

| | `direct`（默认） | `execute-direct` |
|---|---|---|
| 连接对象 | CN，以及 `pgxc_node` 中每个 DN 的 host:port | 只连 CN，用 `EXECUTE DIRECT ON (dn) '...'` 转发 |
| 需要的权限 | `pg_monitor`。如果要检查统计信息，还需要表的 SELECT 权限 | 超级用户 |
| 网络要求 | 执行工具的机器能访问每个 DN 的端口 | 只需能访问 CN |
| 地址覆盖 | `--dn-host dn0001=10.0.0.4`，用于 pgxc_node 里是内网地址的情况 | 不需要 |

两种方式在测试夹具上得到的发现集合完全一致（见 `examples/live/assert.txt`）。

## 权限实测

```
-- 普通用户，已授予 pg_monitor
execute direct on (dn0001) 'select count(*) from pg_stat_user_indexes';
ERROR:  (42501) must be superuser to use EXECUTE DIRECT
-- 同一用户直连 DN 查询 pg_stat_user_indexes：成功
```

普通用户读不到 `pg_statistic`。读取 `pg_stats` 时只能看到有 SELECT 权限的表的列统计信息。所以没有表权限时，工具会把这些表放进 `skipped`，而不是误报"统计信息缺失"。已验证三种情况：
- 超级用户直连：完整结果；
- pg_monitor 用户：`invalid`、`redundant`、`too-many` 检查正常，统计信息检查进入 `skipped`；
- pg_monitor 用户加 `GRANT SELECT ON ALL TABLES`：与超级用户的结果完全一致。

## 只读保证

每次查询都以下面的脚本执行：

```
BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = <--statement-timeout-ms>;
SET LOCAL lock_timeout = 1000;
<SELECT ...>;
COMMIT;
```

实测在只读事务里执行 `CREATE TABLE` 会报 `cannot execute CREATE TABLE in a read-only transaction`。`EXECUTE DIRECT` 的 SELECT 在只读事务里可以正常执行。

## 已知的版本行为

1. **CN 上没有 DN 的扫描计数**：课程4作业中，`idx_orders_seller` 在 CN 上 `idx_scan = 0`，在 dn0001、dn0002 上都是 1。
2. **`EXECUTE DIRECT` 不能执行 EXPLAIN**：报错 `EXECUTE DIRECT non select command cannot be executed on Datanode`。
3. **同会话写入后再 ANALYZE，计数会重复累加**：在同一个会话里先 `INSERT` 1000 行，再 `ANALYZE` 这张表（或不带表名的 `ANALYZE`），DN 上的 `n_tup_ins`、`n_live_tup`、`n_mod_since_analyze` 会被多算一次。实测 dn0001 实际 492 行，`n_live_tup` 为 984。中间插入 `pg_sleep(1)` 后为 1476。只执行 SELECT 或 DDL 不会触发。分两个会话执行则计数正确。工具用"物理页数没变、行数却翻倍"识别这种情况，把 stale-stats 降为 info。
4. **TRUNCATE 后 `reltuples = -1`，但列统计信息保留**，参见 checks.md 中 stale-stats 的 critical 情形。
5. **课程实验集群的 autovacuum 很激进**：`autovacuum_analyze_scale_factor = 0.0001`、`naptime = 1min`，写入后约 1 分钟内就会自动 ANALYZE。所以测试夹具对统计信息类的表设置了 `autovacuum_enabled = false`，保证现场稳定可复现。在生产环境中，统计信息问题更常见于批量导入后立即查询，或关闭了 autovacuum 的大表。
6. **同一对象在 CN 和各 DN 上的 OID 不同**：每个节点独立分配 OID。本集群实测 `orders` 在 CN 上是 26436，在两个 DN 上是 26440。工具因此按 schema + 名字把 DN 的统计信息对应到 CN 上的对象，不能直接用 OID 关联（0.1.0 最初版本用 OID 关联，在 OID 不一致时会漏掉全部统计信息类检查，已修复并补了回归测试）。
7. **非正常停机后 `pg_stat` 计数清零**：容器被 kill（退出码 137）后重启，所有 DN 的 `n_live_tup` 都为 0，但 `reltuples` 和 `pg_statistic` 保留。工具因此以 `pg_statistic` 判断统计信息是否缺失，以 `max(n_live_tup, reltuples)` 估算行数。
