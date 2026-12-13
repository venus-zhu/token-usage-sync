# -*- coding: utf-8 -*-
"""双机同步自检。

不修改任何文件，只读取并报告：
  - 本机角色
  - 两份账本的行数 / 工具明细
  - 合并结果行数与总量
  - 与远端的差异
  - 关键文件是否齐全
"""
import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.abspath(__file__))
PKG = os.environ.get("TOKEN_PKG", os.path.dirname(REPO))
MACHINE = os.environ.get("TOKEN_SYNC_MACHINE", "PC_B")
BRANCH = os.environ.get("TOKEN_SYNC_BRANCH", "main")
REMOTE = os.environ.get("TOKEN_SYNC_REMOTE", "origin")
ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0")


def try_out(args):
    try:
        p = subprocess.run(args, cwd=REPO, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=ENV, timeout=60)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


def read_ledger(path):
    rows = []
    if not os.path.isfile(path):
        return rows
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def summarize(rows):
    by_tool = {}
    for o in rows:
        t = o.get("tool") or "unknown"
        by_tool[t] = by_tool.get(t, 0) + (o.get("total", 0) or 0)
    return by_tool


def fmt(n):
    if n >= 100000000:
        return "%.2f 亿" % (n / 100000000.0)
    if n >= 10000:
        return "%.1f 万" % (n / 10000.0)
    return str(n)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    print("=" * 60)
    print("本机角色 :", MACHINE)
    print("整包路径 :", PKG)
    print("仓库路径 :", REPO)
    print("Python   :", sys.version.split()[0], "|", sys.executable)

    print("-" * 60)
    ok = True
    for need in ("usage_ledger.jsonl", "update_merge_docs.py"):
        p = os.path.join(PKG, need)
        exist = os.path.isfile(p)
        ok = ok and exist
        print("%-24s %s" % (need, "OK" if exist else "缺失"))
    base = os.path.join(REPO, "MERGED", "merge_baseline.json")
    print("%-24s %s" % ("merge_baseline.json", "OK" if os.path.isfile(base) else "缺失"))

    print("-" * 60)
    totals = {}
    for name in ("PC_A", "PC_B"):
        rows = read_ledger(os.path.join(REPO, name, "usage_ledger.jsonl"))
        by_tool = summarize(rows)
        totals[name] = sum(by_tool.values())
        mark = " ← 本机" if name == MACHINE else ""
        print("%s 行数=%-4d 合计=%-12s %s%s" % (
            name, len(rows), fmt(totals[name]),
            ", ".join("%s:%s" % (k, fmt(v)) for k, v in sorted(by_tool.items())) or "-",
            mark))

    merged_path = os.path.join(REPO, "MERGED", "merged_ledger.jsonl")
    merged = read_ledger(merged_path)
    print("%s 行数=%-4d 合计=%s" % ("MERGED", len(merged), fmt(sum(summarize(merged).values()))))

    print("-" * 60)
    code, out, err = try_out(["git", "remote"])
    if REMOTE not in out.split():
        print("远端       : 未配置 %s" % REMOTE)
        ok = False
    else:
        code, out, _ = try_out(["git", "fetch", REMOTE, BRANCH])
        if code != 0:
            print("远端       : fetch 失败（可能是凭据或网络），先用本地状态")
        else:
            code, ahead, _ = try_out(["git", "rev-list", "--count",
                                      "%s/%s..HEAD" % (REMOTE, BRANCH)])
            code2, behind, _ = try_out(["git", "rev-list", "--count",
                                        "HEAD..%s/%s" % (REMOTE, BRANCH)])
            print("本地领先   : %s 个提交" % (ahead or "?"))
            print("落后远端   : %s 个提交" % (behind or "?"))
            if behind and behind.strip() not in ("0", ""):
                print("            → 需要运行 sync_github.py 拉取合并")

    print("-" * 60)
    print("结论       :", "结构完整" if ok else "有缺失项，按 README 第 8 节排查")
    print("=" * 60)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
