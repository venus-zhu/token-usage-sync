# -*- coding: utf-8 -*-
"""每天 00:00（午夜）的双机同步主流程，带重试与补漏。

口径：**慢一点没关系，一条都不能丢。**

两层兜底，针对两种不同的失效：

  A. 「账本漏算某天」—— ledger_refresh.py 每次重扫**基线日之后的全部日期**
     （不是固定两天）。所以哪怕连续几天没同步，下一次也会把那几天一起算回来。

  B. 「算对了但推不上去」—— 本文件负责：
       1) 单次运行内重试 4 次（0s / 30s / 120s / 300s），逐次换线路；
       2) 推送失败时不写 last_success.json；
       3) 每天 07:00 与 15:00 各有一个 --catchup 补跑点，发现昨晚没成功就立刻补推。

   第 3 点之所以必要：sync_github.py 每次都是把**整份** usage_ledger.jsonl 拷进
   PC_A/ 再重算 MERGED，而不是只传当天的增量。所以补跑一次就等于把漏掉的那几天
   全部补上，不会只补一天。

为什么改到 00:00（午夜）
------------------------
旧版 23:00 跑，物理上不可能包含 23:00-24:00 这最后一段，要等**第二天**才作为
「昨天」补进账本，容易在跨日前后看到残缺值。改到 00:00 后，运行瞬间「昨天」整天
已经结束，账本按日志时间戳把昨天整天完整补入 —— 当天毕、当天积累，不自欺。
账本仍按 (日期,工具,模型) 取 max：后到的完整值覆盖先到的残缺值，不重复也不丢。

用法
----
  python nightly_sync.py            # 正常同步（计划任务 00:00 用这个）
  python nightly_sync.py --catchup  # 补漏：昨晚没成功才跑，成功过就直接退出
  python nightly_sync.py --catchup --force   # 强制补漏，忽略"昨晚已成功"
"""
import datetime
import json
import os
import subprocess
import sys
import time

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
    """向上找 usage_ledger.jsonl 所在目录。

    脚本现在放在仓库里的 bin/ 下（整包的孙目录），而整包根目录才是账本所在，
    所以不能再用固定的父目录层数，必须靠账本文件本身来定位。
    也支持用 TOKEN_PKG 环境变量显式覆盖。
    """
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
REPO = os.path.join(PKG, "token-usage-sync")
if not os.path.isdir(REPO):           # 整包根目录下没有仓库时，说明脚本本身就在仓库内
    REPO = os.path.dirname(HERE)
REFRESH = os.path.join(HERE, "ledger_refresh.py")
SYNC = os.path.join(REPO, "rev2", "sync_v2.py")   # v2：机内 max、机间按时期 sum/max
LOG_DIR = os.path.join(PKG, "logs")
LOG = os.path.join(LOG_DIR, "nightly-sync.log")
STATE = os.path.join(LOG_DIR, "last_success.json")
FALLBACK_PROXY = "http://127.0.0.1:7897"


def _machine_name(pkg):
    """本机角色：环境变量 > <整包>/machine.txt > PC_A。

    绝不能写死。脚本现在两台共用，写死会让对方把自己那份写进本机目录。
    machine.txt 放在整包根目录（仓库之外），所以不会被提交、两台互不干扰。
    """
    m = os.environ.get("TOKEN_SYNC_MACHINE")
    if m in ("PC_A", "PC_B"):
        return m
    try:
        with open(os.path.join(pkg, "machine.txt"), encoding="utf-8") as fh:
            m = fh.read().strip()
        if m in ("PC_A", "PC_B"):
            return m
    except Exception:
        pass
    return "PC_A"


MACHINE = _machine_name(PKG)

# 4 次尝试：立即、30 秒后、2 分钟后、5 分钟后。慢不要紧，别放弃。
RETRY_DELAYS = (0, 30, 120, 300)

PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
              "ALL_PROXY", "all_proxy")


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def child_env(proxy=None):
    env = dict(os.environ)
    for k in PROXY_KEYS:
        env.pop(k, None)
    if proxy:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[k] = proxy
    env["TOKEN_SYNC_MACHINE"] = MACHINE
    env["TOKEN_PKG"] = PKG
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run(args, proxy=None, timeout=3600):
    try:
        p = subprocess.run(args, cwd=PKG, capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           env=child_env(proxy), timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "timeout after %ss" % timeout


def reachable(proxy, timeout=15):
    """快速探测 git 能否连上远端，避免在 sync 内部白等一次长超时。"""
    try:
        p = subprocess.run(["git", "ls-remote", "origin", "main"], cwd=REPO,
                           capture_output=True, text=True, timeout=timeout,
                           env=child_env(proxy))
        return p.returncode == 0
    except Exception:
        return False


def pick_route():
    """优先直连；不通再用本机代理。都不通返回 None，照常尝试（由下游报错）。"""
    if reachable(None):
        log("网络探测：直连 github 可用")
        return None
    if reachable(FALLBACK_PROXY):
        log("网络探测：直连不通，改用 %s" % FALLBACK_PROXY)
        return FALLBACK_PROXY
    log("网络探测：直连与代理均不通，仍按直连尝试")
    return None


def last_night_boundary():
    """最近一次 00:00（午夜）的时间戳。用来判断「昨晚那次到底成没成」。

    同步已改到午夜 00:00：边界取当天 00:00。
      · 00:00 正点跑：now>=b，边界=当天00:00；
      · 07:00/15:00 补漏：now>=b，若 mark_success 的 at>=当天00:00 即判定今晚已成功；
      · 23:59 补漏：now>=b，同样比较当天00:00。
    这样无论补漏在何时触发，比较的都是「今天这次午夜同步」是否成功。
    """
    now = datetime.datetime.now()
    b = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return b.timestamp()


def already_synced_since_last_night():
    try:
        with open(STATE, encoding="utf-8") as fh:
            at = float(json.load(fh).get("at") or 0)
    except Exception:
        return False
    return at >= last_night_boundary()


def mark_success():
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(STATE, "w", encoding="utf-8") as fh:
            json.dump({"at": time.time(),
                       "iso": time.strftime("%Y-%m-%dT%H:%M:%S")}, fh)
    except Exception:
        pass


def do_sync():
    """带重试与换线路的同步。成功返回 0。"""
    preferred = pick_route()
    alt = FALLBACK_PROXY if preferred is None else None
    routes = [preferred, alt]

    for i, delay in enumerate(RETRY_DELAYS, 1):
        if delay:
            log("距第 %d/%d 次尝试还有 %d 秒…" % (i, len(RETRY_DELAYS), delay))
            time.sleep(delay)
        proxy = routes[(i - 1) % len(routes)]
        log("同步尝试 %d/%d（线路：%s）" % (i, len(RETRY_DELAYS), proxy or "直连"))
        rc, out = run([sys.executable, SYNC], proxy=proxy)
        for line in out.strip().splitlines():
            log("  sync | " + line)
        if rc == 0:
            return 0
        log("尝试 %d 失败（rc=%d）" % (i, rc))
    return 1


def main(argv):
    catchup = "--catchup" in argv
    force = "--force" in argv

    log("=" * 56)
    if catchup:
        if not force and already_synced_since_last_night():
            log("补漏检查：昨晚的同步已成功，本次跳过")
            return 0
        log("补漏检查：昨晚没有成功同步，立即补推")

    log("sync start (machine=%s, python=%s)" % (MACHINE, sys.executable))

    # ---- 1. 刷新账本（基线日之后全部日期，幂等自愈）----
    rc, out = run([sys.executable, REFRESH])
    for line in out.strip().splitlines():
        log("  refresh | " + line)
    if rc != 0:
        log("warn: ledger refresh 失败 (rc=%d)，仍继续同步已有账本" % rc)

    # ---- 2. 同步推送（带重试）----
    rc = do_sync()

    if rc == 0:
        mark_success()
        log("nightly sync OK")
    else:
        log("nightly sync FAILED —— 已耗尽所有重试；"
            "下一次 00:00 或 07:00/15:00 补漏会带上漏掉的日期一起重推")
    log("=" * 56)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
