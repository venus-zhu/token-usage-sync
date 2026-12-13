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

if MACHINE not in ("PC_A", "PC_B"):
    raise SystemExit("TOKEN_SYNC_MACHINE 只能是 PC_A 或 PC_B")

ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0")


def git(args, check=True, timeout=180):
    p = subprocess.run(["git"] + args, cwd=REPO, capture_output=True,
                       text=True, encoding="utf-8", errors="replace",
                       env=ENV, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), (p.stderr or p.stdout).strip()))
    return p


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


def write_merged(agg):
    path = os.path.join(REPO, "MERGED", "merged_ledger.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(path, "w", encoding="utf-8") as fh:
        for (dt, tool, model), v in sorted(agg.items(), key=lambda x: (str(x[0][0]), str(x[0][1]), str(x[0][2]))):
            fh.write(json.dumps({
                "date": dt, "tool": tool, "model": model,
                "total": v[0], "input": v[1], "output": v[2],
                "saved_at": now,
            }, ensure_ascii=False) + "\n")
    shutil.copyfile(path, os.path.join(PKG, "merged_ledger.jsonl"))
    return path


def sync_from_remote():
    """拉取远端最新；失败时回退到本地状态。

    用 --soft 对齐历史，保留本地工作区，避免冲掉未提交的源码改动；
    另一台的账本(PC_A/PC_B 中非本机那份)和 MERGED 以远端为准。
    """
    remotes = git(["remote"], check=False).stdout.split()
    if REMOTE not in remotes:
        print("warn: no remote configured")
        return fetch_via_api()
    if git(["fetch", REMOTE, BRANCH], check=False).returncode != 0:
        print("warn: git fetch failed, trying github api")
        return fetch_via_api()
    ref = "%s/%s" % (REMOTE, BRANCH)
    if git(["rev-parse", "--verify", ref], check=False).returncode != 0:
        return fetch_via_api()
    git(["reset", "--soft", ref], check=False)
    other = "PC_A" if MACHINE == "PC_B" else "PC_B"
    git(["checkout", ref, "--", other, "MERGED"], check=False)
    return True


def rebuild():
    src = os.path.join(PKG, "usage_ledger.jsonl")
    dst = os.path.join(REPO, MACHINE, "usage_ledger.jsonl")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.isfile(src):
        shutil.copyfile(src, dst)
    else:
        open(dst, "a", encoding="utf-8").close()

    merged = {}
    for name in ("PC_A", "PC_B"):
        for k, v in load_ledger(os.path.join(REPO, name, "usage_ledger.jsonl")).items():
            old = merged.get(k)
            if old is None or v[0] > old[0]:
                merged[k] = v

    merged_path = write_merged(merged)
    print("machine:", MACHINE, "merged rows:", len(merged), "->", merged_path)

    updater = os.path.join(PKG, "update_merge_docs.py")
    if os.path.isfile(updater):
        p = subprocess.run([sys.executable, updater], cwd=PKG,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = (p.stdout or "").strip()
        if out:
            print(out)
        if p.returncode != 0:
            print("warn: update_merge_docs.py failed:", (p.stderr or "").strip()[:400])
    return len(merged)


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
    """git 的 https 被代理拦掉时，用 GitHub contents API 拉对方账本与基线。"""
    token = gh_token()
    if not token:
        print("warn: no github token available for api fetch")
        return False
    other = "PC_A" if MACHINE == "PC_B" else "PC_B"
    targets = ["%s/usage_ledger.jsonl" % other, "MERGED/merge_baseline.json"]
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


def push_via_api(message):
    """git 的 https 被代理拦掉时，改用 GitHub Git Data API 提交一次。"""
    token = gh_token()
    if not token:
        print("warn: no github token available for api fallback")
        return False
    try:
        ref = api_call("GET", "/repos/%s/git/ref/heads/%s" % (SLUG, BRANCH), token=token)
        head = ref["object"]["sha"]
        commit = api_call("GET", "/repos/%s/git/commits/%s" % (SLUG, head), token=token)
        base_tree = commit["tree"]["sha"]

        listed = git(["ls-files"], check=False).stdout.splitlines()
        entries = []
        for rel in listed:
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


def commit_and_push(message):
    git(["add", "-A"])
    if git(["diff", "--cached", "--quiet"], check=False).returncode != 0:
        git(["commit", "-m", message])
    else:
        print("no local changes to commit")
    remotes = git(["remote"], check=False).stdout.split()
    if REMOTE not in remotes:
        print("no remote configured; committed locally only")
        return False
    p = git(["push", REMOTE, "HEAD:%s" % BRANCH], check=False)
    if p.returncode != 0:
        print("warn: git push failed:", (p.stderr or p.stdout).strip()[:300])
        print("warn: falling back to github api")
        return push_via_api(message)
    print("pushed to %s/%s" % (REMOTE, BRANCH))
    return True


def main():
    ensure_repo()
    sync_from_remote()
    rebuild()
    msg = "sync token ledger %s %s" % (MACHINE, time.strftime("%Y-%m-%d %H:%M:%S"))

    if commit_and_push(msg):
        return 0
    # 远端在此期间被另一台推进：重新拉取、重算、再推一次
    print("retry after refetch...")
    sync_from_remote()
    rebuild()
    if commit_and_push(msg + " (retry)"):
        return 0
    print("error: sync finished locally but push failed on both attempts")
    return 1


if __name__ == "__main__":
    sys.exit(main())
