#!/usr/bin/env python3
"""突变自检：逐个破坏关键判断，确认单元测试能发现。用法：python3 tests/mutation_check.py"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "scripts", "otb_index_health.py")

MUTANTS = {
    "前缀判断忽略排序规则": ('and short["indcollation"].split() == long["indcollation"].split()[:n]', "and True"),
    "唯一索引作为前缀也判冗余": ('elif _is_prefix(a, b) and not a["is_unique"]:', "elif _is_prefix(a, b):"),
    "忽略部分索引谓词差异": ('if (a.get("predicate") or "") != (b.get("predicate") or ""):\n                        continue', "pass"),
    "主键/约束索引可被报未使用": ('if idx["is_primary"] or idx["backs_constraint"]:\n                continue', "pass"),
    "只看 CN 上的 indisvalid": ('if invalid_cn or agg["invalid_on"]:', "if invalid_cn:"),
    "去掉只读事务": ('"BEGIN TRANSACTION READ ONLY;\\n"', '"BEGIN;\\n"'),
    "不识别计数器重复累加": ("elif ratio >= opts.stale_ratio and inflated:", "elif False:"),
    "DN 采集失败时不降级": ('severity = "info" if (too_short or partial) else "warning"',
                       'severity = "info" if too_short else "warning"'),
}


def main():
    src = open(SRC, encoding="utf-8").read()
    missed = 0
    for name, (old, new) in MUTANTS.items():
        if old not in src:
            print(f"跳过（源码已变化，找不到原句）：{name}")
            missed += 1
            continue
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "scripts"))
            shutil.copytree(os.path.join(ROOT, "tests"), os.path.join(tmp, "tests"))
            with open(os.path.join(tmp, "scripts", "otb_index_health.py"), "w", encoding="utf-8") as fh:
                fh.write(src.replace(old, new, 1))
            r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                               cwd=tmp, capture_output=True, text=True)
        m = re.search(r"FAILED \((.*)\)", r.stderr)
        caught = r.returncode != 0
        missed += 0 if caught else 1
        print(f"{'被发现' if caught else '未发现'}  {name}  {m.group(1) if m else ''}")
    print(f"\n{len(MUTANTS) - missed}/{len(MUTANTS)} 个突变被单元测试发现")
    sys.exit(1 if missed else 0)


if __name__ == "__main__":
    main()
