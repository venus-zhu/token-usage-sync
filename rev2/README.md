# rev2 —— 合并规则修订版（v2）

> 本目录是 `sync_github.py` 的**修订版**，只替换「合并」这一步，git 操作全部复用 v1。
> **两台机器必须同时跑 v2**，否则会互相覆盖 MERGED 的结果（一台写 max、一台写 sum）。

## 一句话

v1 对两台机器一律取 `max`，会**丢掉用量小的那台**；但直接改成相加，又会在**迁移日**
把同一段历史算两遍。v2 按时间切开：

| 日期 | 合并方式 | 原因 |
| --- | --- | --- |
| `< sum_from`（默认 `2026-12-14`） | `max(PC_A, PC_B)` | 迁移时整包被复制，两机对同一段历史报出**完全相同**的数字，相加必重复 |
| `>= sum_from` | `PC_A + PC_B` | 迁移后各机只从本机日志产生新用量，互不相交，取 max 必遗漏 |

而**每台机器内部**始终取 `max`：账本里同一天同一模型是「累计快照」的追加序列
（`18,690,287 → 19,860,554 → 21,037,571`），它们是同一段用量的递进，加则重复。

## 文件

| 文件 | 作用 |
| --- | --- |
| `merge_core.py` | 合并算法本体，可单独调用验证 |
| `sync_v2.py` | 同步入口：`ensure_repo → sync_from_remote → rebuild_v2 → commit_and_push` |
| `../MERGED/merge_policy.json` | **双方共享**的策略文件，`sum_from` 改这里就能切换口径 |

## 怎么切过来

### A 电脑（本机，已切好）

`bin/nightly_sync.py` 已指向 `rev2/sync_v2.py`，计划任务无需改动。

### B 电脑

```bat
cd /d D:\token-monitor\token-usage-sync
git pull
```

然后把 B 的夜间任务指向 v2（把 `sync_github.py` 换成 `rev2\sync_v2.py`，其余不变）：

```bat
schtasks /Change /TN "TokenUsageSync" /TR "\"<python.exe>\" \"D:\token-monitor\token-usage-sync\rev2\sync_v2.py\""
```

验证（角色必须显式给，v2 不会默认成 PC_B）：

```bat
set TOKEN_SYNC_MACHINE=PC_B
set TOKEN_PKG=D:\token-monitor
<python.exe> D:\token-monitor\token-usage-sync\rev2\sync_v2.py
```

### 验证正确性

```bat
<python.exe> -c "import sys;sys.path.insert(0,r'<仓库>\rev2');import merge_core;print(merge_core.build_merged(r'<仓库>')[1])"
```

输出里 `summed` / `maxed` 分别是"相加的行数"和"取 max 的行数"。
迁移日之前应当全是 `maxed`，`sum_from` 之后应当全是 `summed`。

## 已知边界

- `merge_policy.json` 的 `sum_from` 是**两边共享**的，改它要两台一起生效；
  只改一台会导致两边算出的 MERGED 不一致，互相覆盖。
- 迁移日当天（`2026-12-13`）无法区分"两机各自新增"与"共同继承的历史"，
  因此统一按 max 处理：宁可在这一天少算，也不重复计数。
- `MERGED/merge_baseline.json`（账本时代之前的累计）不参与本文件的相加逻辑。
