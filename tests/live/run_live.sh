#!/usr/bin/env bash
# 在真实 OpenTenBase 集群上验收 otb-index-health。
#
# 步骤：重建独立数据库 otb_ih_demo -> 装载 fixture.sql -> 以 direct / execute-direct 两种模式运行 CLI
#       -> 用 assert_live.py 断言每一类预期发现都出现、反例都不出现 -> 输出保存到 examples/live/。
#
# 环境变量：
#   OTB_PSQL   psql 命令（可带前缀，如 "docker exec -i -u opentenbase otb-cn /path/psql"）
#   PGHOST / PGPORT / PGUSER  CN 连接参数
#   KEEP_DB=1  测试结束后保留 otb_ih_demo，便于手工复查
#
# 只会创建和删除 otb_ih_demo 这一个数据库，不触碰其他库。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
OUT="$ROOT/examples/live"
DB=otb_ih_demo
: "${OTB_PSQL:=psql}" "${PGHOST:=127.0.0.1}" "${PGPORT:=11000}" "${PGUSER:=opentenbase}"
read -r -a PSQL <<< "$OTB_PSQL"
mkdir -p "$OUT"

sql() { "${PSQL[@]}" "host=$PGHOST port=$PGPORT user=$PGUSER dbname=$1" -X -q -v ON_ERROR_STOP=1 "${@:2}"; }
cli() { python3 "$ROOT/scripts/otb_index_health.py" "$@" --host "$PGHOST" --port "$PGPORT" --user "$PGUSER" --dbname "$DB" --psql-cmd "$OTB_PSQL"; }

echo "[1/5] 重建数据库 $DB"
sql postgres -c "drop database if exists $DB" -c "create database $DB"

echo "[2/5] 装载夹具（ih_invalid_k_v_uk 的 duplicate key 报错是预期内的）"
"${PSQL[@]}" "host=$PGHOST port=$PGPORT user=$PGUSER dbname=$DB" -X -q < "$HERE/fixture.sql" > "$OUT/fixture.log" 2>&1 || true
grep -E 'ERROR' "$OUT/fixture.log" || true
sleep 2   # DN 统计收集器异步上报

echo "[3/5] doctor"
set +e
cli doctor --format text | tee "$OUT/doctor.txt"; rc_doctor=${PIPESTATUS[0]}

echo "[4/5] check（direct 与 execute-direct 两种模式），并保存快照用于离线复现"
cli check --format json --save-snapshot "$OUT/snapshot.json" > "$OUT/check-direct.json"; rc_direct=$?
cli check --format text > "$OUT/check-direct.txt"
cli check --format json --mode execute-direct > "$OUT/check-execute-direct.json"; rc_ed=$?
cli index-usage --format text --table public.ih_redundant > "$OUT/index-usage.txt"; rc_usage=$?
python3 "$ROOT/scripts/otb_index_health.py" check --format json --from-snapshot "$OUT/snapshot.json" > "$OUT/check-replay.json"; rc_replay=$?
set -e
echo "exit codes: doctor=$rc_doctor direct=$rc_direct execute-direct=$rc_ed index-usage=$rc_usage replay=$rc_replay" | tee "$OUT/exit-codes.txt"

echo "[5/5] 断言"
(cd "$ROOT" && python3 tests/live/assert_live.py examples/live/check-direct.json examples/live/check-execute-direct.json examples/live/check-replay.json \
  --exit-codes "$rc_doctor" "$rc_direct" "$rc_ed" "$rc_usage" "$rc_replay") | tee "$OUT/assert.txt"

if [[ "${KEEP_DB:-0}" != 1 ]]; then
  sql postgres -c "drop database $DB"
  echo "已删除 $DB"
fi
