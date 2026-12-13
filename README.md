# Token 用量双机同步

两台电脑的 Token 用量账本同步仓库。

**核心规则：每台电脑都上传自己那份账本，也都读下对方的账本，合并后更新本地报表。**

仓库是 Private，只有 `venus-zhu` 能读写。

---

## 1. 角色与目录

| 角色 | 机器 | 本机整包路径 | 仓库内负责写入 |
| --- | --- | --- | --- |
| `PC_B` | 当前这台（已配置好） | `D:\token-monitor` | `PC_B/usage_ledger.jsonl` |
| `PC_A` | 另一台 | 任意，建议同路径 | `PC_A/usage_ledger.jsonl` |

红线：

- **只写自己角色对应的目录**，绝不写对方目录。
- `MERGED/` 是派生物，两台都可以重算，内容必须一致。
- `MERGED/merge_baseline.json` 是一次性迁移基线，**两台共用同一份，不要各自生成**，否则累计会翻倍。

## 2. 合并口径

这是最容易搞错的地方，写清楚。**权威定义在 `rev2/merge_core.py` + `MERGED/merge_policy.json`，
本节只是摘要；改动请先读 `REVISIONS.md`（R3 定口径、R4 脚本入库、R5 修整树覆盖）。**

```text
同一台机器内部：同一 (日期, 工具, 模型) 反复上报        → 取 max（当日累计快照序列）
两台机器之间 · 日期 <  sum_from（默认 2026-12-14）      → 取 max(A,B)
两台机器之间 · 日期 >= sum_from                         → A + B
```

原因是两机的关系变过一次，只用一条规则必错：

- **机内**：账本是「当日累计快照」，同一天反复写同一个键（`18,690,287 → 19,860,554 → 21,037,571`），
  同一段用量的递进快照，相加会重复 → 取 max。
- **迁移日及以前**：换机时整包被复制，两机对同一段历史报出**完全相同**的数字
  （实测 A 的 12 行里有 4 行与 B 的快照逐字节相同），相加必重复 → 取 max。
- **迁移日之后**：两台各自只从本机日志产生新用量，互不相交，取 max 会**丢掉用量小的那台**
  → 相加。

`sum_from` 写在 `MERGED/merge_policy.json`，**两台共享**，要改必须两台一起改，
否则两边算出的 MERGED 不一致、互相覆盖。

## 3. 同步协议

每台机器执行同一个入口 `bin/nightly_sync.py`（内部依次跑 `bin/ledger_refresh.py`
→ `rev2/sync_v2.py`），动作顺序固定：

```text
1. git fetch origin main（失败则退回 GitHub API 拉取）
2. 用远端版本对齐「对方的账本目录」和 MERGED/（本地源码不动）
3. 把自己整包里的 usage_ledger.jsonl 压缩成「每天每模型一行」
   并与仓库内自己那份做并集 → 本地账本被截断时能从远端恢复
4. 读取 PC_A + PC_B 两份账本
5. 台内取 max、台间按 `sum_from` 分时期（早于=max / 晚于=相加）→ MERGED/merged_ledger.jsonl
6. 同步一份到整包根目录 merged_ledger.jsonl
7. 调用 update_merge_docs.py 刷新 Token数据总表.md
8. git add（**只 stage 自己的账本目录 + MERGED/**）/ commit / push（失败则退回 GitHub API 提交）
9. 两次都失败 → 记录到 .sync_state.json，下次运行整份重传补上
```

**全量重算，不按天裁剪。** 每一轮都读整份账本，所以任何一天漏掉的数据，只要账本里有，下一次同步就会自动补进去。

## 4. 仓库结构

```text
PC_A/usage_ledger.jsonl        A 电脑写
PC_B/usage_ledger.jsonl        B 电脑写
MERGED/merged_ledger.jsonl     合并结果，脚本生成
MERGED/merge_baseline.json     迁移基线，两份共用，禁止改写
sync_github.py                 同步脚本
check_sync.py                  自检脚本
setup.ps1                      一键接入脚本（A 电脑用）
README.md                      本文件
```

## 5. 账本格式

`usage_ledger.jsonl`，每行一个 JSON，UTF-8：

```json
{"date":"2026-12-13","tool":"workbuddy","model":"deepseek-v4.1-flash","total":123456,"input":100000,"output":23456,"saved_at":"2026-12-13T18:39:00"}
```

- `date`：`YYYY-MM-DD`
- `tool`：`codex` / `workbuddy` / `zcode` / `kimi` / `antigravity` / `dsh` / `claude`
- `model`：模型名，未知填 `unknown`
- `total` / `input` / `output`：该天该模型的 token 数

## 6. A 电脑接入（只做一次）

### 6.1 一键脚本

1. 把 B 电脑整个 `D:\token-monitor` 拷到 A 电脑同一路径。
2. **清空拷过去的账本**（关键，见 6.2）。
3. 在 A 电脑用 PowerShell 执行：

```powershell
cd "D:\token-monitor"
powershell -ExecutionPolicy Bypass -File ".\token-usage-sync\setup.ps1"
```

脚本依次完成：clone 或接管仓库 → 设置 `TOKEN_SYNC_MACHINE=PC_A` → 探测 Python → 首次同步 → 注册每天 23:50 的计划任务。

首次同步会弹一次 Git 凭据窗口，登录 `venus-zhu` 账号即可。

### 6.2 为什么要清空账本

整包是从 B 拷过去的，所以 A 上的 `usage_ledger.jsonl` 里装的是 **B 的历史快照**。如果直接同步，这部分会被当成 A 的用量，和 B 的数据重复计算。

正确做法（在 A 电脑上执行一次）：

```powershell
cd "D:\token-monitor"
ren usage_ledger.jsonl usage_ledger.from_B.bak
```

A 的悬浮窗会在 30 秒内用 **A 本机日志** 重新生成 `usage_ledger.jsonl`，那份才是 A 的真实用量。备份文件留着不影响任何统计。

### 6.3 手动接入（等价）

```powershell
cd "D:\token-monitor"
git clone https://github.com/venus-zhu/token-usage-sync.git token-usage-sync
setx TOKEN_SYNC_MACHINE PC_A
# 整包不在 D:\token-monitor 时再加一句
setx TOKEN_PKG "实际的整包路径"
```

**重新打开终端**，然后：

```powershell
py -V:3.14 "D:\token-monitor\token-usage-sync\sync_github.py"
```

### 6.4 验证

```powershell
py -V:3.14 "D:\token-monitor\token-usage-sync\check_sync.py"
```

它会显示：本机角色、两份账本行数与去重合计、MERGED 合计是否等于两者之和、远端落后几个提交。

## 7. 每日自动运行

B 电脑：WorkBuddy 自动化，每天 **23:00**：

```bat
py -V:3.14 "D:\token-monitor\token-usage-sync\sync_github.py"
```

A 电脑：`setup.ps1` 注册的计划任务 `TokenUsageSync`，时间可用 `-Time` 指定。手动触发：

```powershell
Start-ScheduledTask -TaskName "TokenUsageSync"
```

## 8. 容错与补偿

网络不稳是常态，脚本按下面的顺序降级，**任何一次失败都不会丢数据**：

| 环节 | 首选 | 备用 | 都失败时 |
| --- | --- | --- | --- |
| 拉取 | `git fetch` | GitHub contents API | 用本地副本继续算，并跳过回退保护以外的推送 |
| 推送 | `git push` | GitHub Git Data API | 本地提交保留，写 `.sync_state.json` 记录失败次数 |
| 补数据 | — | — | 下次运行整份重算重传，之前缺的日期自动补齐 |

两个额外保护：

- **回退保护**：只有在拿不到远端状态、且本次合并总量比上次成功推送的少时，才拒绝推送（防止用一半数据覆盖远端）。
- **失败计数**：`.sync_state.json` 记录 `failures` 和 `last_error`（本机文件，不提交）。下次成功后打印「已补偿 N 次失败」。

## 9. 规则与红线

1. **不要手动改 `PC_A/`**（B 电脑上）或 `PC_B/`（A 电脑上）——会被下一轮覆盖。
2. **不要改 `MERGED/merge_baseline.json`**，它是两台共用的唯一基线。
3. **不要 `git push -f`**，会把对方账本冲掉。
4. **整包拷贝后必须清空 `usage_ledger.jsonl`**，否则对方历史被当成本机数据重复计算。
5. 改完 `sync_github.py` / 本 README 后，**先 `git commit` 再跑同步**。
6. 不追求实时：两边每天同步一次，中间产生的数据下次补上。

## 10. 排障

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `TOKEN_SYNC_MACHINE 只能是 PC_A 或 PC_B` | 环境变量拼错 | 重设 `setx TOKEN_SYNC_MACHINE PC_A` 并重开终端 |
| `git fetch failed` 但随后 `api fetch ok` | 代理拦了 git over HTTPS | 正常，已自动走 API |
| `guard: merged total < last pushed` | 远端状态拿不到且本地数据变少 | 等下次网络恢复，脚本会补 |
| `push failed` 两次 | 网络或凭据问题 | 检查 `git -C token-usage-sync push` 能否手动通过 |
| 合并数字偏大 | 某台整包是从对方拷的、账本没清 | 按 6.2 清空该机账本 |
| `update_merge_docs.py failed` | 整包不完整 | 确认 `D:\token-monitor\update_merge_docs.py` 存在 |

## 11. 当前状态

- 仓库：https://github.com/venus-zhu/token-usage-sync （Private）
- B 电脑：已接入，每天 23:00 自动同步
- A 电脑：已开始上传数据（`PC_A/` 非空）
