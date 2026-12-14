# -*- coding: utf-8 -*-
"""
Token Monitor 桌面悬浮窗 —— 本地统计 Codex / WorkBuddy 的 token 用量(按模型分列)

数据源(只读,不修改任何文件):
  Codex    : ~/.codex/sessions/**/*.jsonl 与 ~/.codex/archived_sessions/**/*.jsonl
             取 token_count 事件的 last_token_usage 增量,按 turn_context.payload.model 归账;
             同时记录 rate_limits(5 小时窗口配额)。
  WorkBuddy: ~/.workbuddy-ai/projects/**/*.jsonl 与旧版 ~/.workbuddy/projects/**/*.jsonl
             含 usage 的消息行(model/usage 在顶层或 providerData 下),按该行 model 归账。
  DeepSeek Harness: 新版 ~/.dsh/sessions/**/session.v4.jsonl.zstd(多帧 zstd,经 node 解压,
             取 assistant/message 事件的 usage,按 message.source.model 归账,只补旧快照截止日之后);
             旧版 %APPDATA%/Deepseek-Harness-Desktop/dsh-home/dsh-usage-panel.sqlite 快照(历史累计)+
             ~/.claude/projects(Claude Code 路由的会话)。

解析思路参考 GitHub 开源项目 tokscale(junhoyeo/tokscale)与 token-monitor(Javis603/token-monitor),
此处为纯标准库的轻量实现(Python 3.8+,tkinter 悬浮窗)。扫描在后台线程进行,界面不卡顿。

用法:
  python token_widget.py          启动悬浮窗
  python token_widget.py --once   只在终端打印一次统计(调试用)
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import threading
import datetime
import urllib.request
import urllib.error
import tkinter as tk
from tkinter import font as tkfont

# ----------------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------------
HOME = os.path.expanduser("~")

TOOL_CONFIGS = {
    "codex": {
        "label": "Codex",
        "dirs": [
            os.path.join(HOME, ".codex", "sessions"),
            os.path.join(HOME, ".codex", "archived_sessions"),
        ],
    },
    "workbuddy": {
        "label": "WorkBuddy",
        "dirs": [
            os.path.join(HOME, ".workbuddy-ai", "projects"),
            os.path.join(HOME, ".workbuddy", "projects"),
        ],
    },
    "zcode": {
        "label": "ZCode",
        "dirs": [],
        # ZCode 用 db.sqlite 的 model_usage 表(逐请求带 model_id 与 token 明细)
        "sqlite_db": os.path.join(HOME, ".zcode", "cli", "db", "db.sqlite"),
        "sqlite_kind": "zcode",
    },
    "kimi": {
        "label": "Kimi",
        "dirs": [
            os.path.join(HOME, ".kimi-code", "sessions"),
            os.path.join(HOME, ".kimi_openclaw", "agents"),
        ],
        # 桌面版主进程日志的 kimi_work 分段遥测(采样;桌面版聊天完整用量在服务端)
        "kimi_desktop_logs": [
            os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                         "kimi-desktop", "logs", "main.log"),
            os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                         "kimi-desktop", "logs", "main.old.log"),
        ],
    },
    "claude": {
        "label": "Claude",
        "dirs": [
            # Claude Code(CLI)会话;桌面版自身不落盘 token,详见面板提示行
            os.path.join(HOME, ".claude", "projects"),
            # 桌面版的 Code/Agent 模式若产生会话,也一并纳入
            os.path.join(os.path.expandvars("%LOCALAPPDATA%"),
                         "Claude-Data", "claude_pzs8sxrjxfjjc", "claude-code-sessions"),
            os.path.join(os.path.expandvars("%LOCALAPPDATA%"),
                         "Claude-Data", "claude_pzs8sxrjxfjjc", "local-agent-mode-sessions"),
        ],
    },
    "antigravity": {
        "label": "Antigravity",
        "dirs": [
            # Google Antigravity 的会话日志(每个会话一个 brain/<id> 目录)
            os.path.join(HOME, ".gemini", "antigravity", "brain"),
        ],
    },
    "dsh": {
        "label": "DeepSeek Harness",
        "dirs": [],
        # 纯平台账单口径:已按 DeepSeek 开放平台账单校准,不再叠加本机 Claude Code(改由 Claude 面板显示)
        # DSH 桌面端的用量面板快照(按天聚合 + allTime 汇总;旧版安装才有,只覆盖到历史)
        "sqlite_db": os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                                  "Deepseek-Harness-Desktop", "dsh-home", "dsh-usage-panel.sqlite"),
        "sqlite_kind": "dsh",
        # 新版 DSH(独立安装)把每次请求的用量写进会话文件,由 node 助手解压提取
        "sessions_dir": os.path.join(HOME, ".dsh", "sessions"),
        "sessions_json": os.path.join(os.path.dirname(os.path.abspath(__file__)), "dsh_sessions.js"),
        "node_bin": None,             # 扫描时自动探测,见 _find_node()
    },
}

# 手动校准的历史基数:加入"累计"显示(不影响"今日")。
# kimi:用户估算总账 11.58 亿;2026-11-08 校准,当时本机日志已计 158,087,447
#       → 基数 = 1,158,000,000 - 158,087,447 = 999,912,553
#       中间明细因 Kimi 清理本地日志永久丢失,但该总额作为"已知历史"永久保留在下表。
# dsh:2026-11-15 取消校准——本机实测已超过旧账单,改为纯本机实测。
#
# Kimi 历史总账固化记录(勿删):校准后总账 = 基数 + 本机明细,此后只增不减。
KIMI_HISTORY_LOCK = {
    "baseline": 999912553,          # 2026-11-08 校准时的历史总额(日志已丢失部分)
    "calibrated_total": 1158000000, # 用户确认的总账
    "calibrated_at": "2026-11-08",
}
MANUAL_CUM_BASELINE = {"kimi": KIMI_HISTORY_LOCK["baseline"], "dsh": 0}

TOOL_KEYS = ("codex", "workbuddy", "zcode", "kimi", "dsh", "claude", "antigravity")
DISPLAY_KEYS = ("codex", "workbuddy", "antigravity", "kimi", "dsh")   # zcode/claude 不显示
SUM_EXCLUDED = ("claude",)          # 不计入 Σ(claude 本机用量很少,且与 DSH 存在重叠)
SCAN_INTERVAL_MS = 30000         # 自动刷新间隔
QUOTA_INTERVAL_SEC = 60          # 联网查询 Kimi 额度的间隔
ACTIVE_WINDOW_SEC = 180          # 最近 N 秒内有事件则视为“进行中”
MAX_MODEL_ROWS = 6               # 每个工具最多展示的模型行数
def _resolve_state_file(start):
    """状态文件 widget_state.json 定位。

    代码现在放在 token-usage-sync/app/ 里（受版本管理），而 widget_state.json、
    usage_ledger.jsonl、token_detail_export.json 都是**本机状态**，必须留在整包根目录、
    不能进版本库。所以不能再按"脚本同目录"找，要向上找已有的 widget_state.json；
    找不到时退回 TOKEN_PKG 环境变量，最后才用脚本同目录。
    """
    d = start
    for _ in range(5):
        cand = os.path.join(d, "widget_state.json")
        if os.path.isfile(cand):
            return cand
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    pkg = os.environ.get("TOKEN_PKG")
    if pkg:
        return os.path.join(pkg, "widget_state.json")
    return os.path.join(start, "widget_state.json")


STATE_FILE = _resolve_state_file(os.path.dirname(os.path.abspath(__file__)))

# 悬浮窗只扫本机日志，"合并后(A+B)"的数字只能读同步产物 merged_ledger.jsonl。
# 按 mtime 缓存，文件没变就不重复解析。
_MERGED_CACHE = {"mtime": None, "total": 0, "at": ""}


def read_merged_today():
    """返回 (今日合并合计, 同步时间字符串)；读不到返回 (None, "")。"""
    path = os.path.join(os.path.dirname(STATE_FILE), "merged_ledger.jsonl")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None, ""
    if _MERGED_CACHE["mtime"] != mtime:
        today, total = time.strftime("%Y-%m-%d"), 0
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    o = json.loads(line)
                    if o.get("date") == today and o.get("tool") not in SUM_EXCLUDED:
                        total += int(o.get("total") or 0)
        except Exception:
            return None, ""
        _MERGED_CACHE.update({
            "mtime": mtime, "total": total,
            "at": time.strftime("%m-%d %H:%M", time.localtime(mtime)),
        })
    return _MERGED_CACHE["total"], _MERGED_CACHE["at"]

KIMI_LS_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                           "kimi-desktop", "Local Storage", "leveldb")

PALETTE = ["#7aa2f7", "#9ece6a", "#f7768e", "#e0af68", "#bb9af7", "#7dcfff", "#c0caf5"]

BG = "#16161e"
BG_PANEL = "#1b1b26"
FG = "#c0caf5"
FG_DIM = "#565f89"
FG_BRIGHT = "#ffffff"
BORDER = "#2a2a3a"

# node.exe 候选路径:新版 DSH 自带的 runtime node(支持 zstd),找不到再退回 PATH 里的 node
NODE_CANDIDATES = [
    os.environ.get("DSH_NODE"),
    r"E:\DeepseekHarness\resources\runtime\primary-runtime\dependencies\node\bin\node.exe",
]


def _find_node():
    for cand in NODE_CANDIDATES:
        if cand and os.path.isfile(cand):
            return cand
    return shutil.which("node")

# ----------------------------------------------------------------------------
# 小工具函数
# ----------------------------------------------------------------------------


def _strip_zero(s):
    return s.rstrip("0").rstrip(".") if "." in s else s


def fmt_tokens(n):
    """中文习惯的数量显示:亿 / 万 / 原值"""
    n = int(n or 0)
    if n >= 100000000:
        return _strip_zero("%.2f" % (n / 100000000.0)) + "亿"
    if n >= 10000:
        return _strip_zero("%.1f" % (n / 10000.0)) + "万"
    return str(n)


def merged_cumulative():
    """按 Token数据总表.md 的完整口径返回 {tool: 累计}。

    完整累计 = 迁移基线(merge_baseline.json) + retired(codex) + Kimi 锁定基数
               + 两机合并账本(merged_ledger.jsonl，按 日期×工具×模型 取 max)。
    悬浮窗原来的"累计"只统计本机磁盘可见日志，看不到迁移基线和另一台机器的数据，
    因此总量远小于总表。这里统一用总表口径，让悬浮窗显示完整累计。
    读不到账本/基线时返回 None，调用方回退到本机口径。
    """
    root = os.path.dirname(STATE_FILE)
    # 基线文件优先整包根目录；同步没复制过来时退到仓库 MERGED/ 里找
    baseline = None
    for cand in (os.path.join(root, "merge_baseline.json"),
                 os.path.join(root, "token-usage-sync", "MERGED", "merge_baseline.json")):
        try:
            with open(cand, encoding="utf-8") as fh:
                baseline = (json.load(fh) or {}).get("baseline") or {}
            break
        except Exception:
            continue
    if baseline is None:
        return None
    ledger = os.path.join(root, "merged_ledger.jsonl")
    if not os.path.isfile(ledger):
        ledger = os.path.join(root, "usage_ledger.jsonl")
    agg = {}
    try:
        with open(ledger, encoding="utf-8") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                k = (o.get("date"), o.get("tool"), o.get("model") or "unknown")
                v = int(o.get("total", 0) or 0)
                if k not in agg or v > agg[k]:
                    agg[k] = v
    except Exception:
        pass
    local = {t: 0 for t in TOOL_KEYS}
    for (_dt, tool, _m), v in agg.items():
        if tool in local:
            local[tool] += v
    retired_codex = 0
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh) or {}
        for _day, models in ((state.get("retired") or {}).get("codex") or {}).items():
            for _m, cell in models.items():
                retired_codex += int(cell[0])
    except Exception:
        pass
    out = {}
    for t in TOOL_KEYS:
        base = int(baseline.get(t, 0) or 0)
        if t == "codex":
            out[t] = retired_codex + base + local[t]
        elif t == "kimi":
            out[t] = int(MANUAL_CUM_BASELINE.get("kimi", 0)) + base + local[t]
        else:
            out[t] = base + local[t]
    return out


def live_merged_cumulative():
    """实时累计：本机实时账本 + 对方仓库账本，按 rev2 v2 口径当场重算。

    为什么不用 merged_ledger.jsonl
    ------------------------------
    merged_ledger.jsonl 是每晚 23:00 的合并快照，白天冻结：今天新产生的用量
    写在本机 usage_ledger.jsonl（悬浮窗每 30 秒写一次），但要等夜里合并才进
    累计。截图里 Antigravity 今天用了 1305.9 万，累计却一直是 5458.7 万基线，
    就是这个原因。

    本函数每次扫描都重算：
      · 本机账本 = 整包根 usage_ledger.jsonl（实时写入）
      · 对方账本 = 仓库 PC_A/PC_B/usage_ledger.jsonl（对方夜间推送）
      · 合并口径 = 复用 rev2/merge_core.py 的 load_machine + load_policy +
        load_overlap + build_merged，与夜间合并**完全同一份实现**，不复制规则。
      · 基线 + retired(codex) + Kimi 锁定基数仍按 merged_cumulative 的静态部分加。

    任何一步失败都返回 None，调用方回退到 merged_cumulative（夜间快照），
    保证不会因为实时链路故障把累计显示弄成 0。
    """
    root = os.path.dirname(STATE_FILE)
    repo = os.path.join(root, "token-usage-sync")
    rev2 = os.path.join(repo, "rev2")
    try:
        if rev2 not in sys.path:
            sys.path.insert(0, rev2)
        import merge_core as mc

        # 静态部分：基线 / retired / Kimi 锁定基数（与 merged_cumulative 同口径）
        with open(os.path.join(root, "merge_baseline.json"), encoding="utf-8") as fh:
            baseline = (json.load(fh) or {}).get("baseline") or {}
        state = {}
        try:
            with open(STATE_FILE, encoding="utf-8") as fh:
                state = json.load(fh) or {}
        except Exception:
            pass
        retired_codex = 0
        for _day, models in ((state.get("retired") or {}).get("codex") or {}).items():
            for _m, cell in models.items():
                retired_codex += int(cell[0])

        # 角色：本机由 machine.txt 决定，对方就是另一台
        machine = "PC_A"
        mtxt = os.path.join(root, "machine.txt")
        try:
            with open(mtxt, encoding="utf-8") as fh:
                v = fh.read().strip()
            if v in ("PC_A", "PC_B"):
                machine = v
        except Exception:
            pass
        peer = "PC_B" if machine == "PC_A" else "PC_A"

        # 机内取 max（账本里是当日累计快照序列）
        own_path = os.path.join(root, "usage_ledger.jsonl")
        peer_path = os.path.join(repo, peer, "usage_ledger.jsonl")
        own_per = mc.load_machine(own_path)
        peer_per = mc.load_machine(peer_path)

        # 与 build_merged 同一口径；把两份单机表塞进临时结构复用它
        policy = mc.load_policy(repo)
        overlap = mc.load_overlap(repo)
        merged = {}
        split = policy["sum_from"]
        for k in set(own_per) | set(peer_per):
            vals = [v for v in (own_per.get(k), peer_per.get(k)) if v]
            if k[0] >= split:
                cell = [sum(v[i] for v in vals) for i in range(3)]
                ov = ((overlap.get(k[0]) or {}).get(k[1]) or {}).get(k[2])
                if ov and cell[0] > 0:
                    floor = max(v[0] for v in vals)
                    sub = cell[0] - int(ov[0] or 0)
                    if sub < floor:
                        scale = float(floor) / cell[0]
                        cell = [floor, int(cell[1] * scale), int(cell[2] * scale)]
                    else:
                        cell[0] = sub
                        cell[1] = max(0, cell[1] - int(ov[1] or 0))
                        cell[2] = max(0, cell[2] - int(ov[2] or 0))
            else:
                cell = list(max(vals, key=lambda x: x[0]))
            merged[k] = cell

        local = {t: 0 for t in TOOL_KEYS}
        for (_dt, tool, _m), v in merged.items():
            if tool in local:
                local[tool] += v[0]

        out = {}
        for t in TOOL_KEYS:
            base = int(baseline.get(t, 0) or 0)
            if t == "codex":
                out[t] = retired_codex + base + local[t]
            elif t == "kimi":
                out[t] = int(MANUAL_CUM_BASELINE.get("kimi", 0)) + base + local[t]
            else:
                out[t] = base + local[t]
        return out
    except Exception:
        return None


def local_date_from_epoch_sec(sec):
    return datetime.datetime.fromtimestamp(sec).strftime("%Y-%m-%d")


def epoch_from_iso_utc(ts):
    """ISO8601(Z 结尾) -> epoch 秒;失败返回 None"""
    try:
        dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def iter_jsonl_files(dirs):
    out = set()
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for root, _sub, files in os.walk(d):
            for fn in files:
                if fn.endswith(".jsonl"):
                    out.add(os.path.join(root, fn))
    return out


def model_color(idx):
    return PALETTE[idx % len(PALETTE)]


# ----------------------------------------------------------------------------
# Kimi 账号额度(联网,可选):会员月总量(Kimi 聊天 + Code 合计)
# ----------------------------------------------------------------------------


def _fmt_reset(iso):
    """ISO8601 -> 本地 'HH:MM重置' 或 'MM-DD HH:MM重置'"""
    try:
        dt = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        now = datetime.datetime.now(dt.tzinfo)
        if dt.date() == now.date():
            return dt.strftime("%H:%M重置")
        return dt.strftime("%m-%d %H:%M重置")
    except Exception:
        return ""


_KIMI_JWT_CACHE = {"jwt": None, "exp": 0}
KIMI_MEMBERSHIP_URL = ("https://www.kimi.com/apiv2/kimi.gateway.membership.v2."
                       "MembershipService/GetSubscriptionStats")


def _scan_session_jwts():
    """从桌面版 Local Storage 的 leveldb 里枚举未过期的会话 JWT(跳过被占用文件)"""
    import glob
    import base64
    out = []
    now = time.time()
    for p in glob.glob(os.path.join(KIMI_LS_DIR, "*")):
        try:
            blob = open(p, "rb").read()
        except (OSError, PermissionError):
            continue
        for m in re.finditer(rb"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", blob):
            j = m.group(0).decode()
            try:
                payload = json.loads(base64.urlsafe_b64decode(j.split(".")[1] + "=="))
            except Exception:
                continue
            exp = payload.get("exp")
            if isinstance(exp, (int, float)) and exp > now + 30:
                out.append((exp, j))
    out.sort(key=lambda kv: kv[0])                     # 剩余寿命最短优先:会话 token 都是短命的
    return out


def _fetch_membership_stats():
    """会员总用量(Kimi 聊天 + Code 合计,即账号所有人共用那本账)。
    用桌面版会话 JWT 调 GetSubscriptionStats;token 由桌面版自行刷新,这里只挑有效的用。"""
    cands = []
    if _KIMI_JWT_CACHE["jwt"] and _KIMI_JWT_CACHE["exp"] > time.time() + 30:
        cands.append(_KIMI_JWT_CACHE["jwt"])
    else:
        # 只取会话 token(短时效);长时效的是 auth 服务 token,必 401,不浪费请求
        fresh = [(e, j) for e, j in _scan_session_jwts() if e < time.time() + 14400]
        fresh.sort(key=lambda kv: -kv[0])               # 最新签发的优先
        cands = [j for _e, j in fresh[:2]]
    for jwt in cands:
        try:
            req = urllib.request.Request(
                KIMI_MEMBERSHIP_URL, data=b"{}",
                headers={"Authorization": "Bearer " + jwt,
                         "Content-Type": "application/json",
                         "User-Agent": "Mozilla/5.0 kimi-desktop/3.2.23"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and jwt == _KIMI_JWT_CACHE["jwt"]:
                _KIMI_JWT_CACHE["jwt"] = None              # 缓存的 token 失效,下轮重扫
            break                                          # 无论何种失败都停止,防止烧请求触发限流
        except Exception:
            break
        try:
            import base64 as _b64
            _KIMI_JWT_CACHE["jwt"] = jwt
            _KIMI_JWT_CACHE["exp"] = json.loads(
                _b64.urlsafe_b64decode(jwt.split(".")[1] + "==")).get("exp", 0)
        except Exception:
            _KIMI_JWT_CACHE["jwt"] = jwt
            _KIMI_JWT_CACHE["exp"] = time.time() + 300
        bal = data.get("subscriptionBalance") or {}
        try:
            total_pct = float(bal.get("amountUsedRatio") or 0) * 100.0
            code_pct = float(bal.get("kimiCodeUsedRatio") or 0) * 100.0
        except Exception:
            return None
        return {"total_pct": total_pct, "code_pct": code_pct,
                "reset": _fmt_reset(bal.get("expireTime") or "")}
    return None


KIMI_MODELS_CACHE = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                                 "kimi-desktop", "kimi-agent", "kimi-work-models-cache.json")
_KIMI_MODEL_NAMES = {"mtime": -1, "map": {}}


def _kimi_display_name(mid):
    """Kimi 内部模型 ID -> 官方显示名(如 k2d8-preview -> K2.8 Preview),未匹配则原样返回"""
    if not mid:
        return mid
    try:
        mt = os.path.getmtime(KIMI_MODELS_CACHE)
        if mt != _KIMI_MODEL_NAMES["mtime"]:               # 缓存文件更新过才重读
            names = {}
            with open(KIMI_MODELS_CACHE, "r", encoding="utf-8") as fh:
                d = json.load(fh) or {}
            for v in d.values():
                if not isinstance(v, dict):
                    continue
                for m in v.get("models") or []:
                    for k in (m.get("modelId"), m.get("modelAlias")):
                        if k and m.get("displayName"):
                            names[k] = m["displayName"]
            _KIMI_MODEL_NAMES["map"] = names
            _KIMI_MODEL_NAMES["mtime"] = mt
    except Exception:
        pass
    return _KIMI_MODEL_NAMES["map"].get(mid, mid)


def fetch_kimi_quota():
    """会员月总量(Kimi 聊天 + Code 合计,账号所有人共用那本账)"""
    mem = _fetch_membership_stats()
    if mem:
        return {"state": "ok", "membership_total": mem}
    if _scan_session_jwts():
        return {"state": "error", "message": "会员额度暂时不可用"}
    return {"state": "nologin"}


# ----------------------------------------------------------------------------
# 数据扫描(增量解析 JSONL,思路同 tokscale:按文件 offset 增量读取)
# 仅在后台扫描线程中调用,主线程只读取返回的聚合结果。
# ----------------------------------------------------------------------------


class FileState(object):
    def __init__(self):
        self.offset = 0
        self.buf = b""            # 未凑齐一行的残留字节
        self.size = -1
        self.mtime_ns = -1
        self.dates = {}           # {date_iso: {model: [total, input, output]}}
        self.last_ts = None       # 最后一个有效事件的 epoch 秒
        self.last_model = None    # 最后一个事件发生时的模型
        self.rate_limits = None   # (epoch_sec, primary_dict) 仅 codex


class Scanner(object):
    def __init__(self, tool_key):
        self.tool = tool_key
        self.cfg = TOOL_CONFIGS[tool_key]
        self.files = {}           # path -> FileState
        self.retired = {}         # 已消失文件的累计 {date_iso: {model: [t,i,o]}}
        self.retired_names = set()  # 已 retire 的文件 basename:同名文件再出现时跳过(防归档/恢复导致重复计数)
        self.seen_ids = set()     # claude code 消息 id 去重(会话重写会重复计入)
        self._ag_seen = set()     # antigravity step_index 去重(transcript 与 chunks 重复)
        self._dsh_sess_st = FileState()   # DSH 新会话文件的持久累积(防压缩重写导致当日数字缩水)
        self._dsh_sess_seen = set()       # 已计入的 (file, seq),跨扫描去重

    # ---- 逐行解析 ----------------------------------------------------------
    def _acc(self, st, date_iso, model, total, inp, out):
        if date_iso is None or total is None:
            return
        cell = st.dates.setdefault(date_iso, {}).setdefault(model or "unknown", [0, 0, 0])
        cell[0] += int(total)
        cell[1] += int(inp or 0)
        cell[2] += int(out or 0)

    def _parse_codex_line(self, st, obj):
        ptype = obj.get("type")
        payload = obj.get("payload") or {}

        if ptype == "turn_context":                    # 本轮声明的模型
            m = payload.get("model")
            if m:
                st.last_model = m
            return

        info = None
        rate = obj.get("rate_limits")
        if ptype == "token_count":
            info = obj.get("info")
        elif ptype == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")                 # 兼容旧版事件包装
            rate = rate or payload.get("rate_limits")
        if info is None:
            return

        ts = epoch_from_iso_utc(obj.get("timestamp") or "")
        lu = info.get("last_token_usage") or {}
        total = lu.get("total_tokens")
        inp = lu.get("input_tokens")
        out = lu.get("output_tokens")
        if total is None and (inp is not None or out is not None):
            total = (inp or 0) + (out or 0)

        date_iso = local_date_from_epoch_sec(ts) if ts is not None else None
        self._acc(st, date_iso, st.last_model, total, inp, out)

        if ts is not None:
            st.last_ts = max(st.last_ts or 0, ts)
        primary = (rate or {}).get("primary") if isinstance(rate, dict) else None
        if primary and ts is not None:
            st.rate_limits = (ts, primary)

    def _parse_workbuddy_line(self, st, obj):
        if not isinstance(obj, dict):
            return
        # 新版把 model/usage 放在 providerData 下,旧版在顶层,两种都兼容
        pd = obj.get("providerData") or {}
        model = pd.get("model") or obj.get("model")
        if model:
            st.last_model = model
        usage = pd.get("usage") or obj.get("usage")
        if not isinstance(usage, dict):
            return
        inp = usage.get("input_tokens", usage.get("inputTokens"))
        out = usage.get("output_tokens", usage.get("outputTokens"))
        total = usage.get("total_tokens", usage.get("totalTokens"))
        if total is None and (inp is not None or out is not None):
            total = (inp or 0) + (out or 0)

        ts_ms = obj.get("timestamp")
        date_iso = ts = None
        if isinstance(ts_ms, (int, float)):
            ts = ts_ms / 1000.0
            date_iso = local_date_from_epoch_sec(ts)
        self._acc(st, date_iso, model or st.last_model, total, inp, out)
        if ts is not None:
            st.last_ts = max(st.last_ts or 0, ts)

    def _parse_kimi_line(self, st, obj):
        if not isinstance(obj, dict):
            return
        if obj.get("type") == "usage.record":
            # Kimi Code:{"model":"kimi-code/k3-256k","usage":{"inputOther","output","inputCacheRead","inputCacheCreation"},"time"}
            usage = obj.get("usage") or {}
            inp = ((usage.get("inputOther") or 0) + (usage.get("inputCacheRead") or 0)
                   + (usage.get("inputCacheCreation") or 0))
            out = usage.get("output") or 0
            model = obj.get("model") or st.last_model or "unknown"
            if model.startswith("kimi-code/"):
                model = model[len("kimi-code/"):]
            self._kimi_acc(st, model, inp, out, obj.get("time"))
            return
        # OpenClaw 风格:assistant 消息内嵌 usage(totalTokens) + modelId
        usage = obj.get("usage")
        if not isinstance(usage, dict) and isinstance(obj.get("message"), dict):
            usage = obj["message"].get("usage")
        if not isinstance(usage, dict):
            return
        if "totalTokens" not in usage and ("input" not in usage or "output" not in usage):
            return
        inp = usage.get("input") or 0
        out = usage.get("output") or 0
        total = usage.get("totalTokens")
        if total is None:
            total = inp + out
        model = obj.get("modelId") or (obj.get("message") or {}).get("modelId") or st.last_model or "unknown"
        self._kimi_acc(st, model, inp, out, obj.get("timestamp"))

    def _kimi_acc(self, st, model, inp, out, ts_ms):
        st.last_model = model
        ts = None
        if isinstance(ts_ms, (int, float)):
            ts = ts_ms / 1000.0
            if ts > (st.last_ts or 0):
                st.last_ts = ts
        self._acc(st, local_date_from_epoch_sec(ts) if ts else None,
                  model, (inp or 0) + (out or 0), inp, out)

    # ---- 增量读取 ----------------------------------------------------------
    CHUNK = 4 * 1024 * 1024        # 分块流式读取,避免大文件(数百 MB)撑爆内存

    def _read_incremental(self, path, st):
        fstat = os.stat(path)
        st._path_key = path                              # 用于 antigravity 去重 key
        if st.size >= 0 and fstat.st_size < st.offset:      # 被截断/重写 -> 全量重解析
            st.offset = 0
            st.buf = b""
            st.dates = {}
            st.last_ts = None
            st.last_model = None
            st.rate_limits = None
        if st.offset == fstat.st_size and st.mtime_ns == fstat.st_mtime_ns:
            return                                          # 无新内容

        parse = {"codex": self._parse_codex_line,
                 "workbuddy": self._parse_workbuddy_line,
                 "kimi": self._parse_kimi_line,
                 "antigravity": self._parse_antigravity_line,
                 "claude": self._parse_claude_line,
                 "dsh": self._parse_claude_line}[self.tool]
        with open(path, "rb") as f:
            f.seek(st.offset)
            while True:
                chunk = f.read(self.CHUNK)
                if not chunk:
                    break
                st.offset += len(chunk)
                if st.buf:
                    chunk = st.buf + chunk
                st.buf = b""
                lines = chunk.split(b"\n")
                if chunk.endswith(b"\n"):
                    lines.pop()                             # 末尾的空串
                else:
                    st.buf = lines.pop()                    # 末行不完整,留待下次
                for raw in lines:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    try:
                        parse(st, obj)
                    except Exception:
                        continue
        st.mtime_ns = fstat.st_mtime_ns

    def scan(self):
        db = self.cfg.get("sqlite_db")
        if db:
            if self.cfg.get("sqlite_kind") == "dsh":
                self._scan_dsh(db)                         # 旧快照:历史累计
                self._scan_dsh_sessions()                  # 新会话文件:快照截止日之后的增量
            else:
                self._scan_sqlite(db)
                return self.aggregate()                    # zcode:仅 sqlite
        paths = iter_jsonl_files(self.cfg["dirs"])
        if self.tool == "antigravity":
            # transcript.jsonl 与 chunks/ 下的分片内容重复,只保留主 transcript_full.jsonl
            paths = {p for p in paths if os.path.basename(p) == "transcript_full.jsonl"
                     and "\\chunks\\" not in p}
        if paths:
            for gone in [p for p in self.files if p not in paths]:   # 文件消失 -> 累计并入 retired
                if gone.startswith("__"):                  # 合成的非文件状态(如桌面版日志采样)不参与 retire,否则每轮重复累加
                    continue
                self.retire(gone)
            for path in paths:
                # antigravity 所有会话文件同名(transcript_full.jsonl),不能用 basename 去重
                if self.tool != "antigravity" and os.path.basename(path) in self.retired_names:
                    continue                               # 已 retire 的同名文件恢复出现,数据已在 retired 里,跳过防重复
                st = self.files.setdefault(path, FileState())
                try:
                    self._read_incremental(path, st)
                except (OSError, PermissionError):
                    continue                               # 文件被占用,下次再试
        if self.cfg.get("kimi_desktop_logs"):              # 桌面版日志采样(并入 Kimi)
            self._scan_kimi_desktop(self.cfg["kimi_desktop_logs"])
        return self.aggregate()

    def _parse_antigravity_line(self, st, obj):
        """Antigravity 会话:MODEL 类型行含 model/input_tokens/cache_read_tokens/output_tokens。
        transcript.jsonl 与 chunks/transcript/00000000.jsonl 内容重复,按 step_index 去重。"""
        if not isinstance(obj, dict):
            return
        if obj.get("source") != "MODEL":
            return
        inp = obj.get("input_tokens") or 0
        cr = obj.get("cache_read_tokens") or 0
        out = obj.get("output_tokens") or 0
        total = inp + cr + out
        if total <= 0:
            return
        model = obj.get("model") or "unknown"
        model = re.sub(r"-(low|medium|high|xhigh|max|minimal)$", "", model)   # 去掉思考强度后缀
        step = obj.get("step_index")
        # 去重:同一 step_index 只计一次(避免 transcript 与 chunks 重复)
        key = (st._path_key if hasattr(st, '_path_key') else id(st), step)
        if not hasattr(self, '_ag_seen'):
            self._ag_seen = set()
        if key in self._ag_seen:
            return
        self._ag_seen.add(key)
        ts = epoch_from_iso_utc(obj.get("created_at") or "")
        date_iso = local_date_from_epoch_sec(ts) if ts is not None else None
        self._acc(st, date_iso, model, total, inp + cr, out)
        if ts is not None:
            st.last_ts = max(st.last_ts or 0, ts)
        if model:
            st.last_model = model

    def _parse_claude_line(self, st, obj):
        """Claude Code 会话:assistant 行内嵌 message.usage(input/output/cache 分列)。
        会话恢复会整文件重写,必须按 message.id 去重。"""
        if not isinstance(obj, dict) or obj.get("type") != "assistant":
            return
        msg = obj.get("message") or {}
        u = msg.get("usage") or {}
        inp = u.get("input_tokens") or 0
        out = u.get("output_tokens") or 0
        cr = u.get("cache_read_input_tokens") or 0
        cw = u.get("cache_creation_input_tokens") or 0
        total = inp + out + cr + cw
        if total <= 0:
            return
        mid = msg.get("id")
        if mid:
            if mid in self.seen_ids:
                return
            self.seen_ids.add(mid)
        model = msg.get("model") or "unknown"
        if model == "<synthetic>":
            return
        ts = epoch_from_iso_utc(obj.get("timestamp") or "")
        date_iso = local_date_from_epoch_sec(ts) if ts is not None else None
        self._acc(st, date_iso, model, total, inp + cr + cw, out)
        if ts is not None:
            st.last_ts = max(st.last_ts or 0, ts)
        if model:
            st.last_model = model

    def _scan_kimi_desktop(self, logs):
        """Kimi 桌面版:解析主进程日志的 kimi_work_segment_complete 遥测(采样)。
        日志会滚动轮转,因此每次全量重读,避免跨文件重复计数。"""
        dec = json.JSONDecoder()
        st = FileState()
        st.size = st.mtime_ns = 0
        for path in logs:
            if not os.path.isfile(path):
                continue
            try:
                fh = open(path, encoding="utf-8", errors="replace")
            except OSError:
                continue
            with fh:
                for line in fh:
                    i = line.find("kimi_work_segment_complete: {")
                    if i < 0:
                        continue
                    m = re.match(r"\[(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}(?:\.\d+)?)\]", line)
                    if not m:
                        continue
                    try:
                        obj, _ = dec.raw_decode(line[line.index("{", i):])
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    inp = obj.get("input_tokens") or 0
                    out = obj.get("output_tokens") or 0
                    ch = obj.get("cache_hit") or 0
                    cc = obj.get("cache_creation") or 0
                    total = obj.get("total_tokens")
                    if total is None:
                        total = inp + out + ch + cc
                    model = obj.get("model_name") or "unknown"
                    date_iso = m.group(1)
                    self._acc(st, date_iso, model, total, inp + ch + cc, out)
                    try:
                        ts = datetime.datetime.strptime(
                            m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S.%f").timestamp()
                    except ValueError:
                        try:
                            ts = datetime.datetime.strptime(
                                m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S").timestamp()
                        except ValueError:
                            ts = None
                    if ts and ts > (st.last_ts or 0):
                        st.last_ts = ts
                        st.last_model = model
        self.files["__kimi_desktop__"] = st

    def _scan_dsh(self, db):
        """DeepSeek Harness:取最新一份按天聚合快照(182 天窗口),构造合成 FileState"""
        import sqlite3
        if not os.path.isfile(db):
            return
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
            row = con.execute("SELECT payload FROM stats ORDER BY savedAt DESC LIMIT 1").fetchone()
            con.close()
        except Exception:
            return                                         # 库被锁/损坏 -> 沿用上次结果
        if not row or not row[0]:
            return
        try:
            d = json.loads(row[0])
        except Exception:
            return
        st = FileState()
        st.size = st.mtime_ns = 0
        for day in d.get("days") or []:
            # 注意:该面板按 UTC 日期聚合,今日边界与本地日期有 ±8 小时误差
            date_iso = day.get("date")
            if not date_iso:
                continue
            for m, mu in (day.get("models") or {}).items():
                self._acc(st, date_iso, m, mu.get("total") or 0, mu.get("input") or 0, mu.get("output") or 0)
        to = (d.get("coverage") or {}).get("to")
        if isinstance(to, (int, float)):
            st.last_ts = to / 1000.0                       # 最后一次被统计的用量事件时间
        self.files["__dsh_snapshot__"] = st                # 合成状态用 __ 前缀,避免被 retire 每轮重复累加

    def _scan_dsh_sessions(self):
        """新版 DSH:解析 ~/.dsh/sessions/**/session.v4.jsonl.zstd 中 assistant/message 的用量。
        文件是多帧 zstd(每帧一行 JSON),由 node 助手 dsh_sessions.js 解压提取;
        旧快照 sqlite 只覆盖到 2026-10-29,这里按天补快照之后的增量,避免重复计数。"""
        root = self.cfg.get("sessions_dir")
        script = self.cfg.get("sessions_json")
        node = self.cfg.get("node_bin") or _find_node()
        if not (root and os.path.isdir(root) and script and os.path.isfile(script) and node):
            return
        try:
            # pythonw 无控制台,直接 spawn node 会每轮弹出黑窗;CREATE_NO_WINDOW 隐藏之
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            proc = subprocess.run([node, script, root], capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=120, creationflags=flags)
        except Exception:
            return
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return
        try:
            files = json.loads(proc.stdout)
        except Exception:
            return
        cutoff = self._dsh_snapshot_cutoff()
        st = self._dsh_sess_st                    # 持久状态:增量累积,压缩重写也不丢已计数部分
        st.size = st.mtime_ns = 0
        count = 0
        for f in files:
            fpath = f.get("file")
            if not fpath:
                continue
            for ev in f.get("events") or []:
                t_ms = ev.get("t")
                if not isinstance(t_ms, (int, float)):
                    continue
                key = (fpath, ev.get("seq"))
                if key in self._dsh_sess_seen:
                    continue
                self._dsh_sess_seen.add(key)
                ts = t_ms / 1000.0
                date_iso = local_date_from_epoch_sec(ts)
                if cutoff and date_iso <= cutoff:
                    continue
                inp = (ev.get("in") or 0) + (ev.get("cr") or 0)
                out = ev.get("out") or 0
                model = ev.get("model") or "unknown"
                self._acc(st, date_iso, model, inp + out, inp, out)
                count += 1
                if st.last_ts is None or ts > st.last_ts:
                    st.last_ts = ts
                    st.last_model = model
        if count:
            self.files["__dsh_sessions__"] = st

    def _dsh_snapshot_cutoff(self):
        """旧快照 sqlite 的 days 最大日期(避免新会话文件与旧快照重复计数);无快照返回 None。"""
        db = self.cfg.get("sqlite_db")
        if not db or not os.path.isfile(db):
            return None
        try:
            import sqlite3
            con = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
            row = con.execute("SELECT payload FROM stats ORDER BY savedAt DESC LIMIT 1").fetchone()
            con.close()
            if not row or not row[0]:
                return None
            days = (json.loads(row[0]).get("days") or [])
            dates = [d.get("date") for d in days if d.get("date")]
            return max(dates) if dates else None
        except Exception:
            return None

    def _scan_sqlite(self, db):
        """ZCode:每次全量读取 model_usage 表(行数小,毫秒级),构造合成 FileState"""
        import sqlite3
        if not os.path.isfile(db):
            return
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
            rows = con.execute(
                "SELECT model_id, completed_at, input_tokens, output_tokens, "
                "computed_total_tokens FROM model_usage WHERE completed_at IS NOT NULL"
            ).fetchall()
            con.close()
        except Exception:
            return                                         # 库被锁/损坏 -> 沿用上次结果
        st = FileState()
        st.size = st.mtime_ns = 0                          # 标记为非文件状态
        for model_id, completed_at, inp, out, total in rows:
            ts = completed_at / 1000.0
            self._acc(st, local_date_from_epoch_sec(ts), model_id or "unknown", total, inp, out)
            if ts > (st.last_ts or 0):
                st.last_ts = ts
                st.last_model = model_id or "unknown"
        self.files[db] = st                                # 覆盖旧的合成状态

    def retire(self, path):
        st = self.files.pop(path, None)
        if not st:
            return
        # antigravity 所有会话文件同名,记录 basename 会导致全部跳过,故不记录
        if self.tool != "antigravity":
            self.retired_names.add(os.path.basename(path))
        for date_iso, models in st.dates.items():
            bucket = self.retired.setdefault(date_iso, {})
            for m, cell in models.items():
                dst = bucket.setdefault(m, [0, 0, 0])
                for i in range(3):
                    dst[i] += cell[i]

    def aggregate(self):
        today = time.strftime("%Y-%m-%d")
        today_models, all_models = {}, {}
        last_ts, last_model, rate = None, None, None

        def merge(models_by_date, today_only=False):
            for date_iso, models in models_by_date.items():
                if today_only and date_iso != today:
                    continue
                dst_map = today_models if today_only else all_models
                for m, cell in models.items():
                    dst = dst_map.setdefault(m, [0, 0, 0])
                    for i in range(3):
                        dst[i] += cell[i]

        for st in list(self.files.values()):
            if st.last_ts and (last_ts is None or st.last_ts > last_ts):
                last_ts, last_model = st.last_ts, st.last_model
            if st.rate_limits and (rate is None or st.rate_limits[0] >= rate[0]):
                rate = st.rate_limits
            merge(st.dates)
            merge(st.dates, today_only=True)
        merge(self.retired)
        merge(self.retired, today_only=True)

        return {
            "today_by_model": today_models,
            "all_by_model": all_models,
            "cum_baseline": MANUAL_CUM_BASELINE.get(self.tool, 0),
            "last_ts": last_ts,
            "last_model": last_model,
            "rate_limits": rate,
        }


class Monitor(object):
    """后台扫描器:请求-应答式,结果放入 latest,UI 轮询取走"""

    def __init__(self):
        self.scanners = {k: Scanner(k) for k in TOOL_CONFIGS}
        self.lock = threading.Lock()
        self.busy = False
        self.latest = None
        self._quota = None
        self._quota_ts = 0.0
        self._quota_next_ok = 0.0                          # 失败后的冷却期(限流保护)

    def kick(self):
        """触发一次后台扫描(已在跑则跳过)"""
        with self.lock:
            if self.busy:
                return False
            self.busy = True
        threading.Thread(target=self._run, daemon=True).start()
        return True

    def _run(self):
        try:
            result = {k: sc.scan() for k, sc in self.scanners.items()}
            now = time.time()
            if now - self._quota_ts >= QUOTA_INTERVAL_SEC and now >= self._quota_next_ok:
                self._quota_ts = now
                self._quota = fetch_kimi_quota()       # 后台线程里联网,不卡 UI
                if self._quota.get("state") != "ok":
                    self._quota_next_ok = now + 180        # 失败后冷却 3 分钟
            if self._quota is not None:
                result["_kimi_quota"] = self._quota
            # 完整累计（迁移基线 + 两机合并账本）。与 _kimi_quota 一样以下划线开头，
            # 渲染/终端输出用它替换原来的"仅本机日志"累计口径。
            # 实时累计优先：本机账本 + 对方账本当场按 v2 合并，今天的用量立刻进累计；
            # 0 点合并后两机账本更新，下一次扫描（30 秒）自动跟上新累计，无需重启。
            # 夜间快照 merged_cumulative 作为兜底，且逐项取 max 防止实时链路短暂
            # 读不到对方账本时把累计显示成更小的值。
            full = live_merged_cumulative()
            snap_cum = merged_cumulative()
            if full is not None and snap_cum is not None:
                for _t in full:
                    full[_t] = max(full[_t], snap_cum.get(_t, 0))
            elif full is None:
                full = snap_cum
            if full is not None:
                result["_cum"] = full
            self.latest = result
        finally:
            self.busy = False

    def take(self):
        with self.lock:
            if self.latest is None or self.busy:
                return None
            r = self.latest
            self.latest = None
            return r


# ----------------------------------------------------------------------------
# 悬浮窗 UI
# ----------------------------------------------------------------------------


def build_widget(monitor):
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)      # 高分屏清晰
    except Exception:
        pass

    root = tk.Tk()
    root.title("Token Monitor")
    root.configure(bg=BG)
    root.overrideredirect(True)                             # 无边框悬浮
    root.attributes("-topmost", True)

    f_title = tkfont.Font(family="Microsoft YaHei UI", size=10, weight="bold")
    f_ui = tkfont.Font(family="Microsoft YaHei UI", size=9)
    f_small = tkfont.Font(family="Microsoft YaHei UI", size=8)
    f_num = tkfont.Font(family="Consolas", size=9)

    ui = {"expanded": True, "topmost": True, "moved": False, "dx": 0, "dy": 0}

    # ---- 位置/模式持久化 ----------------------------------------------------
    def load_state():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            ui["expanded"] = d.get("expanded", True)
            ui["topmost"] = d.get("topmost", True)
            ui["x"] = d.get("x")
            ui["y"] = d.get("y")
        except Exception:
            ui["expanded"], ui["topmost"], ui["x"], ui["y"] = True, True, None, None

    def save_state():
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as fh:
                json.dump({
                    "expanded": ui["expanded"],
                    "topmost": ui["topmost"],
                    "x": root.winfo_x(),
                    "y": root.winfo_y(),
                }, fh)
        except Exception:
            pass

    load_state()

    # ---- retired 持久化:文件被工具删除后累计不缩水 ----
    def load_retired():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                full = json.load(fh)
        except Exception:
            return
        d = full.get("retired") or {}
        for tool, r in d.items():
            if tool == "dsh":
                continue               # 2026-11-08 前的 dsh retired 已被 retire bug 污染,不加载
            sc = monitor.scanners.get(tool)
            if sc is not None and isinstance(r, dict):
                sc.retired = r
        # 恢复已 retire 的文件名集合(防同名文件恢复后重复计数)
        for tool, names in (full.get("retired_names") or {}).items():
            sc = monitor.scanners.get(tool)
            if sc is not None and isinstance(names, list):
                sc.retired_names = set(names)

    _last_save = [0.0]

    def save_daily_ledger(monitor_obj):
        """每日增量账本:按【日期 × 工具 × 模型】记录当日用量,即使原日志被删除也能追溯。"""
        try:
            path = os.path.join(os.path.dirname(STATE_FILE), "usage_ledger.jsonl")
            today = time.strftime("%Y-%m-%d")
            # 读已有账本:今天各 (工具, 模型) 的最大值
            last = {}
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            o = json.loads(line)
                        except Exception:
                            continue
                        if o.get("date") == today:
                            k = (o.get("tool"), o.get("model"))
                            last[k] = max(last.get(k, 0), o.get("total", 0) or 0)
            lines = []
            for tool, sc in monitor_obj.scanners.items():
                try:
                    agg = sc.aggregate()
                except Exception:
                    continue
                tm = agg.get("today_by_model") or {}
                for model, cell in tm.items():
                    cur = cell[0]
                    prev = last.get((tool, model), 0)
                    if cur > prev:                   # 该模型今日用量有增长才写
                        lines.append(json.dumps({
                            "date": today, "tool": tool, "model": model,
                            "total": cur, "input": cell[1], "output": cell[2],
                            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        }, ensure_ascii=False))
            if lines:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
                rebuild_detail_tables(path)
        except Exception:
            pass

    def rebuild_detail_tables(ledger_path):
        """由 usage_ledger.jsonl 重建人类可读明细(Markdown + CSV)。
        历史部分来自 token_detail_export.json(已固化的旧数据),当日部分来自账本。"""
        try:
            # 1) 读历史固化数据
            detail = {}
            exp = os.path.join(os.path.dirname(STATE_FILE), "token_detail_export.json")
            if os.path.isfile(exp):
                d = json.load(open(exp, encoding="utf-8"))
                for tool, t in (d.get("tools") or {}).items():
                    for dt, models in (t.get("daily") or {}).items():
                        for m, cell in models.items():
                            detail[(dt, tool, m)] = list(cell)
            # 2) 用账本覆盖/补充(账本里是最新的当日值)
            ledger = {}
            if os.path.isfile(ledger_path):
                with open(ledger_path, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            o = json.loads(line)
                        except Exception:
                            continue
                        k = (o.get("date"), o.get("tool"), o.get("model"))
                        v = [o.get("total", 0), o.get("input", 0), o.get("output", 0)]
                        old = ledger.get(k)
                        if old is None or v[0] > old[0]:
                            ledger[k] = v
            # 账本数据优先(它是当日真实扫描值)
            detail.update(ledger)

            labels = {"codex": "Codex", "workbuddy": "WorkBuddy", "kimi": "Kimi",
                      "antigravity": "Antigravity", "dsh": "DeepSeek Harness",
                      "zcode": "ZCode", "claude": "Claude"}
            order = ["codex", "workbuddy", "kimi", "antigravity", "dsh", "zcode", "claude"]

            md = ["# Token 逐日逐模型明细\n",
                  "> 自动维护:悬浮窗运行时每 2 分钟增量更新 \n",
                  "> 数值为「处理总量(输入含缓存 + 输出)」,单位 tokens\n"]
            csv_rows = []
            for tool in order:
                days = {}
                for (dt, tl, m), cell in detail.items():
                    if tl != tool:
                        continue
                    days.setdefault(dt, {})[m] = cell
                if not days:
                    continue
                md.append("## %s\n" % labels.get(tool, tool))
                # 有校准基数的工具,显式列出「已丢失历史」
                if tool == "kimi":
                    lock = KIMI_HISTORY_LOCK
                    md.append("> **历史锁定行**:2026-11-08 校准的 %s tokens"
                              "(中间明细因本地日志被清理永久丢失,但总额永久计入)\n"
                              % format(lock["baseline"], ","))
                    md.append("| 日期 | 模型 | 总量 | 输入 | 输出 |")
                    md.append("| --- | --- | ---: | ---: | ---: |")
                    md.append("| *历史(已丢失明细)* | *locked* | **%s** | - | - |"
                              % format(lock["baseline"], ","))
                    md.append("")
                    csv_rows.append(["history", labels.get(tool, tool), "locked_baseline",
                                     lock["baseline"], 0, 0])
                    md.append("| 日期 | 模型 | 总量 | 输入 | 输出 |")
                md.append("| --- | --- | ---: | ---: | ---: |")
                tot = 0
                for dt in sorted(days):
                    models = days[dt]
                    dsum = sum(c[0] for c in models.values())
                    tot += dsum
                    mlist = sorted(models.items(), key=lambda kv: -kv[1][0])
                    for i, (m, cell) in enumerate(mlist):
                        md.append("| %s | %s | %s | %s | %s |" % (
                            dt if i == 0 else "", m, format(cell[0], ","),
                            format(cell[1], ","), format(cell[2], ",")))
                        csv_rows.append([dt, labels.get(tool, tool), m, cell[0], cell[1], cell[2]])
                    if len(mlist) > 1:
                        md.append("| %s | *小计* | **%s** | | |" % (dt, format(dsum, ",")))
                tool_base = MANUAL_CUM_BASELINE.get(tool, 0) or 0
                if tool_base:
                    md.append("| **合计(明细)** | | **%s** | | |" % format(tot, ","))
                    md.append("| **+ 历史锁定** | | **%s** | | |" % format(tool_base, ","))
                    md.append("| **= 总账** | | **%s** | | |\n" % format(tot + tool_base, ","))
                else:
                    md.append("| **合计** | | **%s** | | |\n" % format(tot, ","))

            base = os.path.dirname(STATE_FILE)
            with open(os.path.join(base, "Token明细_按天按模型.md"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(md))
            import csv as _csv
            with open(os.path.join(base, "token_detail.csv"), "w", encoding="utf-8-sig", newline="") as fh:
                w = _csv.writer(fh)
                w.writerow(["日期", "工具", "模型", "总量", "输入", "输出"])
                w.writerows(sorted(csv_rows, key=lambda r: (r[0], r[1], -r[3])))
        except Exception:
            pass

    def save_retired():
        try:
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
            except Exception:
                d = {}
            d["retired"] = {k: sc.retired for k, sc in monitor.scanners.items()
                            if sc.retired}
            d["retired_names"] = {k: sorted(sc.retired_names) for k, sc in monitor.scanners.items()
                                  if sc.retired_names}
            with open(STATE_FILE, "w", encoding="utf-8") as fh:
                json.dump(d, fh)
            save_daily_ledger(monitor)
            _last_save[0] = time.time()
        except Exception:
            pass

    load_retired()

    # ---- 窗口尺寸自适应(保持位置,并钳制在屏幕内) -------------------------
    def autosize():
        root.update_idletasks()
        root.geometry("%dx%d+%d+%d" % (
            max(root.winfo_reqwidth(), 200), root.winfo_reqheight(),
            root.winfo_x(), root.winfo_y()))
        # 高分屏下窗口实际渲染尺寸可能大于 tk 逻辑尺寸,映射后按实际位置钳回屏幕
        root.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        x, y = root.winfo_rootx(), root.winfo_rooty()
        w, h = root.winfo_width(), root.winfo_height()
        nx, ny = x, y
        if x + w > sw - 4:
            nx = max(4, sw - w - 4)
        if y + h > sh - 4:
            ny = max(4, sh - h - 4)
        if nx != x or ny != y:
            root.geometry("+%d+%d" % (nx, ny))

    # ---- 布局骨架 ----------------------------------------------------------
    header = tk.Frame(root, bg=BG_PANEL)
    header.pack(fill="x")

    def start_move(e):
        ui["dx"], ui["dy"], ui["moved"] = e.x, e.y, False

    def do_move(e):
        ui["moved"] = True
        root.geometry("+%d+%d" % (e.x_root - ui["dx"], e.y_root - ui["dy"]))

    title_l = tk.Label(header, text="⚡ Token Monitor", bg=BG_PANEL, fg=FG_BRIGHT,
                       font=f_title, padx=10)
    title_l.pack(side="left", pady=3)
    btn_close = tk.Label(header, text="✕", bg=BG_PANEL, fg=FG_DIM, font=f_ui, padx=10)
    btn_close.pack(side="right")
    btn_fold = tk.Label(header, text="—", bg=BG_PANEL, fg=FG_DIM, font=f_ui, padx=8)
    btn_fold.pack(side="right")

    body = tk.Frame(root, bg=BG)
    body.pack(fill="both", expand=True)
    footer = tk.Label(root, bg=BG, fg=FG_DIM, font=f_small, anchor="w")

    # ---- 右键菜单 ----------------------------------------------------------
    menu = tk.Menu(root, tearoff=0, bg=BG_PANEL, fg=FG)

    def toggle_topmost():
        ui["topmost"] = not ui["topmost"]
        root.attributes("-topmost", ui["topmost"])

    def toggle_expand():
        ui["expanded"] = not ui["expanded"]
        if ui.get("last_snap") is not None:
            render(ui["last_snap"])            # 立即用最近一次数据重绘,不等下一轮扫描
        else:
            render_placeholder()
        monitor.kick()

    def do_close():
        save_state()
        save_retired()
        root.destroy()

    menu.add_command(label="折叠 / 展开", command=toggle_expand)
    menu.add_command(label="置顶开关", command=toggle_topmost)
    menu.add_command(label="立即刷新", command=monitor.kick)
    menu.add_separator()
    menu.add_command(label="退出", command=do_close)

    def popup_menu(e):
        try:
            menu.tk_popup(e.x_root, e.y_root)
        finally:
            menu.grab_release()

    for w in (root, header, title_l):
        w.bind("<Button-3>", popup_menu)
    header.bind("<Button-1>", start_move)
    header.bind("<B1-Motion>", do_move)
    title_l.bind("<Button-1>", start_move)
    title_l.bind("<B1-Motion>", do_move)
    btn_fold.bind("<Button-1>", lambda e: toggle_expand())
    btn_close.bind("<Button-1>", lambda e: do_close())

    # ---- 渲染 --------------------------------------------------------------
    def clear(widget):
        for c in widget.winfo_children():
            c.destroy()

    def token_row(parent, name, total, share, color):
        row = tk.Frame(parent, bg=BG_PANEL)
        row.pack(fill="x", padx=(20, 12), pady=1)
        tk.Label(row, text=name, bg=BG_PANEL, fg=FG, font=f_num,
                 anchor="w", width=26).pack(side="left")
        tk.Label(row, text=fmt_tokens(total), bg=BG_PANEL, fg=FG_DIM, font=f_num,
                 width=8, anchor="e").pack(side="left", padx=(4, 6))
        bar_w = 84
        cv = tk.Canvas(row, width=bar_w, height=7, bg=BG_PANEL, highlightthickness=0)
        cv.pack(side="left")
        cv.create_rectangle(0, 0, bar_w, 7, fill=BORDER, width=0)
        if share > 0:
            cv.create_rectangle(0, 0, max(2, int(bar_w * share)), 7, fill=color, width=0)

    def tool_section(parent, key, data, quota=None, full_cum=None):
        panel = tk.Frame(parent, bg=BG_PANEL,
                         highlightbackground=BORDER, highlightthickness=1)
        panel.pack(fill="x", padx=8, pady=4)

        label = TOOL_CONFIGS[key]["label"]
        tm, am = data["today_by_model"], data["all_by_model"]
        today_total = sum(c[0] for c in tm.values())
        all_total = (full_cum.get(key) if full_cum and key in full_cum
                     else sum(c[0] for c in am.values()) + data.get("cum_baseline", 0))
        today_in = sum(c[1] for c in tm.values())
        today_out = sum(c[2] for c in tm.values())

        now = time.time()
        active = data["last_ts"] is not None and (now - data["last_ts"]) < ACTIVE_WINDOW_SEC
        cur = data.get("last_model") if active else None
        if cur and key == "kimi":
            cur = _kimi_display_name(cur)
        head = tk.Frame(panel, bg=BG_PANEL)
        head.pack(fill="x", padx=10, pady=(6, 1))
        tk.Label(head, text="●", bg=BG_PANEL,
                 fg="#9ece6a" if active else "#3b4261", font=f_small).pack(side="left")
        tk.Label(head, text=" %s%s" % (label, ("  ·  当前 " + cur) if cur else ""),
                 bg=BG_PANEL, fg=FG_BRIGHT, font=f_ui).pack(side="left")
        tk.Label(head, text="今日 %s · 累计 %s" % (fmt_tokens(today_total), fmt_tokens(all_total)),
                 bg=BG_PANEL, fg=FG_DIM, font=f_num).pack(side="right")
        tk.Label(panel, text="输入 %s · 输出 %s" % (fmt_tokens(today_in), fmt_tokens(today_out)),
                 bg=BG_PANEL, fg=FG_DIM, font=f_small).pack(anchor="w", padx=24, pady=(0, 2))

        note = TOOL_CONFIGS[key].get("note")
        if note:
            tk.Label(panel, text=note, bg=BG_PANEL, fg=FG_DIM,
                     font=f_small, wraplength=330, justify="left").pack(anchor="w", padx=24, pady=(0, 2))

        # Kimi 账号额度(联网查询结果)
        if key == "kimi" and quota is not None:
            state = quota.get("state")
            if state == "ok":
                mem = quota.get("membership_total")
                if mem:
                    mpct = mem["total_pct"]
                    remain_pct = max(0.0, 100.0 - mpct)
                    mrow = tk.Frame(panel, bg=BG_PANEL)
                    mrow.pack(fill="x", padx=24, pady=(0, 1))
                    tk.Label(mrow,
                             text="月总量剩余 %.1f%%(已用 %.1f%%)" % (remain_pct, mpct),
                             bg=BG_PANEL, fg="#f7768e" if mpct >= 90 else ("#e0af68" if mpct >= 70 else FG),
                             font=f_small).pack(side="left")
                    if mem.get("reset"):
                        tk.Label(mrow, text=" · " + mem["reset"], bg=BG_PANEL, fg=FG_DIM,
                                 font=f_small).pack(side="left")
                else:
                    tk.Label(panel, text="月总量剩余:暂未获取到",
                             bg=BG_PANEL, fg=FG_DIM, font=f_small).pack(anchor="w", padx=24, pady=(0, 1))
            elif state == "nologin":
                tk.Label(panel, text="月总量剩余:打开一次 Kimi 桌面版即可获取",
                         bg=BG_PANEL, fg=FG_DIM, font=f_small).pack(anchor="w", padx=24, pady=(0, 2))
            elif state == "expired":
                tk.Label(panel, text="月总量剩余:登录已过期,重开 Kimi 桌面版即可",
                         bg=BG_PANEL, fg="#f7768e", font=f_small).pack(anchor="w", padx=24, pady=(0, 2))
            else:
                tk.Label(panel, text="月总量剩余:暂不可用",
                         bg=BG_PANEL, fg=FG_DIM, font=f_small).pack(anchor="w", padx=24, pady=(0, 2))

        if key == "codex" and data.get("rate_limits"):
            rate_ts, p = data["rate_limits"]
            used, win, resets_at = p.get("used_percent"), p.get("window_minutes") or 300, p.get("resets_at")
            stale = rate_ts is None or (now - rate_ts) > win * 60   # 快照已过期则不显示
            if used is not None and not stale:
                extra = ""
                if resets_at:
                    remain = int(resets_at - now)
                    if remain > 0:
                        extra = "%dh%02d分后重置" % (remain // 3600, (remain % 3600) // 60)
                    else:
                        extra = "已可重置"
                rrow = tk.Frame(panel, bg=BG_PANEL)
                rrow.pack(fill="x", padx=24, pady=(0, 2))
                tk.Label(rrow, text="%dh配额 %d%%" % (win // 60, int(used)),
                         bg=BG_PANEL, fg="#f7768e" if used >= 80 else "#e0af68",
                         font=f_small).pack(side="left")
                cv = tk.Canvas(rrow, width=110, height=6, bg=BG_PANEL, highlightthickness=0)
                cv.pack(side="left", padx=6)
                cv.create_rectangle(0, 0, 110, 6, fill=BORDER, width=0)
                cv.create_rectangle(0, 0, max(2, int(110 * min(used, 100) / 100.0)), 6,
                                    fill="#f7768e" if used >= 80 else "#e0af68", width=0)
                tk.Label(rrow, text=extra, bg=BG_PANEL, fg=FG_DIM, font=f_small).pack(side="left")

        if tm:
            rows = sorted(tm.items(), key=lambda kv: -kv[1][0])
            for i, (m, cell) in enumerate(rows[:MAX_MODEL_ROWS]):
                disp = _kimi_display_name(m) if key == "kimi" else m
                token_row(panel, disp, cell[0],
                          cell[0] / float(today_total or 1), model_color(i))
            if len(rows) > MAX_MODEL_ROWS:
                rest = sum(c[0] for _m, c in rows[MAX_MODEL_ROWS:])
                token_row(panel, "+其他(%d个模型)" % (len(rows) - MAX_MODEL_ROWS),
                          rest, rest / float(today_total or 1), "#565f89")
        else:
            tk.Label(panel, text="  今日暂无用量", bg=BG_PANEL, fg=FG_DIM,
                     font=f_small).pack(anchor="w", padx=24, pady=(0, 6))
        tk.Frame(panel, bg=BG_PANEL, height=4).pack()

    def summary_section(parent, snap, full_cum=None):
        """最上方的全部 Agent 汇总行"""
        tools = [k for k in TOOL_KEYS if k in snap and k not in SUM_EXCLUDED]
        today_all = sum(sum(c[0] for c in snap[k]["today_by_model"].values()) for k in tools)
        if full_cum:
            total_all = sum(full_cum.get(k, 0) for k in tools)
        else:
            total_all = sum(sum(c[0] for c in snap[k]["all_by_model"].values())
                            + snap[k].get("cum_baseline", 0) for k in tools)
        panel = tk.Frame(parent, bg="#232336",
                         highlightbackground="#414868", highlightthickness=1)
        panel.pack(fill="x", padx=8, pady=(4, 2))
        row = tk.Frame(panel, bg="#232336")
        row.pack(fill="x", padx=10, pady=(5, 3))
        tk.Label(row, text="Σ 全部 Agent", bg="#232336", fg=FG_BRIGHT,
                 font=f_ui).pack(side="left")
        tk.Label(row, text="今日 %s · 累计 %s" % (fmt_tokens(today_all), fmt_tokens(total_all)),
                 bg="#232336", fg="#e0af68", font=f_num).pack(side="right")
        # R11：不再显示"Σ 合并 A+B 今日"行——00:00 同步只合并刚结束的前一天整天，
        # 当天数据尚未合并，显示半天的合并值会误导。累计已由 full_cum 覆盖，看累计即可。
        tk.Frame(panel, bg="#232336", height=3).pack()

    def render(snap):
        ui["last_snap"] = snap                 # 供折叠/展开按钮即时重绘
        clear(body)
        if not ui["expanded"]:
            footer.pack_forget()
            tools = [k for k in TOOL_KEYS if k in snap and k not in SUM_EXCLUDED]
            total = sum(sum(c[0] for c in snap[k]["today_by_model"].values()) for k in tools)
            pill = tk.Label(body, text=" ⚡ %s " % fmt_tokens(total),
                            bg=BG_PANEL, fg=FG_BRIGHT, font=f_title, padx=14, pady=7)
            pill.pack(padx=1, pady=1)
            # 单击展开(位移小于阈值才算点击,拖动不触发)
            pill.bind("<Button-1>", start_move)
            pill.bind("<B1-Motion>", do_move)
            pill.bind("<ButtonRelease-1>", lambda e: toggle_expand() if not ui["moved"] else None)
            pill.bind("<Button-3>", popup_menu)
        else:
            footer.pack(fill="x", pady=(0, 2))
            full_cum = snap.get("_cum")
            summary_section(body, snap, full_cum)
            for key in DISPLAY_KEYS:
                tool_section(body, key, snap[key],
                             snap.get("_kimi_quota") if key == "kimi" else None,
                             full_cum)
            footer.config(text=" 刷新于 %s · 每 %d 秒自动更新 · 拖标题栏移动,右键菜单" % (
                time.strftime("%H:%M:%S"), SCAN_INTERVAL_MS // 1000))
        autosize()

    def render_placeholder():
        clear(body)
        tk.Label(body, text=" 正在扫描会话数据…(首次约几十秒,之后增量刷新)",
                 bg=BG, fg=FG_DIM, font=f_small, pady=14).pack()
        autosize()

    # ---- 扫描调度:后台线程扫描,UI 轮询取结果 -------------------------------
    def ui_loop():
        snap = monitor.take()
        if snap is not None:
            render(snap)
        if time.time() - _last_save[0] > 120:                # 定期持久化 retired
            save_retired()
        root.after(300, ui_loop)

    def scan_ticker():
        monitor.kick()
        root.after(SCAN_INTERVAL_MS, scan_ticker)

    # ---- 启动 --------------------------------------------------------------
    root.attributes("-topmost", ui["topmost"])
    root.update_idletasks()
    x = ui.get("x")
    y = ui.get("y")
    if x is None or y is None:
        x = max(10, root.winfo_screenwidth() - 370)
        y = 120
    else:
        # 保存的位置可能在别的分辨率/远程桌面/显示器上,启动时钳制回当前屏幕,避免窗口不可见
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w = root.winfo_reqwidth() or 370
        h = root.winfo_reqheight() or 300
        x = max(4, min(x, sw - w - 4))
        y = max(4, min(y, sh - h - 4))
    root.geometry("+%d+%d" % (x, y))
    render_placeholder()
    monitor.kick()
    ui_loop()
    scan_ticker()
    root.protocol("WM_DELETE_WINDOW", do_close)
    root.mainloop()


# ----------------------------------------------------------------------------
# --once 终端输出(调试用)
# ----------------------------------------------------------------------------


def print_once():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    monitor = Monitor()
    monitor.kick()
    while monitor.latest is None:                            # 等待后台扫描完成
        time.sleep(0.2)
    snap = monitor.take()
    today = time.strftime("%Y-%m-%d")
    full_cum = snap.get("_cum")
    for key, data in snap.items():
        if key.startswith("_"):
            continue                                          # _kimi_quota 等附加项没有 today_by_model
        tm, am = data["today_by_model"], data["all_by_model"]
        acc = (full_cum.get(key) if full_cum and key in full_cum
               else sum(c[0] for c in am.values()) + data.get("cum_baseline", 0))
        print("=" * 64)
        print("%s | 今日(%s) 总量: %s | 累计: %s" % (
            TOOL_CONFIGS[key]["label"], today,
            fmt_tokens(sum(c[0] for c in tm.values())),
            fmt_tokens(acc)))
        for m, cell in sorted(tm.items(), key=lambda kv: -kv[1][0]):
            print("   %-30s 总 %-10s 入 %-10s 出 %s" % (
                m, fmt_tokens(cell[0]), fmt_tokens(cell[1]), fmt_tokens(cell[2])))
        if data.get("rate_limits"):
            rate_ts, p = data["rate_limits"]
            win = p.get("window_minutes") or 300
            if rate_ts and (time.time() - rate_ts) <= win * 60:
                print("   [限流] 已用 %s%%(窗口 %s 分钟)" % (p.get("used_percent"), win))
        if data.get("last_model"):
            print("   [最近活动模型] %s" % data["last_model"])
        if key == "kimi":
            q = fetch_kimi_quota()
            if q.get("state") == "ok" and q.get("membership_total"):
                m = q["membership_total"]
                print("   [会员月额度] 已用 %.1f%% · 剩余 %.1f%% · %s" % (
                    m["total_pct"], 100.0 - m["total_pct"], m.get("reset") or ""))
            else:
                print("   [会员月额度] state=%s %s" % (q.get("state"), q.get("message", "")))
    print("=" * 64)


_instance_guard = None


def ensure_single_instance():
    """单实例:PID 文件 + 进程存活检测(比端口占位可靠,不受 TIME_WAIT/防火墙影响)"""
    global _instance_guard
    lock_path = os.path.join(os.path.dirname(STATE_FILE), "widget.pid")
    try:
        if os.path.isfile(lock_path):
            with open(lock_path) as fh:
                old_pid = int((fh.read() or "0").strip())
            if old_pid and old_pid != os.getpid():
                # Windows: tasklist 检查该 PID 是否仍在运行
                import subprocess
                out = subprocess.run(
                    ["tasklist", "/FI", "PID eq %d" % old_pid],
                    capture_output=True, text=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
                if str(old_pid) in (out.stdout or ""):
                    sys.exit(0)                 # 已有实例在跑
    except (OSError, ValueError):
        pass
    try:
        with open(lock_path, "w") as fh:
            fh.write(str(os.getpid()))
        _instance_guard = lock_path
    except OSError:
        pass


if __name__ == "__main__":
    if "--once" in sys.argv:
        print_once()
    else:
        ensure_single_instance()
        build_widget(Monitor())
