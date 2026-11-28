# otb-index-health

OpenTenBase 分布式集群的**只读**索引与统计信息体检工具，包含一个 Python CLI 和一个可供 AI Agent（Claude Code、Codex、Pi 等支持 Agent Skills 规范的工具）调用的 Skill。

它解决一个分布式数据库特有的问题：**OpenTenBase 的 CN 上看不到 DN 的索引扫描次数**。在 CN 上查 `pg_stat_user_indexes`，所有索引都是 0；直接据此删索引，会删掉正在使用的索引。本工具逐个 DN 采集并汇总，再做判断：

| 检查 | 级别 | 发现什么 |
|---|---|---|
| `invalid-index` | critical | `CREATE INDEX CONCURRENTLY` 失败残留的 INVALID 索引（分别给出 CN 和每个 DN 的状态） |
| `missing-stats` | critical | 有数据但从未 ANALYZE，没有任何列统计信息 |
| `stale-stats` | critical / warning | TRUNCATE 后重新装数未 ANALYZE（`reltuples = -1` 但旧分布还在）；ANALYZE 之后修改比例过高 |
| `redundant-index` | warning | 键完全相同的索引；被其他索引最左前缀覆盖的索引。会区分排序规则、操作符类、谓词、ASC/DESC |
| `too-many-indexes` | warning | 单表索引超过 6 个 |
| `unused-index` | warning / info | 所有 DN 上都没被扫描过；统计窗口不足 24 小时或有 DN 采集失败时只报 info |

每条发现都附带各 DN 的原始证据和可回滚的建议 SQL（`DROP INDEX CONCURRENTLY` / `ANALYZE`）。**工具从不执行这些 SQL。**

## 快速开始

要求 Python 3.8+ 和 `psql` 客户端，没有第三方依赖。

```bash
export PGHOST=<CN 地址> PGPORT=11000 PGUSER=opentenbase PGDATABASE=postgres
# 口令用 PGPASSWORD 或 ~/.pgpass 提供

python3 scripts/otb_index_health.py doctor --format text      # 连接、权限、DN 可达性、统计窗口
python3 scripts/otb_index_health.py check --format text       # 体检
python3 scripts/otb_index_health.py check                     # JSON，供 Agent 解析
python3 scripts/otb_index_health.py index-usage --table public.orders --format text
```

如果 psql 在容器里，或 DN 在 pgxc_node 中登记的是内网地址：

```bash
P=/data/opentenbase/install/opentenbase/5.21.8
python3 scripts/otb_index_health.py check \
  --psql-cmd "docker exec -i -u opentenbase -e LD_LIBRARY_PATH=$P/lib otb-cn $P/bin/psql" \
  --dn-host dn0001=10.0.0.4 --dn-host dn0002=10.0.0.5
```

## 命令与参数

| 命令 | 作用 |
|---|---|
| `doctor` | 检查 CN 连接、是否超级用户、每个 DN 是否可达、各 DN 的统计窗口 |
| `check` | 运行体检，输出发现和建议 SQL |
| `index-usage` | 列出每个索引在各 DN 上的扫描次数和大小 |

公共参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--host/--port/--user/--dbname` | `PGHOST` 等环境变量 | CN 连接 |
| `--mode` | `direct` | `direct` 直连各 DN，需要 pg_monitor；`execute-direct` 经 CN 转发，需要超级用户 |
| `--dn-host DN=HOST` | | 覆盖 DN 地址，可重复 |
| `--psql-cmd` | `psql`（或 `OTB_PSQL`） | psql 命令，可带前缀 |
| `--schema` | 全部用户 schema | 只检查指定 schema，可重复 |
| `--statement-timeout-ms` | 15000 | 每条查询的超时 |
| `--format` | `json` | `json` 或 `text` |
| `--save-snapshot FILE` | | 保存原始采集结果 |
| `--from-snapshot FILE` | | 不连接数据库，离线分析之前保存的快照 |

`check` 专用：`--only <检查名>`（可重复）、`--table schema.table`、`--min-stats-age-hours 24`、`--min-index-size-kb 1024`、`--max-indexes 6`、`--stale-ratio 0.2`、`--min-rows 1000`。

退出码：0 表示健康，1 表示有 warning，2 表示有 critical，3 表示参数或连接错误。

## 安全设计

- **只读**：每次查询都在 `BEGIN TRANSACTION READ ONLY` 中执行，并设置 `statement_timeout` 和 `lock_timeout`。
- **不接受任意 SQL**：只运行工具内置的目录查询。表名、schema、库名、用户、主机、DN 名都经过白名单校验。建议 SQL 中的对象名都用 `quote_ident` 规则加引号。
- **不接受口令参数**：口令只从 `PGPASSWORD` 或 `~/.pgpass` 读取，不会出现在进程列表和日志里。
- **最小权限**：默认的 `direct` 模式只需要 `pg_monitor`。没有表 SELECT 权限时，统计信息检查会把该表列入 `skipped`，而不是误报。
- **保守判断**：统计窗口太短、有 DN 采集失败、计数器疑似异常时，都会降级为 info 并说明原因。

## 测试

```bash
# 离线单元测试（50 项，不需要数据库）
python3 -m unittest discover -s tests -v
# 突变自检：逐个破坏 8 条关键判断，确认测试能发现
python3 tests/mutation_check.py

# 真实集群验收：重建独立数据库 otb_ih_demo，构造全部问题场景，两种采集方式加离线回放三方比对
export OTB_PSQL=... PGHOST=... PGPORT=... PGUSER=...
tests/live/run_live.sh            # KEEP_DB=1 可保留 otb_ih_demo 供手工复查
```

`run_live.sh` 只会创建和删除 `otb_ih_demo` 这一个数据库。测试夹具是 `tests/live/fixture.sql`，断言是 `tests/live/assert_live.py`。

## 演示记录

均为在 OpenTenBase V5.21.8（1 GTM + 1 CN + 2 DN，Docker）上的实际输出：

| 文件 | 内容 |
|---|---|
| `examples/live/assert.txt` | 真实集群验收结果：8 项预期发现、7 项反例、3 份报告一致、退出码 |
| `examples/live/mutation.txt` | 突变自检结果：8/8 |
| `examples/live/check-direct.txt` | 夹具库的完整体检报告（文本版） |
| `examples/live/check-direct.json` | 同上，JSON 版 |
| `examples/live/snapshot.json` | 原始采集快照，可用 `--from-snapshot` 离线复现 |
| `examples/demo/01-before-and-fix.txt` | 统计信息问题对执行计划的影响，以及按建议 SQL 人工修复 |
| `examples/demo/02-after-fix.txt` | 修复后重新体检，执行计划恢复正常 |
| `examples/demo/03-course-homework-db.txt` | 对课程作业真实数据库体检，并与 CN 上的错误做法对照 |

## 目录

```
SKILL.md                      Agent Skill 入口
scripts/otb_index_health.py   CLI（单文件，标准库）
references/checks.md          每项检查的判定规则
references/opentenbase-notes.md 采集方式、权限、实测的版本行为
tests/                        单元测试与真实集群验收
examples/                     演示记录
```

## 已知限制

- 只分析 B-tree 索引之间的冗余，GIN、GiST 等索引只参与 invalid、unused 和数量检查。
- 冗余判断只看索引定义，不看 `INCLUDE` 列（PG10 内核不支持 INCLUDE）。
- 只检查数据库中的用户 schema，系统表不在范围内。
- 尚未在带备节点（DN slave）、冷热分组或多个 node group 的集群上验证。
- `stale-stats` 的计数器异常识别基于启发式规则，见 `references/opentenbase-notes.md`。

## 许可证

MIT
