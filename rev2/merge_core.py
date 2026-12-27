# -*- coding: utf-8 -*-
"""合并核心（修订版 v2）：机内去重、机间按时期决定相加或取大。

为什么不能只用一条规则
----------------------
账本里每一行是「当天累计快照」，同一台机器一天内会追加很多行
（例：18,690,287 -> 19,860,554 -> 21,037,571）。这些是**同一段用量的递进快照**，
所以：

  · 机内（同一台机器的多行）→ 必须取 max，加则会重复。

两台机器之间则要分时期，因为它们的关系变过一次：

  · 迁移日及以前（<= sum_from 前一天）：两台共用同一份历史。
    换机时整个包被复制，所以两边对同一段用量报出**完全相同**的数字。
    此时相加 = 重复，必须取 max。

  · 迁移日之后（>= sum_from）：两台各自从本机日志产生新用量，互不相交。
    （实测：A 的 zcode 库在 17:59 后不再变化，B 一直写到 18:46 也影响不到它；
      A 的 codex 今日为 0，而 B 为 1327 万。）
    此时取 max = 遗漏，必须相加。

最终：
  MERGED[(日期,工具,模型)] = max_A, max_B  当 日期 <  sum_from
                            = max_A + max_B 当 日期 >= sum_from

登记基线（merge_baseline.json）是「账本时代之前的累计」，与本文件无关，不在此相加。
"""
import hashlib
import json
import os
import time

DEFAULT_SPLIT = "2026-12-14"          # 从这一天起，两机用量相加
MACHINES = ("PC_A", "PC_B")
DONE_NAME = "upload_done.json"        # 上传完成暗号（与账本同提交，原子落地）
TOTAL_NAME = "merged_total.json"      # R13: 合并后的「所有历史累计」暗号，两机各自上传后比对
MAX_PEER_WAIT = 600                   # 对面上传未完成时最多等 10 分钟（对手全量 refresh+合并+API 上传实测约 12 分钟，300s 不够）
PEER_POLL = 10                        # 暗号轮询间隔（秒）


def _sha256_file(path):
    """按 LF 规范化后的字节求 SHA-256（R15）。

    Windows 上 core.autocrlf=true 会把仓库中的 LF 账本检出成 CRLF，
    而 upload_done.json 的 ledger_sha256 是 LF 基准。若直接对原始字节求哈希，
    verify_done() 会在每次新检出对面账本后恒报 hash_mismatch，
    导致握手白等 MAX_PEER_WAIT 秒。统一规范化 CRLF -> LF 后，
    两种工作区检出结果一致，且与两机已有的 LF 暗号向后兼容。
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()
    except OSError:
        return None


def read_done(repo, machine):
    """读某机的上传完成暗号；缺文件/坏 JSON 返回 None。"""
    p = os.path.join(repo, machine, DONE_NAME)
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def write_done(repo, machine, rows=0, total=0):
    """写完本机账本后落暗号：sha 绑定账本当前内容 + 行数 + 总量 + 完成时间。

    必须与账本在同一次 git commit 里提交，这样对面 fetch 到的账本和暗号永远配套。
    """
    ledger = os.path.join(repo, machine, "usage_ledger.jsonl")
    data = {
        "machine": machine,
        "ledger_sha256": _sha256_file(ledger),
        "rows": rows,
        "total": total,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    p = os.path.join(repo, machine, DONE_NAME)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, sort_keys=True)
    return data


def verify_done(repo, machine):
    """校验某机的账本是否有配套暗号且内容一致。

    返回 (ok, detail)。ok=False 表示"这份账本不能确信传完整了"：
      - 缺暗号      -> no_stamp
      - 内容变了   -> hash_mismatch（账本在暗号之后又被改动，疑似正在上传/中断）
      - 行数不符   -> rows_mismatch
    """
    ledger = os.path.join(repo, machine, "usage_ledger.jsonl")
    done = read_done(repo, machine)
    if not done:
        return False, "no_stamp"
    cur = _sha256_file(ledger)
    want = done.get("ledger_sha256")
    if not cur or cur != want:
        return False, "hash_mismatch"
    try:
        actual_rows = sum(1 for _ in _rows(ledger))
    except Exception:
        actual_rows = -1
    if actual_rows >= 0 and done.get("rows") not in (None, actual_rows):
        return False, "rows_mismatch"
    return True, "ok"


TOOLS = ("codex", "workbuddy", "zcode", "kimi", "antigravity", "dsh", "claude")
MANUAL_KIMI = 999912553   # 与 update_merge_docs.py 一致：丢失明细的历史总额


def compute_cumulative(repo, pkg):
    """R13b: 在仓库内算「Σ 全部 Agent（不含 Claude）」历史累计，返回 stamp。

    原来这段逻辑写在整包根目录的 update_merge_docs.py 里，而那个文件**不进 git**，
    导致修复无法传给 PC_A。搬进仓库后，两机 git pull 即可拿到同一套算法。

    数据来源：
      - 基线   : <repo>/MERGED/merge_baseline.json（随仓库同步，两机一致）
      - 合并增量: <repo>/MERGED/merged_ledger.jsonl（build_merged 刚写过）
      - retired: <pkg>/widget_state.json（本机历史归档，属本机数据不同步；
                  两机 retired 若不同，算出的 sigma 就不同 → 比对正好能发现）
    """
    base = {}
    try:
        with open(os.path.join(repo, "MERGED", "merge_baseline.json"), encoding="utf-8") as fh:
            base = (json.load(fh).get("baseline") or {})
    except Exception:
        pass

    retired_codex = 0
    try:
        with open(os.path.join(pkg, "widget_state.json"), encoding="utf-8") as fh:
            retired = (json.load(fh).get("retired") or {})
        retired_codex = sum(
            c[0] for day in (retired.get("codex") or {}).values() for c in day.values())
    except Exception:
        pass

    base_by_tool = {}
    for t in TOOLS:
        extra = int(base.get(t, 0) or 0)
        if t == "codex":
            base_by_tool[t] = retired_codex + extra
        elif t == "kimi":
            base_by_tool[t] = MANUAL_KIMI + extra
        else:
            base_by_tool[t] = extra

    # 合并账本按 (date, tool, model) 取 max，与 update_merge_docs.load_ledger() 同口径
    per_key = {}
    for o in _rows(os.path.join(repo, "MERGED", "merged_ledger.jsonl")):
        k = (o.get("date"), o.get("tool"), o.get("model") or "unknown")
        v = int(o.get("total") or 0)
        if v > per_key.get(k, 0):
            per_key[k] = v
    local_by_tool = {t: 0 for t in TOOLS}
    for (_dt, tool, _model), v in per_key.items():
        if tool in local_by_tool:
            local_by_tool[tool] += v

    cum = {t: base_by_tool[t] + local_by_tool[t] for t in TOOLS}
    sigma = sum(cum[t] for t in TOOLS if t != "claude")
    return {
        "sigma": sigma,
        "sigma_measured": sigma - MANUAL_KIMI,
        "manual_kimi": MANUAL_KIMI,
        "by_tool": cum,
        "merged_rows": len(per_key),
        "merged_total": sum(per_key.values()),
        "computed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def write_merged_total(repo, machine, stamp):
    """R13: 合并完成后把「所有历史累计」写成暗号，与账本同提交上传。

    stamp 来自整包根目录 update_merge_docs.py 生成的 merge_total.json，
    sigma 与 Token数据总表.md 的「Σ 全部 Agent（不含 Claude）」同源同算法。
    两台各自算完各自上传，再由 compare_merged_totals() 比对是否一致。
    """
    data = {
        "machine": machine,
        "sigma": int(stamp.get("sigma") or 0),
        "sigma_measured": int(stamp.get("sigma_measured") or 0),
        "manual_kimi": int(stamp.get("manual_kimi") or 0),
        "merged_rows": int(stamp.get("merged_rows") or 0),
        "merged_total": int(stamp.get("merged_total") or 0),
        "by_tool": stamp.get("by_tool") or {},
        "computed_at": stamp.get("computed_at") or time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    p = os.path.join(repo, machine, TOTAL_NAME)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, sort_keys=True)
    return data


def read_merged_total(repo, machine):
    """读某机上传的累计暗号；缺文件/坏 JSON 返回 None。"""
    p = os.path.join(repo, machine, TOTAL_NAME)
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def compare_merged_totals(repo, verbose=True):
    """R13: 比对两机上传的「所有历史累计」是否相同。

    两边都有暗号才比对：
      · 相同 -> ("match", ...)
      · 不同 -> ("mismatch", ...)  说明两机口径/数据不一致，需排查
      · 缺一边 -> ("incomplete", ...) 对面还是旧版本/未上传，不阻塞
    容忍 1 token 的四舍五入差异；比对基于 sigma（不含 Claude 的累计总数）。
    """
    a = read_merged_total(repo, "PC_A")
    b = read_merged_total(repo, "PC_B")
    if not a or not b:
        missing = "PC_A" if not a else "PC_B"
        return "incomplete", "缺 %s 的累计暗号（对面未升级/未上传），暂不比对" % missing
    sa = int(a.get("sigma") or 0)
    sb = int(b.get("sigma") or 0)
    diff = sa - sb
    if abs(diff) <= 1:
        return "match", "两机 Σ 历史累计一致 = %s（A=%s B=%s）" % (
            format(sa, ","), format(sa, ","), format(sb, ","))
    return "mismatch", "两机 Σ 历史累计不一致！A=%s B=%s 差=%s" % (
        format(sa, ","), format(sb, ","), format(diff, ","))


def load_policy(repo):
    """读 MERGED/merge_policy.json；缺失时用默认值（不落盘，避免无谓改动）。"""
    p = os.path.join(repo, "MERGED", "merge_policy.json")
    policy = {"version": 2, "sum_from": DEFAULT_SPLIT}
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        if d.get("sum_from"):
            policy["sum_from"] = str(d["sum_from"])[:10]
    except Exception:
        pass
    return policy


def load_overlap(repo):
    """读 MERGED/merge_overlap.json：迁移时被复制到本机的共同历史量。

    换机时整个包被复制，两台对同一段用量都会报数；这部分在相加时必须减掉，
    否则同一段用量被算两次。按 (日期, 工具, 模型) -> [总,入,出] 记账。
    """
    p = os.path.join(repo, "MERGED", "merge_overlap.json")
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        return d.get("overlap") or {}
    except Exception:
        return {}


def _rows(path):
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def load_machine(path):
    """单机账本 -> {(日期,工具,模型): [总,入,出]}，机内按 total 取 max（望远镜快照去重）。"""
    per = {}
    for o in _rows(path):
        dt = o.get("date")
        if not dt:
            continue
        k = (dt, o.get("tool"), o.get("model") or "unknown")
        v = [int(o.get("total") or 0), int(o.get("input") or 0), int(o.get("output") or 0)]
        cur = per.get(k)
        if cur is None or v[0] > cur[0]:
            per[k] = v                       # 取该机该键的最大快照，整行替换（入/出跟着最大 total 走）
    return per


def build_merged(repo, policy=None):
    """返回 (merged, stats)。merged: {(日期,工具,模型): [总,入,出]}。"""
    policy = policy or load_policy(repo)
    split = policy["sum_from"]

    per_machine = {}
    for m in MACHINES:
        per_machine[m] = load_machine(os.path.join(repo, m, "usage_ledger.jsonl"))

    merged = {}
    keys = set()
    for m in MACHINES:
        keys |= set(per_machine[m].keys())

    overlap = load_overlap(repo)
    summed = taken_max = subtract = 0
    for k in keys:
        date_iso = k[0]
        vals = [per_machine[m][k] for m in MACHINES if k in per_machine[m]]
        if date_iso >= split:
            cell = [0, 0, 0]
            for v in vals:
                for i in range(3):
                    cell[i] += v[i]
            # 扣掉迁移时被复制的共同历史，避免同一段用量被两台各算一次
            ov = ((overlap.get(date_iso) or {}).get(k[1]) or {}).get(k[2])
            if ov and cell[0] > 0:
                floor = max(v[0] for v in vals)      # 合并后不应低于任一单机
                sub = cell[0] - int(ov[0] or 0)
                if sub < floor:
                    scale = float(floor) / cell[0]   # 扣到低于单机时按比例回收
                    cell = [floor, int(cell[1] * scale), int(cell[2] * scale)]
                else:
                    cell[0] = sub
                    cell[1] = max(0, cell[1] - int(ov[1] or 0))
                    cell[2] = max(0, cell[2] - int(ov[2] or 0))
                subtract += 1
            summed += 1
        else:
            cell = list(max(vals, key=lambda x: x[0]))
            taken_max += 1
        merged[k] = cell

    stats = {"rows": len(merged), "summed": summed, "maxed": taken_max,
             "subtracted": subtract, "sum_from": split,
             "a_keys": len(per_machine["PC_A"]), "b_keys": len(per_machine["PC_B"])}
    return merged, stats


def write_merged(merged, repo, pkg):
    """写 MERGED/merged_ledger.jsonl，并同步一份到整包根目录。"""
    path = os.path.join(repo, "MERGED", "merged_ledger.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(path, "w", encoding="utf-8") as fh:
        for (dt, tool, model), v in sorted(
                merged.items(), key=lambda x: (str(x[0][0]), str(x[0][1]), str(x[0][2]))):
            fh.write(json.dumps({
                "date": dt, "tool": tool, "model": model,
                "total": v[0], "input": v[1], "output": v[2],
                "saved_at": now,
            }, ensure_ascii=False) + "\n")
    if pkg:
        try:
            with open(os.path.join(pkg, "merged_ledger.jsonl"), "w", encoding="utf-8") as fh:
                with open(path, encoding="utf-8") as src:
                    fh.write(src.read())
        except Exception:
            pass
    return path
