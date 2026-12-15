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
MAX_PEER_WAIT = merge_core.MAX_PEER_WAIT      # 对面上传未完成时最多等 10 分钟
PEER_POLL = merge_core.PEER_POLL              # 轮询间隔


def wait_peer_uploaded():
    """合并前确认对面账本已带完成暗号，避免读到"传一半"的账本。

    场景：两台同时同步，或对面 git push 失败改走 GitHub API 逐文件上传时，
    本机可能 fetch 到"账本已更新、暗号还没到"的中间态。若此时合并，
    会把残缺账本当完整数据写进 MERGED 并推上去，造成永久少算。

    做法：校验对面账本 sha 与其 upload_done.json 是否一致。
      · 不一致 -> 每 PEER_POLL 秒重新 fetch + 校验，最多等 MAX_PEER_WAIT 秒；
      · 超时   -> 不无限等（对面可能掉线），打印警告后用当前能拿到的数据合并，
                  由 guard_push 阻挡明显缩水的推送；
      · 从未有过暗号的旧账本 -> 视为未启用协议，直接用现有数据，不阻塞。
    返回 (waited_seconds, status)。
    """
    peer = "PC_A" if sg.MACHINE == "PC_B" else "PC_B"
    done = merge_core.read_done(REPO, peer)
    if not done:
        # 对面还没启用暗号协议（旧版本/首次同步），不等待，按现有数据合并
        return 0, "no_stamp_legacy"
    waited = 0
    while waited < MAX_PEER_WAIT:
        ok, detail = merge_core.verify_done(REPO, peer)
        if ok:
            return waited, "ok"
        if waited == 0:
            print("handshake: %s 账本未完成(%s)，等待上传完成暗号…" % (peer, detail))
        time.sleep(PEER_POLL)
        waited += PEER_POLL
        sg.sync_from_remote()                 # 重新拉取，等对面把账本+暗号一起推上来
    ok, detail = merge_core.verify_done(REPO, peer)
    if ok:
        return waited, "ok"
    # 超时降级：不卡死同步；guard_push 会在总量明显缩水时拦下错误推送
    print("warn: 等待 %s 上传完成暗号超时(%ds, %s)，按现有数据合并（对面可能掉线）"
          % (peer, MAX_PEER_WAIT, detail))
    return waited, "timeout_degraded"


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
    _, stats = merge_core.build_merged(REPO, policy)

    # 写完本机账本后落"上传完成暗号"，与账本在同一次 commit 提交，
    # 对面 fetch 到的账本和暗号必然配套。
    mine_rows = sum(1 for _ in merge_core._rows(dst))
    mine_total = sum(v[0] for v in merge_core.load_machine(dst).values())
    stamp = merge_core.write_done(REPO, sg.MACHINE, rows=mine_rows, total=mine_total)

    merged, stats = merge_core.build_merged(REPO, policy)
    total = sum(v[0] for v in merged.values())
    path = merge_core.write_merged(merged, REPO, sg.PKG)
    # 悬浮窗的"完整累计"要读整包根目录的基线，这里一并复制过去；
    # 缺了它会在不知情的情况下静默回退成"仅本机"口径。
    try:
        shutil.copyfile(os.path.join(REPO, "MERGED", "merge_baseline.json"),
                        os.path.join(sg.PKG, "merge_baseline.json"))
    except Exception as exc:
        print("warn: copy merge_baseline.json failed:", exc)
    print("machine: %s | merged rows: %d | total: %d | sum_from=%s | 相加 %d / 取max %d / 扣共用 %d | "
          "A键=%d B键=%d -> %s"
          % (sg.MACHINE, stats["rows"], total, stats["sum_from"], stats["summed"],
             stats["maxed"], stats.get("subtracted", 0), stats["a_keys"], stats["b_keys"], path))
    print("handshake: 本机暗号已写 rows=%d total=%d sha=%s"
          % (stamp["rows"], stamp["total"], (stamp["ledger_sha256"] or "")[:12]))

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

    # R13b: 用仓库内的算法算 Σ 历史累计（不依赖整包根目录的 update_merge_docs.py，
    # 那个文件不进 git、修复传不到 PC_A）。写成 <本机>/merged_total.json 暗号，
    # 与账本同一次提交上传；再读对面那份比对两机累计是否一致。
    try:
        cumulative = merge_core.compute_cumulative(REPO, sg.PKG)
        total_stamp = merge_core.write_merged_total(REPO, sg.MACHINE, cumulative)
        print("merge-total: 本机已写 %s Σ=%s (computed_at=%s)"
              % (merge_core.TOTAL_NAME, format(total_stamp["sigma"], ","),
                 total_stamp["computed_at"]))
    except Exception as exc:
        print("warn: 写累计暗号失败:", exc)
    return total


def check_totals():
    """R13: 比对两机上传的 Σ 历史累计是否一致（检查项，不阻塞同步）。"""
    try:
        status, detail = merge_core.compare_merged_totals(REPO)
        print("merge-total check: %s | %s" % (status, detail))
        if status == "mismatch":
            print("warn: 两机累计不一致，请核对 merge_baseline / retired / 合并账本口径")
        return status
    except Exception as exc:
        print("warn: 累计暗号比对失败:", exc)
        return "error"


def main():
    # 角色必须显式设置：默认值是 PC_B，忘设会误写对方目录
    if os.environ.get("TOKEN_SYNC_MACHINE") not in ("PC_A", "PC_B"):
        raise SystemExit("请先设置 TOKEN_SYNC_MACHINE=PC_A 或 PC_B 再运行 sync_v2.py")

    sg.ensure_repo()
    sg.sync_from_remote()
    # 合并前确认对面账本已完整上传；中途同步/掉线时最多等 10 分钟，超时降级不卡死。
    _waited, _hs = wait_peer_uploaded()
    print("handshake: 对面账本校验=%s 等待=%ds" % (_hs, _waited))
    total = rebuild_v2()
    check_totals()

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
    wait_peer_uploaded()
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
