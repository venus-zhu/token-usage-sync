# -*- coding: utf-8 -*-
"""GitHub 双机 Token 账本同步。

目录约定：
  PC_A/usage_ledger.jsonl   A 电脑本机账本
  PC_B/usage_ledger.jsonl   B 电脑本机账本
  MERGED/merged_ledger.jsonl 按(日期,工具,模型)取 max 的合并账本
  MERGED/merge_baseline.json  一次性迁移基线(共享)

本机默认是 B 电脑。另一台设置 TOKEN_SYNC_MACHINE=PC_A。

冲突策略：
  MERGED/* 是可重新生成的派生物，本机账本只写自己那一份，
  所以每轮先 fetch + reset --hard 到 origin/main，再重算并提交，
  不会产生 merge/rebase 冲突。
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.abspath(__file__))
PKG = os.environ.get("TOKEN_PKG", os.path.dirname(REPO))
MACHINE = os.environ.get("TOKEN_SYNC_MACHINE", "PC_B")
BRANCH = os.environ.get("TOKEN_SYNC_BRANCH", "main")
REMOTE = os.environ.get("TOKEN_SYNC_REMOTE", "origin")
SLUG = os.environ.get("TOKEN_SYNC_SLUG", "venus-zhu/token-usage-sync")
STATE = os.path.join(REPO, ".sync_state.json")

if MACHINE not in ("PC_A", "PC_B"):
    raise SystemExit("TOKEN_SYNC_MACHINE 只能是 PC_A 或 PC_B")

ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")


def _kill_tree(pid):
    """git 会拉起 git-remote-https 子进程，必须连孙进程一起杀，否则管道不释放。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=20)
        else:
            import signal
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception:
        pass


def git(args, check=True, timeout=120):
    cmd = ["git"] + args
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    try:
        p = subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=ENV, text=True, encoding="utf-8", errors="replace",
                             creationflags=flags)
    except Exception as exc:
        if check:
            raise RuntimeError("git %s cannot start: %s" % (" ".join(args), exc))
        return subprocess.CompletedProcess(args, 1, "", str(exc))

    try:
        out, err = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        _kill_tree(p.pid)
        try:
            out, err = p.communicate(timeout=10)
        except Exception:
            out, err = "", ""
        rc = 1
        err = (err or "") + " | timeout after %ss" % timeout

    if check and rc != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), (err or out).strip()))
    return subprocess.CompletedProcess(args, rc, out or "", err or "")


def ensure_repo():
    if git(["rev-parse", "--is-inside-work-tree"], check=False).returncode != 0:
        git(["init"])
    cur = git(["symbolic-ref", "--short", "HEAD"], check=False).stdout.strip()
    if cur and cur != BRANCH:
        git(["branch", "-M", BRANCH], check=False)
    if not git(["rev-parse", "--verify", "HEAD"], check=False).returncode == 0:
        # 首次运行：先建立一个空提交，保证后续 reset/push 都有基點
        git(["commit", "--allow-empty", "-m", "init token-usage-sync"], check=False)


def load_ledger(path):
    agg = {}
    if not os.path.isfile(path):
        return agg
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                o = json.loads(line)
            except Exception:
                continue
            k = (o.get("date"), o.get("tool"), o.get("model") or "unknown")
            v = [o.get("total", 0) or 0, o.get("input", 0) or 0, o.get("output", 0) or 0]
            old = agg.get(k)
            if old is None or v[0] > old[0]:
                agg[k] = v
    return agg


def write_ledger(path, agg):
    """把聚合结果写成一文件，每个 (date,tool,model) 一行，行尾固定 LF。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for (dt, tool, model), v in sorted(agg.items(), key=lambda x: (str(x[0][0]), str(x[0][1]), str(x[0][2]))):
            fh.write(json.dumps({
                "date": dt, "tool": tool, "model": model,
                "total": v[0], "input": v[1], "output": v[2],
                "saved_at": now,
            }, ensure_ascii=False) + "\n")
    return path


def write_merged(agg):
    path = write_ledger(os.path.join(REPO, "MERGED", "merged_ledger.jsonl"), agg)
    shutil.copyfile(path, os.path.join(PKG, "merged_ledger.jsonl"))
    return path


def load_state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(d):
    try:
        with open(STATE, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def record_failure(reason):
    st = load_state()
    st["failures"] = int(st.get("failures", 0) or 0) + 1
    st["last_error"] = reason
    st["last_error_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    save_state(st)


def mark_success(total):
    st = load_state()
    fails = int(st.get("failures", 0) or 0)
    st["last_pushed_total"] = total
    st["last_success"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    st["failures"] = 0
    st.pop("last_error", None)
    save_state(st)
    if fails:
        print("recovered: %d previous failure(s) compensated by this full re-upload" % fails)


def guard_push(total):
    """网络异常导致只合并到一半时，拒绝把缩水结果覆盖到远端。"""
    last = int(load_state().get("last_pushed_total", 0) or 0)
    if last and total < last * 0.999:
        print("guard: merged total %d < last pushed %d, refuse to push" % (total, last))
        print("guard: remote state is newer; will retry next run (local data is safe)")
        return False
    return True


def sync_from_remote():
    """拉取远端最新；失败时回退到本地状态。

    用 --mixed 对齐历史：HEAD 和 index 都跟到远端，工作区原地不动。
    另一台的账本(PC_A/PC_B 中非本机那份)和 MERGED 以远端为准。

    为什么不能用 --soft：--soft 只移 HEAD，index 仍指向旧提交的树。
    commit_and_push() 只 stage 数据目录，于是它没 stage 的每个文件都会以
    【旧 blob】进入新提交，把远端的新版代码整批推回旧版（R8 实测事故）。
    --mixed 让 index 等于远端树，未 stage 的文件自然保持远端版本。
    """
    remotes = git(["remote"], check=False).stdout.split()
    if REMOTE not in remotes:
        print("warn: no remote configured")
        return fetch_via_api()
    if git(["fetch", REMOTE, BRANCH], check=False, timeout=60).returncode != 0:
        print("warn: git fetch failed, trying github api")
        return fetch_via_api()
    ref = "%s/%s" % (REMOTE, BRANCH)
    if git(["rev-parse", "--verify", ref], check=False).returncode != 0:
        return fetch_via_api()
    git(["reset", "--mixed", ref], check=False)
    other = "PC_A" if MACHINE == "PC_B" else "PC_B"
    git(["checkout", ref, "--", other, "MERGED"], check=False)
    return True


def rebuild():
    src = os.path.join(PKG, "usage_ledger.jsonl")
    mine_path = os.path.join(REPO, MACHINE, "usage_ledger.jsonl")
    other = "PC_A" if MACHINE == "PC_B" else "PC_B"

    # 本机账本(原始快照，同一天有多行) 与 仓库内本机副本(已压缩) 做并集：
    # 本地账本被截断/重建时能从远端副本恢复，也不会把远端更完整的历史冲掉。
    mine = load_ledger(src)
    recovered = 0
    for k, v in load_ledger(mine_path).items():
        old = mine.get(k)
        if old is None:
            mine[k] = v
            recovered += 1
        elif v[0] > old[0]:
            mine[k] = v
    if recovered:
        print("recovered %d row(s) from remote copy of this machine" % recovered)
    write_ledger(mine_path, mine)

    # 合并口径：每台机器内部按 (日期,工具,模型) 去重取 max（同一台重复上报不累加），
    # 两台之间【相加】（两台各自独立的真实用量）。
    merged = {}
    for name in ("PC_A", "PC_B"):
        for k, v in load_ledger(os.path.join(REPO, name, "usage_ledger.jsonl")).items():
            cur = merged.get(k)
            if cur is None:
                merged[k] = list(v)
            else:
                merged[k] = [cur[0] + v[0], cur[1] + v[1], cur[2] + v[2]]

    merged_path = write_merged(merged)
    total = sum(v[0] for v in merged.values())
    dates = sorted({k[0] for k in merged if k[0]})
    print("machine:", MACHINE, "merged rows:", len(merged),
          "days:", len(dates), "total:", total, "->", merged_path)
    if dates:
        today = time.strftime("%Y-%m-%d")
        if dates[-1] != today:
            print("note: ledger latest date is %s (today %s); whatever is missing will"
                  " be filled in automatically on a later run" % (dates[-1], today))

    updater = os.path.join(PKG, "update_merge_docs.py")
    if os.path.isfile(updater):
        p = subprocess.run([sys.executable, updater], cwd=PKG,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = (p.stdout or "").strip()
        if out:
            print(out)
        if p.returncode != 0:
            print("warn: update_merge_docs.py failed:", (p.stderr or "").strip()[:400])
    return len(merged), total


def gh_token():
    """从 git 凭据或环境变量取 GitHub token，用于 API 兜底推送。"""
    for name in ("TOKEN_SYNC_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        v = os.environ.get(name)
        if v:
            return v
    try:
        p = subprocess.run(
            ["git", "credential", "fill"], cwd=REPO,
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=ENV, timeout=60)
        for line in (p.stdout or "").splitlines():
            if line.startswith("password="):
                return line[len("password="):].strip()
    except Exception:
        pass
    return ""


def api_call(method, path, body=None, token="", timeout=90):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method)
    req.add_header("Authorization", "Bearer %s" % token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw.strip() else {}


def fetch_via_api():
    """git 的 https 被代理拦掉时，用 GitHub contents API 拉对方账本、基线与暗号。

    R13: 原来只拉账本+基线，不拉 upload_done.json。结果 API 通道下对面账本换了、
    暗号却还是本地旧的那份，verify_done 拿到的是过期信号 —— 表现就是
    「没收到新数据却收到结束信号/一直 hash_mismatch」。账本必须与暗号一起拉，
    握手校验才有效。merged_total.json 是对面累计暗号（旧版本可能没有），
    拉取失败不阻塞。
    """
    token = gh_token()
    if not token:
        print("warn: no github token available for api fetch")
        return False
    other = "PC_A" if MACHINE == "PC_B" else "PC_B"
    # 账本 + 其完成暗号必须成对拉取；累计暗号缺失可容忍（对面未升级）。
    targets = [
        "%s/usage_ledger.jsonl" % other,
        "%s/upload_done.json" % other,
        "%s/merged_total.json" % other,
        "MERGED/merge_baseline.json",
    ]
    got = 0
    for rel in targets:
        try:
            d = api_call("GET", "/repos/%s/contents/%s?ref=%s" % (SLUG, rel, BRANCH), token=token)
            raw = base64.b64decode(d.get("content") or "").decode("utf-8", "replace")
            dst = os.path.join(REPO, rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(raw)
            got += 1
            print("api fetch ok:", rel, len(raw), "bytes")
        except Exception as exc:
            print("warn: api fetch %s failed: %s" % (rel, exc))
    return got > 0


def push_via_api(message, paths=None):
    """git 的 https 被代理拦掉时，改用 GitHub Git Data API 提交一次。

    paths 只传本次改动的文件：早期版本会把 ls-files 全部重传，
    于是工作区里的旧版代码会顺着 API 通道把远端新版覆盖掉。
    """
    token = gh_token()
    if not token:
        print("warn: no github token available for api fallback")
        return False
    try:
        ref = api_call("GET", "/repos/%s/git/ref/heads/%s" % (SLUG, BRANCH), token=token)
        head = ref["object"]["sha"]
        commit = api_call("GET", "/repos/%s/git/commits/%s" % (SLUG, head), token=token)
        base_tree = commit["tree"]["sha"]

        listed = paths if paths else git(["ls-files"], check=False).stdout.splitlines()
        entries = []
        for rel in listed:
            rel = rel.replace("\\", "/")
            full = os.path.join(REPO, rel.replace("/", os.sep))
            if not os.path.isfile(full):
                continue
            with open(full, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
            blob = api_call("POST", "/repos/%s/git/blobs" % SLUG,
                            {"content": b64, "encoding": "base64"}, token)
            entries.append({"path": rel, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        if not entries:
            print("warn: nothing to push")
            return False

        tree = api_call("POST", "/repos/%s/git/trees" % SLUG,
                        {"base_tree": base_tree, "tree": entries}, token)
        newc = api_call("POST", "/repos/%s/git/commits" % SLUG,
                        {"message": message, "tree": tree["sha"], "parents": [head]}, token)
        api_call("PATCH", "/repos/%s/git/refs/heads/%s" % (SLUG, BRANCH),
                 {"sha": newc["sha"], "force": False}, token)
        print("pushed via api: %s (%d files)" % (newc["sha"][:7], len(entries)))
        return True
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        print("warn: api push http %s %s" % (exc.code, detail))
        return False
    except Exception as exc:
        print("warn: api push failed:", exc)
        return False


DATA_PATHS = ("PC_A", "PC_B", "MERGED")


def staged_files():
    """本次真正要提交的文件（相对仓库根，正斜杠）。"""
    out = git(["diff", "--cached", "--name-only"], check=False).stdout.splitlines()
    return [p.strip().replace("\\", "/") for p in out if p.strip()]


def commit_and_push(message, include_code=False):
    """只提交数据目录，绝不整树提交。

    原因（2026-12-13 实测踩过）：两台机器都在跑 `git add -A`，谁的工作区里
    留着旧版 README / sync_github.py，谁就会把对方的**新**版本覆盖回**旧**版本。
    实测 README 被从 7834B 打回 5643B、sync_github.py 从 15756B 打回 11133B。

    所以默认只 stage 自己的账本目录 + MERGED/；要改代码请显式
    `commit_and_push(msg, include_code=True)`，或在本地手工 git add 具体文件。
    """
    if include_code:
        git(["add", "-A"])
    else:
        git(["add", "-A", "--"] + list(DATA_PATHS))
    staged = staged_files()
    if staged:
        git(["commit", "-m", message])
    else:
        print("no data changes to commit")
    remotes = git(["remote"], check=False).stdout.split()
    if REMOTE not in remotes:
        print("no remote configured; committed locally only")
        return False
    p = git(["push", REMOTE, "HEAD:%s" % BRANCH], check=False, timeout=60)
    if p.returncode != 0:
        print("warn: git push failed:", (p.stderr or p.stdout).strip()[:300])
        print("warn: falling back to github api")
        return push_via_api(message, staged)
    print("pushed to %s/%s" % (REMOTE, BRANCH))
    return True


def main():
    ensure_repo()
    remote_ok = sync_from_remote()
    if not remote_ok:
        print("warn: remote state unavailable this run, using local copies only")
    rows, total = rebuild()

    # 只有在拿不到远端状态时才用总量做回退保护；正常拉取时信任远端数据
    if not remote_ok and not guard_push(total):
        record_failure("merged total dropped to %d, push skipped" % total)
        return 2

    msg = "sync token ledger %s %s" % (MACHINE, time.strftime("%Y-%m-%d %H:%M:%S"))
    if commit_and_push(msg):
        mark_success(total)
        return 0

    print("retry after refetch...")
    remote_ok = sync_from_remote()
    rows, total = rebuild()
    if not remote_ok and not guard_push(total):
        record_failure("merged total dropped to %d on retry" % total)
        return 2
    if commit_and_push(msg + " (retry)"):
        mark_success(total)
        return 0

    record_failure("push failed on both attempts")
    print("error: merged locally but push failed twice; next successful run will")
    print("       re-upload the full ledger, so nothing is lost by this failure")
    return 1


if __name__ == "__main__":
    sys.exit(main())
