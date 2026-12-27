# 修订记录（REVISIONS）

> **动任何脚本前先读这里。** 每条记录都写明「改了什么 / 为什么 / 两台各自要做什么」。
> 最新一条在最上面。两台机器同步后应能看到同一份本文件。

---

## R15 · 2026-12-28 · 修复 CRLF 导致握手恒报 hash_mismatch、白等 600s

**现象/原因**
12-26（11m44s）与 12-28 重跑（14m31s）中，PC_B 校验 PC_A 账本恒报 `hash_mismatch`，
等满 `MAX_PEER_WAIT=600s` 才超时降级；数据本身无误，纯属校验误判。
根因：本机全局 `core.autocrlf=true`（PortableGit etc/gitconfig，仓库原先无 `.gitattributes`），
`sync_from_remote()` 的 `git checkout ref -- PC_A MERGED` 把远端 LF 账本检出成 CRLF；
而 `upload_done.json` 的 `ledger_sha256` 基于 LF 计算，`verify_done()` 却对原始字节求哈希。
实测 PC_A 账本 29 个 CRLF：原始 SHA `d6831c3c…` ≠ 暗号 `d56994e3…`，
LF 规范化后 `d56994e3…` 与暗号完全一致。PC_B 账本由 `write_ledger(newline="\n")` 写出
且 `sync_from_remote()` 从不 checkout 本机目录，故保持 LF、对面握手为 ok/0s —— 造成
「PC_A 同步快、PC_B 同步慢」的不对称。

**改了什么**
1. `rev2/merge_core.py::_sha256_file()`：求哈希前统一把 `\r\n` 归一为 `\n`，
   与两机已有 LF 暗号向后兼容，两机改动前后暗号均可校验通过。
2. 新增 `.gitattributes`：`*.jsonl text eol=lf`，从源头禁止账本检出为 CRLF。
3. 本机工作区既有 CRLF 账本按新属性重新检出为 LF。

**两台各自要做什么**
两台都 `git pull` 拿到新的 `merge_core.py` 与 `.gitattributes` 即可；无需改 machine.txt、
无需重算账本或重置暗号，下次同步握手即恢复 0s 校验通过。

---

## R14 · 2026-12-16 · 握手等待窗口 300s → 600s（10 分钟）

**现象/原因**
12-16 00:00 两台同时同步，PC_B 读到 PC_A 账本 `hash_mismatch`（对面正在写/传的中间态），
按旧上限等 300s 后超时降级，用旧账本合并 → sigma 少算 1.15 亿。铁证：对面那次
`merged_total.json` 的 `computed_at=00:12:58`，即约 12 分钟才传完，5 分钟窗口必然够不着。
第二次对面传完后重跑即握手 ok。数据是 0 点完整快照、上传早晚不影响口径——问题纯在窗口太短。

**改了什么**
`rev2/merge_core.py` 的 `MAX_PEER_WAIT` 300 → 600 秒；`rev2/sync_v2.py` 两处注释同步为 10 分钟。
`sync_v2.py` 通过 `merge_core.MAX_PEER_WAIT` 引用，无独立数值，故只改一处生效。
注：`nightly_sync.py` 的 `RETRY_DELAYS=(0,30,120,300)` 是同步重试间隔，与握手窗口无关，不动。

**两台各自要做什么**
两台都 `git pull` 拿到新的 `merge_core.py` 即可，无需改本机其它文件或 machine.txt。
窗口变长只影响"对面传得慢时多等一会"，不影响数据口径；对面掉线时 600s 后仍会降级不卡死。

---

## R13 · 2026-12-15 · 两机上传「合并算完的历史累计」并互相比对；修 API 通道握手失效

**现象/原因**
00:00 同步时对面没收到本机数据、却收到了结束信号（`upload_done.json`），
因为 git https 被拦、改走 GitHub API 逐文件上传时，`sync_github.fetch_via_api()`
**只拉账本和基线、不拉对面的 `upload_done.json`**。于是本机拿新账本配旧暗号去
`verify_done()`，得到 `hash_mismatch` 或错误的"完成"，握手形同虚设。

**改了什么**
1. `sync_github.py::fetch_via_api()`：账本必须与 `upload_done.json` **成对拉取**，
   再顺带拉对面的 `merged_total.json`（缺失可容忍，对面未升级不阻塞）。
2. **R13b 更正**：累计暗号的算法**不能在整包根目录的 `update_merge_docs.py` 里**——
   那文件不进 git，修复传不到 PC_A。改为放进仓库内 `rev2/merge_core.py`
   的 `compute_cumulative(repo, pkg)`，与总表 sigma 同口径（已实测两算法结果相同，
   都是 16,658,121,223）。`sync_v2.rebuild_v2()` 直接调它写
   `<MACHINE>/merged_total.json`，不再依赖整包根目录脚本是否更新。
3. `rev2/merge_core.py`：新增 `TOTAL_NAME=merged_total.json` 及
   `write_merged_total` / `read_merged_total` / `compare_merged_totals`。
4. `rev2/sync_v2.py`：`rebuild_v2()` 写本机 `<MACHINE>/merged_total.json`，
   与账本同提交上传；`main()` 调 `check_totals()` 比对两机累计。
5. 比对是**检查项、不阻塞同步**：两边都有暗号才比，相同=match，不同=mismatch 报警，
   缺一边=incomplete 暂不比对（旧版本兼容）。容差 1 token。

**为什么这条规则有用**
账本握手只能保证"对面账本传完整了"，不能保证"两机口径一致"。新增的累计暗号
直接对总表的最终 Σ，两边各自算完一比对，口径漂移/漏算立刻可见。

**两台要做什么**
- **PC_A**：`git pull` 即可拿到全部修复（R13b 已把累计算法搬进仓库，
  不再依赖整包根目录脚本）。下次同步自动写 `PC_A/merged_total.json` 上传。
- **PC_B**：已改好并写好本机暗号，已 push（c2549e4 → 本次 R13b 再推一版）。
- 注意：整包根目录的 `update_merge_docs.py` 仍会写一份 `merge_total.json` 供本地
  总表/悬浮窗参考，那只是本地派生物、不进 git；协议链路不依赖它，两边 git pull 即可。

---

## R12 · 2026-12-14 · 修「完整累计」静默失效（基线文件没复制到整包根目录）

**现象**
R9 的 `merged_cumulative()` 在悬浮窗里从来没生效过：它读
`<整包>/merge_baseline.json`，但该文件只在 `token-usage-sync/MERGED/` 下，
`write_merged()` 只把 `merged_ledger.jsonl` 复制到整包根目录。
读不到基线 → 函数返回 `None` → 调用方**静默回退成"仅本机"累计**。
表现就是：悬浮窗累计比 `Token数据总表.md` 少一大截，看起来像"没更新"。

**改了什么**
1. `rev2/sync_v2.py`：`write_merged()` 之后把 `MERGED/merge_baseline.json`
   一并复制到整包根目录，保证悬浮窗每次同步后都能拿到。
2. `app/token_widget.py`：`merged_cumulative()` 增加回退路径
   `<整包>/token-usage-sync/MERGED/merge_baseline.json`，即使复制失败也能算。

**验证**
补上基线后 `merged_cumulative()` 返回：

| 工具 | 完整累计 |
| --- | ---: |
| Codex | 7,475,193,613 |
| WorkBuddy | 5,832,329,480 |
| Kimi | 1,146,971,014 |
| ZCode | 1,104,979,529 |
| DeepSeek Harness | 888,576,152 |
| Antigravity | 54,587,036 |
| **Σ** | **16,502,636,824** |

**两台要做什么**
- **PC_A**：已修。`merge_baseline.json` 已复制到根目录，悬浮窗下次重绘即生效（无需重启）。
- **PC_B**：`git pull` 后同理；若 B 的整包根目录也没有该文件，
  手动 `copy token-usage-sync\MERGED\merge_baseline.json .` 一次即可，
  以后同步会自动复制。

---

## R11 · 2026-12-14 · 悬浮窗去掉「Σ 合并 A+B 今日」行；合并口径 = 只合并前一日整天，累计总量更新到位即可

**改了什么**
1. `app/token_widget.py` 的 `summary_section()` 删除了「Σ 合并 A+B / 今日 … 同步于 …」那一行
   （及其唯一调用 `read_merged_today()` 的界面引用；函数本身保留但不再显示）。
2. 汇总区只保留「Σ 全部 Agent · 今日 / 累计」一行；其中**累计**仍是完整口径
   （迁移基线 + retired + Kimi 锁定基数 + 两机合并账本，见 R9），数据来自 R10 的合并产物。

**为什么**
- 合并时间已改到 **00:00**（R10）。00:00 那次同步合并的是**刚结束的前一天整天**，
  目的是把累计总量更新到位；当天（合并后这一天）的数据还没进入合并。
- 悬浮窗原来那行「Σ 合并 A+B 今日」显示的是合并产物里"当天"的零星值——要么为空、
  要么是半天的残缺值，会让人误以为数据丢了。既然当天不合并，这行就没有意义，去掉。
- 要看完整数据看**累计**即可；"今日"保持本机实时视角不变。

**规则（两台通用）**
- 合并口径：**只合并前一日整天，把累计总量更新到位即可**；当天尚未合并的数据不在悬浮窗显示。
- 悬浮窗不再出现任何「合并 A+B 今日」行；只显示「Σ 全部 Agent 今日 / 累计」+ 各工具累计。
- 以后若要把当天数据也纳入显示，须等次日 00:00 合并完成后看累计，不在当天显示半成品。

**两台要做什么**
`git pull` 取到新的 `app/token_widget.py` 后**重启悬浮窗**生效（代码改了但旧进程仍读旧代码）。
合并账本、总表逻辑不变，无需重算。

---

## R10 · 2026-12-13 · 合并口径改为「相加 − 共用基线」；同步时间改到 00:00

**改了什么**
1. `MERGED/merge_policy.json` 的 `sum_from` 由 `2026-12-14` 改为 **`2026-12-13`**：
   从今天起机间按 `A + B` 相加，只有早于该日的日期按 `max`。
2. 新增 `MERGED/merge_overlap.json`：登记**迁移时被复制到 PC_A 的共同历史**
   `(日期, 工具, 模型) -> [总,入,出]`。
3. `rev2/merge_core.py` 相加后**扣除**该基线；扣到低于任一单机时按比例回收，
   保证结果不低于单机。统计里新增 `subtracted` 计数。
4. 同步时间由 23:00 改为 **00:00**。理由：23:00 那次物理上不含 23:00–24:00，
   必须靠第二天重算才补齐；改到 00:00 时"昨天"已经完整，一次到位。
   本机（PC_B）自动化任务 rrule 已改为 `FREQ=DAILY;BYHOUR=0;BYMINUTE=0`；
   `bin/nightly_sync.py` 的 `last_night_boundary()` 由 `hour=23` 改为 `hour=0`，
   文档中的 23:00 字样同步改为 00:00（否则补漏判断会把午夜同步误判成未完成）。

**为什么不是纯相加**
- 两台跑的是各自本机的不同用量 → 取 `max` 会丢掉小的那台，必须相加。
- 但换机时整个包被复制，两台对同一段历史都会报数 → 纯相加会算两次。
- 所以：`合并 = A + B − 共用基线`。

已登记的共同历史（2026-12-13）：

| 工具 / 模型 | 共用基线 |
| --- | ---: |
| workbuddy / deepseek-v4.1-flash | 8,362,579 |
| zcode / deepseek-flash | 18,690,287 |

**hy4-flash-free 不列入，因为是封顶**：它是免费额度的每日封顶值，两台各自独立命中，
属各自真实用量，不是共用数据。（A 侧 4,288,756 从 18:00 到 23:00 一直未变，即封顶平台期。）

**结果对比（2026-12-13，23:01 快照）**

| 工具 / 模型 | A | B | 旧(max) | 纯相加 | **新(相加−共用)** |
| --- | ---: | ---: | ---: | ---: | ---: |
| codex / gpt-6.3-astra | – | 34,565,049 | 34,565,049 | 34,565,049 | **34,565,049** |
| workbuddy / deepseek | 44,314,334 | 27,001,177 | 44,314,334 | 71,315,511 | **62,952,932** |
| workbuddy / hy4 | 4,288,756 | 34,776,413 | 34,776,413 | 39,065,169 | **39,065,169** |
| zcode / deepseek-flash | 21,037,571 | 19,860,554 | 21,037,571 | 40,898,125 | **22,207,838** |
| **合计** | 69,640,661 | 116,203,193 | 134,693,367 | 185,843,854 | **158,790,988** |

**两台要做什么**
`merge_policy.json` / `merge_overlap.json` 在 `MERGED/` 下，属共享配置。PC_B `git pull`
后自动生效，但**夜间任务时间也要改成 00:00**，否则两边日期边界不同、算出的 MERGED 会不一致。
以后若再换机或再发生整包复制，必须在 `merge_overlap.json` 里登记新的共用基线。

---

## R9 · 2026-12-13 · 悬浮窗显示完整累计 + 上传完成暗号（防读到"传一半"的账本）

**改了什么**

1. `app/token_widget.py`：悬浮窗的"累计"改用与 `Token数据总表.md` 完全一致的口径
   —— 迁移基线(`merge_baseline.json`) + `retired`(codex) + Kimi 锁定基数 + 两机合并账本
   (`merged_ledger.jsonl`，按 日期×工具×模型 取 max)。"今日"仍是本机实时扫描，不变。
   新函数 `merged_cumulative()`；`Monitor._run()` 把结果放进 `_cum`；
   `tool_section`/`summary_section`/`print_once` 优先用它，读不到时回退旧本机口径。
   实测 Σ(不含 Claude)=16,417,409,303，与总表一致（此前悬浮窗只显示 77.52 亿的本机视角）。
2. `rev2/merge_core.py`：新增**上传完成暗号** `PC_X/upload_done.json`，内容含
   本机账本的 `sha256` + 行数 + 总量 + 完成时间。与账本在**同一次 commit** 提交，
   对面 fetch 到的账本和暗号必然配套。提供 `write_done()` / `verify_done()` /
   `read_done()`；校验失败分 `no_stamp` / `hash_mismatch` / `rows_mismatch`。
3. `rev2/sync_v2.py`：合并前 `wait_peer_uploaded()` 校验对面账本暗号。
   账本 sha 与暗号不符 = 疑似正在上传/传一半 → 每 10 秒重新 fetch + 校验，
   **最多等 5 分钟**；超时不无限等（对面可能掉线），打印警告后按现有数据合并，
   再由 `guard_push` 阻挡明显缩水的推送。对面从未有过暗号(旧账本)视为未启用协议，
   不阻塞、直接合并。写本机账本后落自己的暗号，日志打印暗号摘要。重试路径同样等待。

**为什么**

用户实测发现悬浮窗累计(77.52亿)远小于总表(164.17亿)，根因是两者口径不同：
悬浮窗只读本机磁盘可见日志，看不到迁移基线和另一台的数据——不是数据丢失。
另外两台同时同步或 git push 失败走 GitHub API 逐文件上传时，本机可能 fetch 到
"账本已更新、暗号还没到"的中间态；若此时合并会把残缺账本写进 MERGED 并推上去，
造成永久少算。故约定完成暗号，且加 5 分钟上限避免对面掉线时卡死。

**两台要做什么**

- **PC_B**：已完成。本轮同步会写 `PC_B/upload_done.json` 并推送；悬浮窗代码已更新，
  需重启悬浮窗进程才会显示新口径（右键退出后重新运行 `启动悬浮窗.bat`）。
- **PC_A**：
  1. `git pull` 取本修订（含 `app/`、`rev2/` 的新版代码）；
  2. 跑一次升级后的同步（夜间 23:00 自动跑，或手动 `bin/nightly_sync.py`），
     首次会补写 `PC_A/upload_done.json` 并推送；
  3. 两端都有暗号后，协议正式生效；此前 PC_B 遇到 PC_A 无暗号不会等待，不阻塞。
- **共同**：`upload_done.json` 在 `PC_A/ PC_B/` 内，属 DATA_PATHS，随数据目录一起提交，
  不要手工删除；账本与暗号必须同提交，禁止只改账本不落暗号。

---

## R13 · 2026-12-14 · 悬浮窗累计改为实时（不再等夜间合并快照）

> 编号说明：本条原写 R9，与 A 的 R9（显示完整累计 + 上传完成暗号）撞号，
> 已改为 R13（R10/R11/R12 为 A 的修订）。内容与 R9 无关，是实时化改造。

**改了什么**（只改 `app/token_widget.py`，合并算法本体未动）
1. 新增 `live_merged_cumulative()`：每次扫描（30 秒）用
   `本机整包/usage_ledger.jsonl`（悬浮窗实时写入）+ `仓库/<对方>/usage_ledger.jsonl`
   当场重算合并，**直接复用 `rev2/merge_core.py` 的 `load_machine` / `load_policy` /
   `load_overlap`，合并规则与夜间完全同一份实现**，不复制口径。
2. 扫描里 `full = live_merged_cumulative()`，夜间快照 `merged_cumulative()` 只作兜底；
   两者都在时逐项取 `max`，避免实时链路短暂读不到对方账本导致累计倒退。
3. 静态部分不变：迁移基线 `merge_baseline.json` + `retired.codex` + Kimi 锁定基数。

**为什么**
R7 把悬浮窗代码入库时保留了旧的累计口径：只读 `merged_ledger.jsonl`，那是每晚
23:00 的合并产物，白天冻结。实测 12-14 13:28 的截图：Antigravity 今日已用
1305.9 万，累计却仍是基线 5458.7 万（账本里该工具 0 行），Codex / WorkBuddy
也少算了当天新增的 3989.9 万 / 854.0 万。用户要求「悬浮里全部实时，0 点合并后
也要立刻刷成新累计」，故改为每次扫描重算。

**实测对照**（同一时刻，--once 输出）

| 工具 | 改前（夜间快照） | 改后（实时重算） |
| --- | --- | --- |
| Codex | 74.75亿 | **75.15亿** |
| WorkBuddy | 58.32亿 | **58.48亿**（合并后按 A 的 R10 新口径重算） |
| Antigravity | 5458.7万 | **6764.6万** |

实时重算复用了 `rev2/merge_core.py`，因此 **A 的 R10 新口径（`sum_from=2026-12-13`
+ `merge_overlap.json` 扣共用历史）自动生效**，不需要在悬浮窗里另写一套规则。
上面的 WorkBuddy 数字是合并 R10-R12 之后按新口径复测的结果（旧口径下为 58.41亿）。

另做故障注入：向本机账本追加一行 +1 亿，下一次重算 Antigravity 立刻增加
99,580,955（12-14 起是相加日，对方 neon 模型也参与，属正确 v2 口径）；删掉该行后
恢复原值。

**两台要做什么**
- **PC_B**：已完成，悬浮窗 PID 25496 已加载。
- **PC_A**：`git pull` 取本提交即可；`machine.txt` 若不存在默认按 `PC_A` 处理，
  对方账本自动读 `PC_B/usage_ledger.jsonl`。无需改配置、无需重启同步任务。

---

## R8 · 2026-12-13 · 修 `reset --soft` 导致的代码回退（R6/R7 曾被整批冲掉）+ guard 基线须随口径重置

**事故（实测，不是推演）**

PC_B 20:40 的夜间同步推了 `49ccf6ca`，把 PC_A 刚入库的 R6/R7 **整批推回旧版**：

| 文件 | A 的新版 | B 推上去之后的远端 |
| --- | --- | --- |
| `REVISIONS.md` | 13,860 | **9,181**（R6/R7 记录消失） |
| `bin/ledger_refresh.py` | 9,279 | **8,997** |
| `rev2/sync_v2.py` | 4,693 | **3,796**（R6 的 guard/压缩全丢） |
| `app/` | 2 个文件 | **整个目录不存在** |

已由 `ef22e65` 原样恢复（从 A 的 `2be5939a` 取回）。

**为什么**（`sync_github.py` 的 `sync_from_remote()`）

```python
git(["reset", "--soft", ref])                       # 只移 HEAD，index 仍是旧提交的树
git(["checkout", ref, "--", other, "MERGED"])       # 只检出对方账本和 MERGED
```

`--soft` 之后 index 里全是**旧 blob**。`commit_and_push()` 按 R5 只 stage
`PC_A/ PC_B/ MERGED/`，于是它没 stage 的每个文件都按旧 blob 进了新提交 ——
**R5 的「限制 stage 范围」反而把回退范围固定下来了**：stage 谁提交谁，
不 stage 的全退回旧版。R5 只防住了「工作区旧文件被 add」，没防住「index 旧 blob 被 commit」。

**改了什么**

`sync_from_remote()`：`reset --soft` → **`reset --mixed`**。
`--mixed` 让 HEAD 和 index 一起跟到远端，工作区原地不动：
未 stage 的文件保持远端版本，本机数据文件仍显示为 modified 由 `commit_and_push` 提交。
`rev2/sync_v2.py` 调的就是 `sg.sync_from_remote()`，改一处两台都生效。

**顺带修掉：R6 的 guard 在 B 上会永久拒推**

R6 的 `guard_push()` 拿 `last_pushed_total` 当基线，而 B 的 `.sync_state.json` 里
这个值是 **v1「台间一律相加」时代的 134,536,654**（迁移日重复算了两遍）。
v2 正确值 119,984,845 比它小，于是 guard 每次都判「缩水」并拒推：

```text
guard: merged total 119984845 < last pushed 134536654, refuse to push
```

已把 B 的重置为 119,984,845（见 `.sync_state.json` 的 `baseline_note`）。
**规则：以后每次切换合并口径，必须同时重置 `last_pushed_total`**，
否则新旧口径的数字不可比，guard 会一直拦。

**两台要做什么**

- **PC_B**：已完成。`sync_github.py` 为 `--mixed` 版，`REVISIONS.md`/`app/`/`bin/`/`rev2/` 已与 A 对齐。
- **PC_A**：
  1. `git pull` 取 `ef22e65`（否则 A 的本地也是 R5 之前的 `--soft` 版，照样会回退）；
  2. 确认 `sync_github.py` 里是 `reset", "--mixed"`，不是 `--soft`；
  3. A 的 `.sync_state.json` 里 `last_pushed_total` 若还是 v1 时代的数，同样按上面重置。

---

## R7 · 2026-12-13 · 悬浮窗代码纳入版本管理（`app/`）

**改了什么**
1. `token_widget.py`（67 KB）与 `dsh_sessions.js` 移入仓库 `token-usage-sync/app/`。
2. `token_widget.py` 的 `STATE_FILE` 不再按"脚本同目录"推导，改为**向上查找
   `widget_state.json`**（找不到再退 `TOKEN_PKG`）。原因：代码进版本库后，
   状态文件必须留在整包根目录，不能跟着代码进仓库。
   其余路径（`usage_ledger.jsonl`、`token_detail_export.json`）都由 `STATE_FILE`
   所在目录推出，一并留在根目录，无需改动。
3. `启动悬浮窗.bat`（整包根目录）改为启动 `token-usage-sync\app\token_widget.py`。
   自启动快捷方式 `TokenMonitor.lnk` 指向的是这个 bat，所以**自启动不受影响**。
4. `bin/ledger_refresh.py` 改为优先从 `app/` 导入 `token_widget`，整包根目录旧副本仅作兜底。
5. `package_tool.py` 增加"根目录找不到就去 `app/` 取"的回退；便携包内仍写入
   **扁平版** `启动悬浮窗.bat`（指向包根目录），因为便携包不含 `token-usage-sync/`。

**为什么**
R5 提到 B 改了 `token_widget.py` 的 `save_daily_ledger()`，但这个文件在整包根目录、
**不在版本管理内**，导致两台实现悄悄分叉、无法追溯、也无法对齐。

**有意不采纳 B 的 `save_daily_ledger` 改法**
B 的版本让悬浮窗每次保存时调用 `bin/ledger_refresh.py`，而后者是**全量重扫所有日志**；
悬浮窗每 2 分钟存一次，等于每 2 分钟做一次全盘扫描。而"昨天"的补齐现在由
每晚 23:00 的 `bin/ledger_refresh.py` 全日期重扫负责，已经覆盖了跨午夜的缺口。
所以仓库版本保留原有的轻量写法。若以后确实需要，再改也不迟。

**两台要做什么**

- **PC_A（本机）**：已完成。
  - 根目录旧副本已备份为 `token_widget.py.bak-20261213-2024-appmoved`、
    `dsh_sessions.js.bak-20261213-2024-appmoved`（确认无误后可删）。
  - 实测 `app/token_widget.py --once` 正常，`STATE_FILE` 指向
    `C:\Users\15398\token-monitor\widget_state.json`。
  - 便携包打包正常（53.9 KB，内含 `token_widget.py` 68015 B）。

- **PC_B**：
  1. `cd /d D:\token-monitor\token-usage-sync && git pull`
  2. **先备份** `D:\token-monitor\token_widget.py` 与 `dsh_sessions.js`
     （B 的 `save_daily_ledger` 是自己改的，覆盖后不可恢复）
  3. 删除整包根目录的这两个文件
  4. 把 `D:\token-monitor\启动悬浮窗.bat` 第二行改为
     `start "" "<pythonw路径>" "%~dp0token-usage-sync\app\token_widget.py"`
  5. 确认 `widget_state.json` **仍在整包根目录**（不要在 `app/` 下）
  6. 自检：`<python.exe> D:\token-monitor\token-usage-sync\app\token_widget.py --once`

---

## R6 · 2026-12-13 · v2 吸收 R5 的保护（压缩 / 缩水拒推 / 失败记录）

**背景**
R5 把保护加在 `sync_github.py` 的 `main()` 里，但两台实际运行的是
`rev2/sync_v2.py`，它有自己的 `main()`，因此**绕过了这些保护**。
代码改了、路径没走到，等于没生效。

**改了什么**（`rev2/sync_v2.py`）
1. 写 `PC_A/usage_ledger.jsonl` 后，用 `sg.load_ledger` + `sg.write_ledger` 压缩成
   「每天每模型一行」，与 v1 `rebuild()` 同格式。本地 `usage_ledger.jsonl` 仍是原始
   快照序列；合并端本就按机内 max，压缩不丢数值。
2. 推送前 `sg.guard_push(total)`：合并总量比上次推送缩水超过 0.1% 就**拒绝推送**。
3. 成功 `sg.mark_success(total)`，失败 `sg.record_failure(reason)`。

**为什么**
没有 guard 时，一旦 fetch 失败退化到 API 只拉到部分账本，合并总量会变小，
再 push 就把远端更完整的结果冲掉。源账本虽在，但远端 MERGED 会短暂错误。

**两台要做什么**
- **PC_A**：已完成。实测 `merged total: 110,047,978`，推送 `82f354e`，
  `PC_A/` 副本已压缩为 3 行。
- **PC_B**：无需改动，跑 `bin/nightly_sync.py` 即自动用上。

**工作流变化（重要）**
`commit_and_push(msg)` 默认 `include_code=False`，只提交数据目录。
以后改代码必须自己单独提交，不能再指望夜间同步顺手带上：

```
git add -A && git commit -m "code: ..." && git push origin main
```

**遗留待办**
R5 提到 B 改了 `token_widget.py` 的 `save_daily_ledger()` 去调用 `bin/ledger_refresh.py`。
但 `token_widget.py` 在整包根目录、**不在版本管理内**，所以 A 这边仍是原版。
两台的这个文件目前不一致——不影响同步（A 的悬浮窗没在跑），换机或排查时需注意。

---

## R5 · 2026-12-13 · 同步不再整树提交（修互相覆盖）+ PC_B 接入 bin/

**改了什么**

1. `sync_github.py` 的 `commit_and_push()` 默认只 stage `PC_A/ PC_B/ MERGED/`，
   新增 `include_code=True` 才整树提交；`push_via_api()` 同步收窄，只上传本次改动的文件。
2. PC_B 接入 `bin/`：整包根目录新增 `machine.txt`（内容 `PC_B`），夜间任务改指
   `bin\nightly_sync.py`。PC_B 原先自建的 `sync_pc_b.bat`、根目录 `ledger_refresh.py` **已删除**，
   统一改用仓库里这一份，不再各写一份实现。
3. 悬浮窗 `token_widget.py` 的 `save_daily_ledger()` 改为调用 `bin/ledger_refresh.py`
   （原来自己写一份"只写今天"的逻辑）。

**为什么**

R5 之前两台都 `git add -A` 整树提交，谁的工作区里留着旧版文件，谁就把对方的**新**版本
覆盖回**旧**版本。本次已实际发生：

| 文件 | 被覆盖前 | 被覆盖后 |
| --- | --- | --- |
| `README.md` | 7,834 B（11 节完整版） | 5,643 B（旧版） |
| `sync_github.py` | 15,756 B（含 API 兜底 + 超时杀进程树） | 11,133 B |
| `check_sync.py` | 4,999 B | 4,984 B |

原因是 A 机工作区里的这几个文件还是旧版，A 一跑同步就把它们提交回去了。
更严重的是：`push_via_api()` 早期会把 `git ls-files` 全部重传，**连兜底通道都会覆盖**。

**两台要做什么**

- **PC_B**：已完成。`machine.txt`=PC_B、夜间任务指 `bin\nightly_sync.py`、悬浮窗已重启。
- **PC_A**：
  1. **必须** `git pull` 后再跑同步，否则会继续用旧版覆盖上面的文件；
  2. 建议把 A 侧 `sync_github.py` 也升级到本版本（`commit_and_push` 限制到数据目录），
     否则 A 仍是整树提交，B 这边的修正每次都会被 A 打回；
  3. 检查 A 的 `machine.txt` 内容仍是 `PC_A`。

**验证方法**

```bat
py -c "import sys;sys.path.insert(0,r'<仓库>\bin');import nightly_sync as n;print(n.MACHINE,n.PKG)"
```

必须输出 `PC_B D:\token-monitor`（A 机输出 `PC_A`）。若输出 PC_A，先停下，是 `machine.txt` 没生效。

**补充：PC_B 切 v2 的记录（原先被 A 的 R4 覆盖，此处补回）**

PC_B 已按 R3 把夜间任务从 `sync_github.py`（v1，一律相加）切到 `rev2/sync_v2.py`；
现在由 `bin/nightly_sync.py` 内部调用，角色由 `machine.txt` 决定。
A 若误跑 v1，会立刻把口径退回"一律相加"，请勿混用。

迁移日（`2026-12-13`）实测取舍：A 的 12 行里有 4 行与 B 的快照逐字节相同
（`18:00:26` 的 hy4 4,288,756、deepseek-v4.1 8,362,579、zcode 18,690,287，
`18:02:51` 的 zcode 19,860,554），证明继承真实存在。v2（max）= 99,525,566，
v1（sum）= 134,536,654，差额里 ≥ 24,149,310 是纯重复。当天取 max 的代价是
B 的 `workbuddy/deepseek-v4.1-flash` 10,861,778 被吃掉，属已声明的单日取舍。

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
