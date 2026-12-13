# -*- coding: utf-8 -*-
"""刷新本地 usage_ledger.jsonl：按 (日期, 工具, 模型) 补写「比账本里更大」的完整取值。

为什么需要它
------------
悬浮窗的 save_daily_ledger() 有三条硬限制：
  1. 只在悬浮窗运行时才写账本（窗口没开 = 账本不更新）
  2. 只写 time.strftime("%Y-%m-%d")，即「今天」
  3. 跨日之后，「昨天」这一行永远不再被更新

于是 23:00 同步之后、到 24:00 之间的用量，如果窗口在 23:30 被关掉、或机器休眠到第二天，
就再也不会进入账本（因为那时 today 已经变成新的一天），这部分数据会永久缺失。

本脚本用「与悬浮窗完全相同的扫描器」重扫本地日志，按日期分桶重算，
再把比账本现有值更大的行补写进去。因此它可以在任意时刻把「昨天」补成完整值。

安全边界
--------
- 只追加（append），从不改写或删除历史行；
- 只写「更大」的值，绝不回退（合并端也是取 max，双向一致）；
- 不写 widget_state.json，不干扰悬浮窗；
- 与悬浮窗并发写同一账本时，因为双方都只追加递增行，merge=max 会自动取到正确的那个。

用法
----
  python ledger_refresh.py              # 默认补齐基线日之后的所有日期（可自愈）
  python ledger_refresh.py --days 2     # 只看最近 2 天
  python ledger_refresh.py --dry-run    # 只看会补什么，不落盘
"""
import datetime
import json
import os
import sys
import time

# pythonw.exe 下 stdout 是 None，先兜底，避免 print 抛 AttributeError
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = sys.stdout

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))


def _find_pkg(start):
    """向上找 usage_ledger.jsonl 所在目录（脚本在仓库 bin/ 下，整包根目录才是账本所在）。
    也支持用 TOKEN_PKG 环境变量显式覆盖。"""
    d = start
    for _ in range(5):
        if os.path.isfile(os.path.join(d, "usage_ledger.jsonl")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return start


PKG = os.environ.get("TOKEN_PKG") or _find_pkg(HERE)

# token_widget.py 已纳入版本管理，放在 token-usage-sync/app/；整包根目录的旧副本仅作兜底
APP = os.path.join(os.path.dirname(HERE), "app")
if os.path.isfile(os.path.join(APP, "token_widget.py")):
    if APP not in sys.path:
        sys.path.insert(0, APP)
elif PKG not in sys.path:
    sys.path.insert(0, PKG)

import token_widget as tw  # noqa: E402  (需要先设置好 sys.path)

LEDGER = os.path.join(PKG, "usage_ledger.jsonl")
STATE = tw.STATE_FILE


def _merge_into(dst, models_by_date):
    """把 {日期: {模型: [总,入,出]}} 累加进 dst（同结构）。"""
    for dt, models in (models_by_date or {}).items():
        bucket = dst.setdefault(dt, {})
        for model, cell in models.items():
            tgt = bucket.setdefault(model, [0, 0, 0])
            for i in range(3):
                try:
                    tgt[i] += int(cell[i] or 0)
                except (TypeError, IndexError):
                    pass


def scan_all_tools():
    """全量重扫所有工具，返回 {工具: {日期: {模型: [总,入,出]}}}。"""
    scanners = {k: tw.Scanner(k) for k in tw.TOOL_KEYS}

    # 载入 widget_state.json 里的 retired —— 与悬浮窗 load_retired() 保持同一口径
    # （已从磁盘消失、但用量被固化的文件，只能从这里取回）
    try:
        full = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        full = {}
    for tool, r in (full.get("retired") or {}).items():
        if tool == "dsh":                 # 悬浮窗同样跳过（历史被 retire bug 污染过）
            continue
        sc = scanners.get(tool)
        if sc is not None and isinstance(r, dict):
            sc.retired = r
    for tool, names in (full.get("retired_names") or {}).items():
        sc = scanners.get(tool)
        if sc is not None and isinstance(names, list):
            sc.retired_names = set(names)

    totals = {}
    for key, sc in scanners.items():
        per = {}
        try:
            sc.scan()
        except Exception as exc:
            print("  [warn] %s 扫描失败: %s" % (key, exc))
            totals[key] = per
            continue
        for st in list(sc.files.values()):
            _merge_into(per, st.dates)
        _merge_into(per, sc.retired)
        # 特例：DSH 新版会话的累积不落在 files 里，而在 _dsh_sess_st
        extra = getattr(sc, "_dsh_sess_st", None)
        if extra is not None:
            _merge_into(per, getattr(extra, "dates", None))
        totals[key] = per
    return totals


def read_ledger_max(path):
    """读账本，返回 {(日期,工具,模型): [总,入,出]}（同键取 total 最大者）。"""
    best = {}
    if not os.path.isfile(path):
        return best
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            k = (o.get("date"), o.get("tool"), o.get("model") or "unknown")
            v = [int(o.get("total") or 0), int(o.get("input") or 0), int(o.get("output") or 0)]
            cur = best.get(k)
            if cur is None or v[0] > cur[0]:
                best[k] = v
    return best


def baseline_floor():
    """基线日：merge_baseline.json 里「旧机器截至当日」的累计已经包含了这一天之前的所有用量。

    所以早于该日的逐日行绝不能再写进账本，否则「基线 + 逐日求和」会把同一段用量算两遍。
    """
    p = os.path.join(PKG, "token-usage-sync", "MERGED", "merge_baseline.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
        day = (d.get("migrated_at") or "")[:10]
        if len(day) == 10:
            return day
    except Exception:
        pass
    return (datetime.date.today() - datetime.timedelta(days=1)).isoformat()


def target_dates(days, floor):
    """days<=0 表示「基线日之后的全部日期」（默认，可自愈任何一天的历史欠账）。"""
    today = datetime.date.today()
    if days and days > 0:
        span = days
    else:
        try:
            span = (today - datetime.date.fromisoformat(floor)).days + 1
        except Exception:
            span = 2
    out = []
    for i in range(max(1, span)):
        d = (today - datetime.timedelta(days=i)).isoformat()
        if d >= floor:                    # 基线日之前的日期一律不碰
            out.append(d)
    return out


def main(argv):
    days = 0
    dry = "--dry-run" in argv
    for i, a in enumerate(argv):
        if a == "--days" and i + 1 < len(argv):
            days = int(argv[i + 1])

    floor = baseline_floor()
    dates = sorted(target_dates(days, floor))
    print("[refresh] 包目录: %s" % PKG)
    print("[refresh] 基线日: %s（此日之前的逐日行不补，避免与基线重复计数）" % floor)
    print("[refresh] 目标日期: %s (共 %d 天)" % (", ".join(dates) or "无", len(dates)))
    if not dates:
        print("[refresh] 没有可补的日期")
        return 0

    totals = scan_all_tools()
    best = read_ledger_max(LEDGER)

    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    new_rows = []
    for tool in sorted(totals):
        per = totals[tool]
        for dt in dates:
            for model, cell in (per.get(dt) or {}).items():
                if not cell or int(cell[0] or 0) <= 0:
                    continue
                k = (dt, tool, model)
                prev = best.get(k)
                cur_total = int(cell[0] or 0)
                if prev is not None and cur_total <= prev[0]:
                    continue
                new_rows.append({
                    "date": dt, "tool": tool, "model": model,
                    "total": cur_total,
                    "input": int(cell[1] or 0),
                    "output": int(cell[2] or 0),
                    "saved_at": now,
                })

    new_rows.sort(key=lambda r: (r["date"], r["tool"], r["model"]))
    if not new_rows:
        print("[refresh] 账本已是最新，无需补写")
        return 0

    for r in new_rows:
        prev = best.get((r["date"], r["tool"], r["model"]))
        delta = "" if prev is None else " (+%d)" % (r["total"] - prev[0])
        print("  %s %-12s %-28s %12d%s" % (r["date"], r["tool"], r["model"], r["total"], delta))

    if dry:
        print("[refresh] --dry-run：以上 %d 行未写入" % len(new_rows))
        return 0

    try:
        with open(LEDGER, "a", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r, ensure_ascii=False) for r in new_rows) + "\n")
    except Exception as exc:
        print("[refresh] 写账本失败: %s" % exc)
        return 1

    print("[refresh] 已补写 %d 行 -> %s" % (len(new_rows), LEDGER))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
