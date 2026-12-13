# -*- coding: utf-8 -*-
"""双机同步 v2：复用 v1 的 git 操作，只替换「合并」这一步。

与 v1 (sync_github.py) 的唯一区别：
  v1  rebuild()  -> 两台机器一律取 max
  v2  rebuild_v2() -> 机内取 max，机间按 merge_policy.json 的 sum_from 分时期
                      （之前取 max、之后相加）

git fetch / reset / checkout / push / API 兜底这些逻辑完全沿用 v1，不重写，
这样两台机器在网络行为上保持一致，避免出现"一套能推一套不能推"。
"""
import os
import shutil
import subprocess
import sys
import time

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = sys.stdout

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)                 # token-usage-sync/
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import sync_github as sg                      # noqa: E402  复用其 git 操作
import merge_core                             # noqa: E402

POLICY_PATH = os.path.join(REPO, "MERGED", "merge_policy.json")


def ensure_policy():
    """首次运行写一份默认策略，让两台机器读同一份文件。"""
    if os.path.isfile(POLICY_PATH):
        return
    os.makedirs(os.path.dirname(POLICY_PATH), exist_ok=True)
    with open(POLICY_PATH, "w", encoding="utf-8") as fh:
        fh.write(
            '{\n'
            '  "version": 2,\n'
            '  "sum_from": "%s",\n'
            '  "note": "日期 < sum_from 按 max 合并（迁移前两机共用同一段历史，相加会重复）；'
            '日期 >= sum_from 按 sum 合并（各自独立产生，取 max 会遗漏）"\n'
            '}\n' % merge_core.DEFAULT_SPLIT)
    print("init policy:", POLICY_PATH)


def rebuild_v2():
    src = os.path.join(sg.PKG, "usage_ledger.jsonl")
    dst = os.path.join(REPO, sg.MACHINE, "usage_ledger.jsonl")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.isfile(src):
        shutil.copyfile(src, dst)
        # 与 v1 的 rebuild() 保持同一格式：仓库内这份压缩成「每天每模型一行」。
        # 本地 usage_ledger.jsonl 仍是原始快照序列，不受影响；合并端仍按机内 max，
        # 所以压缩不丢任何数值，只是不再让快照行无限堆积。
        sg.write_ledger(dst, sg.load_ledger(dst))
    else:
        open(dst, "a", encoding="utf-8").close()

    ensure_policy()
    policy = merge_core.load_policy(REPO)
    merged, stats = merge_core.build_merged(REPO, policy)
    total = sum(v[0] for v in merged.values())
    path = merge_core.write_merged(merged, REPO, sg.PKG)
    print("machine: %s | merged rows: %d | total: %d | sum_from=%s | 相加 %d 行 / 取max %d 行 | "
          "A键=%d B键=%d -> %s"
          % (sg.MACHINE, stats["rows"], total, stats["sum_from"], stats["summed"],
             stats["maxed"], stats["a_keys"], stats["b_keys"], path))

    updater = os.path.join(sg.PKG, "update_merge_docs.py")
    if os.path.isfile(updater):
        p = subprocess.run([sys.executable, updater], cwd=sg.PKG,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        out = (p.stdout or "").strip()
        if out:
            print(out)
        if p.returncode != 0:
            print("warn: update_merge_docs.py failed:", (p.stderr or "").strip()[:400])
    return total


def main():
    # 角色必须显式设置：默认值是 PC_B，忘设会误写对方目录
    if os.environ.get("TOKEN_SYNC_MACHINE") not in ("PC_A", "PC_B"):
        raise SystemExit("请先设置 TOKEN_SYNC_MACHINE=PC_A 或 PC_B 再运行 sync_v2.py")

    sg.ensure_repo()
    sg.sync_from_remote()
    total = rebuild_v2()

    # 拉取失败/只合并到一半时，合并总量会缩水。此时绝不能推上去覆盖远端。
    if not sg.guard_push(total):
        sg.record_failure("guard: merged total shrank, push refused")
        return 1

    msg = "sync token ledger %s %s (merge v2)" % (sg.MACHINE, time.strftime("%Y-%m-%d %H:%M:%S"))

    if sg.commit_and_push(msg):
        sg.mark_success(total)
        return 0
    print("retry after refetch...")
    sg.sync_from_remote()
    total = rebuild_v2()
    if not sg.guard_push(total):
        sg.record_failure("guard: merged total shrank on retry, push refused")
        return 1
    if sg.commit_and_push(msg + " (retry)"):
        sg.mark_success(total)
        return 0
    sg.record_failure("push failed on both attempts")
    print("error: sync finished locally but push failed on both attempts")
    return 1


if __name__ == "__main__":
    sys.exit(main())
