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

## 2. 同步协议

每台机器执行同一个脚本 `sync_github.py`，动作顺序固定：

```text
1. git fetch origin main
2. 用远端版本对齐「对方的账本目录」和 MERGED/（本地源码不动）
3. 把自己整包里的 usage_ledger.jsonl 拷进自己角色的目录
4. 读取 PC_A + PC_B 两份账本
5. 按 (日期, 工具, 模型) 取 total 最大值合并 → MERGED/merged_ledger.jsonl
6. 同步一份到整包根目录 merged_ledger.jsonl
7. 调用 update_merge_docs.py 刷新 Token数据总表.md
8. git add / commit / push origin main
9. 若 push 失败（对方刚推过），重新 fetch → 重算 → 再推一次
```

第 5 步取 `max` 而不是求和，是为了**同一台机器重复上报时不会重复计数**；两台机器的历史有重叠（同一份旧机基线）时也不会翻倍。

## 3. 仓库结构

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

## 4. 账本格式

`usage_ledger.jsonl`，每行一个 JSON，UTF-8：

```json
{"date":"2026-12-13","tool":"workbuddy","model":"deepseek-v4.1-flash","total":123456,"input":100000,"output":23456,"cum_total":5702984662,"saved_at":"2026-12-13T18:39:00"}
```

- `date`：`YYYY-MM-DD`
- `tool`：`codex` / `workbuddy` / `zcode` / `kimi` / `antigravity` / `dsh` / `claude`
- `model`：模型名，未知填 `unknown`
- `total` / `input` / `output`：该天该模型的 token 数
- `cum_total`：该工具截至当时的累计（合并只用 `total`，`cum_total` 仅供报表参考）

## 5. A 电脑接入（只做一次）

### 方式一：一键脚本（推荐）

1. 把 B 电脑整个 `D:\token-monitor` 拷到 A 电脑同一路径。
2. 在 A 电脑用 **PowerShell** 执行：

```powershell
cd "D:\token-monitor"
powershell -ExecutionPolicy Bypass -File ".\token-usage-sync\setup.ps1"
```

脚本依次完成：clone 仓库（若还没有）→ 设置 `TOKEN_SYNC_MACHINE=PC_A` → 探测 Python → 首次同步 → 注册每天 23:50 的计划任务。

首次同步会弹一次 Git 凭据窗口，登录 `venus-zhu` 账号即可。

### 方式二：手动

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

### 验证

```powershell
py -V:3.14 "D:\token-monitor\token-usage-sync\check_sync.py"
```

输出会显示：本机角色、两份账本行数、合并行数、远端是否落后、`merge_baseline.json` 是否存在。

## 6. 每日自动运行

B 电脑已用 WorkBuddy 自动化：每天 **23:50** 执行

```bat
py -V:3.14 "D:\token-monitor\token-usage-sync\sync_github.py"
```

A 电脑由 `setup.ps1` 注册 Windows 计划任务 `TokenUsageSync`，同样每天 23:50。手动触发：

```powershell
Start-ScheduledTask -TaskName "TokenUsageSync"
```

## 7. 规则与红线

1. **不要手动改 `PC_A/`**（B 电脑上）或 `PC_B/`（A 电脑上）——会被下一轮覆盖。
2. **不要改 `MERGED/merge_baseline.json`**，它是两台共用的唯一基线。
3. **不要 `git push -f`**，会把对方账本冲掉。
4. **不要把同一份数据同时写进两个角色目录**，会重复计数。
5. 改完 `sync_github.py` / 本 README 后，**先 `git commit` 再跑同步**，避免未提交改动与远端冲突。
6. 不追求实时：两边都是「每天 23:50 上报一次」，中间产生的数据在下次同步时补齐。

## 8. 排障

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `TOKEN_SYNC_MACHINE 只能是 PC_A 或 PC_B` | 环境变量拼错 | 重设 `setx TOKEN_SYNC_MACHINE PC_A` 并重开终端 |
| `push failed` 且重试仍失败 | 凭据失效 | 在终端手动 `git -C token-usage-sync push` 走一次登录 |
| 合并数字突然翻倍 | 两边都改了 `merge_baseline.json` | `git checkout origin/main -- MERGED/merge_baseline.json` 后重跑 |
| `update_merge_docs.py failed` | 整包不完整 | 确认 `D:\token-monitor\update_merge_docs.py` 存在 |
| A 电脑上账本一直为空 | 那台机器的悬浮窗没跑 | 先启动 `启动悬浮窗.bat` 生成账本，再同步 |

## 9. 当前状态

- 仓库：https://github.com/venus-zhu/token-usage-sync （Private）
- B 电脑：已接入，每天 23:50 自动同步
- A 电脑：待接入，按第 5 节操作
