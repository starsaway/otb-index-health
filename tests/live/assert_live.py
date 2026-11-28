#!/usr/bin/env python3
"""对 run_live.sh 产生的报告做断言：每一类问题都要被发现，反例不能被误报。"""
import argparse
import os
import json
import sys

EXPECTED = [
    # (check, object, severity)
    ("invalid-index", "public.ih_invalid_k_v_uk", "critical"),
    ("missing-stats", "public.ih_nostats", "critical"),
    ("stale-stats", "public.ih_truncated", "critical"),
    ("stale-stats", "public.ih_stale", "warning"),
    ("redundant-index", "public.ih_redundant_buyer", "warning"),
    ("redundant-index", "public.ih_redundant_seller_b", "warning"),
    ("too-many-indexes", "public.ih_many", "warning"),
    ("too-many-indexes", "public.ih_redundant", "warning"),
]

# 这些对象不应出现在指定检查里
MUST_NOT = [
    ("redundant-index", "public.ih_redundant_remark"),       # 与 remark_c 排序规则不同
    ("redundant-index", "public.ih_redundant_remark_c"),
    ("redundant-index", "public.ih_redundant_seller_part"),  # 谓词不同
    ("redundant-index", "public.ih_redundant_seller_a"),     # 相同键只删一个
    ("redundant-index", "public.ih_redundant_pkey"),         # 主键永远保留
    ("unused-index", "public.ih_healthy_pkey"),              # 主键不报未使用
    ("unused-index", "public.ih_invalid_k_v_uk"),            # INVALID 只在 invalid-index 里报
]
HEALTHY_TABLE = "public.ih_healthy"


def check_report(path):
    with open(path, encoding="utf-8") as fh:
        rep = json.load(fh)
    got = {(f["check"], f["object"]): f for f in rep["findings"]}
    fails = []
    for check, obj, sev in EXPECTED:
        f = got.get((check, obj))
        if f is None:
            fails.append(f"缺少 {check} {obj}")
        elif f["severity"] != sev:
            fails.append(f"{check} {obj} 的级别为 {f['severity']}，预期 {sev}")
    for check, obj in MUST_NOT:
        if (check, obj) in got:
            fails.append(f"误报 {check} {obj}")
    for (check, obj), f in got.items():
        if obj == HEALTHY_TABLE or obj.startswith("public.ih_healthy_"):
            if f["severity"] != "info":
                fails.append(f"健康对照表被报 {f['severity']}：{check} {obj}")
    if rep["status"] != "critical":
        fails.append(f"总体状态为 {rep['status']}，预期 critical")
    if rep.get("errors"):
        fails.append(f"采集错误：{rep['errors']}")
    if any(f["suggested_sql"] and not all(s.startswith(("DROP INDEX CONCURRENTLY", "ANALYZE", "--")) for s in f["suggested_sql"])
           for f in rep["findings"]):
        fails.append("建议 SQL 中出现了 DROP INDEX CONCURRENTLY / ANALYZE / 注释以外的语句")
    return rep, fails


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("reports", nargs="+")
    ap.add_argument("--exit-codes", nargs=5, type=int, metavar=("DOCTOR", "DIRECT", "EXEC_DIRECT", "USAGE", "REPLAY"))
    args = ap.parse_args()
    total_fail = 0
    keysets = []
    for path in args.reports:
        rep, fails = check_report(path)
        keysets.append({(f["check"], f["object"], f["severity"]) for f in rep["findings"]})
        mode = rep["cluster"]["mode"]
        print(f"{'PASS' if not fails else 'FAIL'}  {os.path.relpath(path)}  mode={mode}  status={rep['status']}  summary={rep['summary']}")
        for x in fails:
            print(f"      - {x}")
        total_fail += len(fails)
    if len(keysets) > 1 and any(k != keysets[0] for k in keysets[1:]):
        print("FAIL  不同采集模式 / 离线回放的发现集合不一致")
        for i, k in enumerate(keysets[1:], 1):
            print(f"      - 与第 1 份相比：多出 {sorted(k - keysets[0])}，缺少 {sorted(keysets[0] - k)}")
        total_fail += 1
    else:
        print("PASS  direct / execute-direct / 离线回放三份报告的发现集合一致")
    if args.exit_codes:
        expected = [0, 2, 2, 0, 2]
        ok = list(args.exit_codes) == expected
        print(f"{'PASS' if ok else 'FAIL'}  退出码 {list(args.exit_codes)}（预期 {expected}）")
        total_fail += 0 if ok else 1
    print(f"\n结果：{'全部通过' if total_fail == 0 else f'{total_fail} 项失败'}")
    sys.exit(0 if total_fail == 0 else 1)


if __name__ == "__main__":
    main()
