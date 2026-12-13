# 修订记录（REVISIONS）

> **动任何脚本前先读这里。** 每条记录都写明「改了什么 / 为什么 / 两台各自要做什么」。
> 最新一条在最上面。两台机器同步后应能看到同一份本文件。

---

## R4 · 2026-12-13 · 调度脚本入库（`bin/`）+ 角色不再硬编码

**改了什么**
- `bin/ledger_refresh.py`、`bin/nightly_sync.py`、`bin/run_nightly.bat` **移入仓库** `token-usage-sync/bin/`。
- 三个脚本不再用固定父目录层数推整包路径，改为**向上查找 `usage_ledger.jsonl`**
  （也支持 `TOKEN_PKG` 环境变量覆盖），所以放在仓库里也能定位到整包。
- `bin/nightly_sync.py` 的机器角色不再写死 `PC_A`，改为
  `环境变量 TOKEN_SYNC_MACHINE` > `<整包>/machine.txt` > 默认 `PC_A`。
  `machine.txt` 位于整包根目录（仓库之外），**不会被提交**，两台各写各的。

**为什么**
1. 两台跑同一份调度脚本才能行为一致；放在仓库里就天然共享、也有历史可追溯。
2. 原先把 `MACHINE = "PC_A"` 写死在脚本里。脚本一旦共享，B 机照抄运行会把自己的数据
   写进 `PC_A/` 目录——这是本仓库最严重的一类事故。所以必须改成读本机配置。

**两台要做什么**

- **PC_A（本机）**：已完成。
  - 整包根目录已有 `machine.txt`，内容 `PC_A`。
  - 两个计划任务的执行路径已改为
    `C:\Users\15398\token-monitor\token-usage-sync\bin\nightly_sync.py`。
  - 旧的 `C:\Users\15398\token-monitor\bin\` 已删除，**不要再往那里放脚本**。

- **PC_B**：
  1. `cd /d D:\token-monitor\token-usage-sync && git pull`
  2. 在整包根目录建 `D:\token-monitor\machine.txt`，内容写 `PC_B`
  3. 把夜间任务指向新脚本（**不再指 `rev2\sync_v2.py`**，`bin\nightly_sync.py` 内部会调它）：
     ```bat
     schtasks /Change /TN "TokenUsageSync" /TR "\"<python.exe>\" \"D:\token-monitor\token-usage-sync\bin\nightly_sync.py\""
     ```
  4. 自检：
     ```bat
     <python.exe> -c "import sys;sys.path.insert(0,r'D:\token-monitor\token-usage-sync\bin');import nightly_sync as n;print(n.MACHINE,n.PKG)"
     ```
     必须输出 `PC_B D:\token-monitor`。**若输出 PC_A，先停下**，说明 `machine.txt` 没生效。

**注意**
`bin/nightly_sync.py` 依赖整包根目录下的 `token_widget.py`、`update_merge_docs.py`、
`usage_ledger.jsonl`。这三样仍在整包根目录，**未纳入版本管理**，换机时随包拷贝。

---

## R3 · 2026-12-13 · 合并口径修正为「机内 max、机间分时期」（v2）

**改了什么**
新增 `rev2/`（`merge_core.py` + `sync_v2.py` + `README.md`）与 `MERGED/merge_policy.json`。
`sync_github.py` 保留不动，作为 v1 参考。

**为什么**
v1 对两机一律取 `max`：

- 两机同一天用同一工具+型号时，**用量小的那台被丢弃**（实测：`hy4-flash-free` A=4,287,756、B=34,710,808，合并后只剩 34.7M）。
- 但直接改成相加也不对：迁移时整包被复制，两机对 `2026-12-13` 报出的是**同一段历史**
  （实测 `deepseek` A=14,501,017、B=8,362,579，其中 8,362,579 是共同继承的），相加会把 8.36M 算两遍。

所以按时间切开：

| 日期 | 规则 |
| --- | --- |
| `< 2026-12-14`（迁移日及以前） | `max(A,B)` —— 共用历史，相加会重复 |
| `>= 2026-12-14` | `A + B` —— 各自独立产生，取 max 会遗漏 |
| 每台机器内部 | 始终 `max` —— 同日本身就是累计快照序列 |

**两台要做什么**

- **PC_A（本机）**：已完成。`bin/nightly_sync.py` 已指向 `rev2/sync_v2.py`，计划任务未变。
- **PC_B**：`git pull` 后把夜间任务指向 `token-usage-sync\rev2\sync_v2.py`，
  并显式设 `TOKEN_SYNC_MACHINE=PC_B`（v2 不再默认 PC_B，忘设会直接报错退出，故意如此）。
  详见 `rev2/README.md`。

**注意**
`MERGED/merge_policy.json` 是两边共享的。**只改一台会导致两套算法互相覆盖**，改必须两台一起。

---

## R2 · 2026-12-13 · PC_A 接入 + 每晚 23:00 同步 + 网络异常补漏

**改了什么**
- A 机克隆仓库、设 `TOKEN_SYNC_MACHINE=PC_A`
- 新增 `bin/ledger_refresh.py`：重扫日志补齐账本（只追加更大的值）
- 新增 `bin/nightly_sync.py`：刷新 → 同步，带 4 次重试与线路切换
- 新增 `update_merge_docs.py`：由 MERGED 生成 `Token合并总表.md`（不覆盖 `Token数据总表.md`）
- 计划任务：`TokenUsageSync`（每天 23:00）、`TokenUsageSyncCatchUp`（07:00 / 15:00）

**为什么**
1. 悬浮窗的 `save_daily_ledger()` **只写「今天」，跨日后永不回头**。所以 23:00 之后产生的
   23:00–24:00 用量，过了零点就再没有任何机制会补进账本 → 必须靠重扫补写。
2. 账本只在悬浮窗运行时更新；窗口没开则整日空缺 → refresh 直接读日志，不依赖窗口。
3. 网络会抖（实测同一小时内直连时通时不通）→ 重试 + 代理兜底 + 隔小时补跑。

**两台要做什么**
- **PC_A**：已完成，无需操作。
- **PC_B**：无需改动（v1 仍是它的运行版本），但建议在切 v2 前先按 R3 操作。

**补算的口径**
`ledger_refresh` 默认重扫「基线日（`MERGED/merge_baseline.json` 的 `migrated_at`）→ 今天」
**全部日期**，不是固定一天，所以连续漏几天都能一次补回。基线日之前的日期**禁止**补写，
否则会与基线累计重复计数。

---

## R1 · 2026-12-13 · 仓库初始入库

**内容**
`sync_github.py`（v1，机间一律 max）、`check_sync.py`、`setup.ps1`、`PC_A/`、`PC_B/`、`MERGED/`。

**两台要做什么**
- **PC_B**：已按 `setup.ps1` 配置，每天 23:50 同步。
- **PC_A**：待接入。

---

## 约定

1. 只写自己角色对应的目录（`PC_A/` 或 `PC_B/`），绝不写对方目录。
2. `MERGED/` 是派生物，两台都可重算，结果必须一致。
3. `MERGED/merge_baseline.json` 两份共用，**禁止**各自生成或改写。
4. 不要 `git push -f`。
5. 改脚本先 `git commit` 再跑同步，避免未提交改动与远端冲突。
6. 每次改动都要在本文件追加一条，写清「两台各自要做什么」。
