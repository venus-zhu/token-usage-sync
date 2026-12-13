# token-usage-sync

两台电脑的 Token 用量账本同步仓库（私有）。B 电脑负责本机数据，A 电脑负责另一台。

## 目录约定

```text
PC_A/usage_ledger.jsonl      A 电脑写，B 电脑只读
PC_B/usage_ledger.jsonl      B 电脑写，A 电脑只读
MERGED/merged_ledger.jsonl   两台合并结果（按 日期+工具+模型 取最大值）
MERGED/merge_baseline.json   一次性迁移基线，两台共用，不要各自生成
sync_github.py               同步脚本
```

## B 电脑（当前这台，D:\token-monitor）

已经配好，无需额外操作。每天 23:50 自动执行：

```bat
py -V:3.14 D:\token-monitor\token-usage-sync\sync_github.py
```

手动执行：

```powershell
py -V:3.14 "D:\token-monitor\token-usage-sync\sync_github.py"
```

## A 电脑（另一台）一次性配置

1. 把整个 `D:\token-monitor` 整包拷到 A 电脑同一路径（或任意路径）。
2. 克隆本仓库到整包内的 `token-usage-sync`：

```powershell
cd "D:\token-monitor"
git clone https://github.com/venus-zhu/token-usage-sync.git token-usage-sync
```

3. 设置本机角色为 A（只设一次，永久生效）：

```powershell
setx TOKEN_SYNC_MACHINE PC_A
```

4. 重新打开终端，确认：

```powershell
py -V:3.14 -c "import os; print(os.environ.get('TOKEN_SYNC_MACHINE'))"
```

5. 如果整包不在 `D:\token-monitor`，再设一个：

```powershell
setx TOKEN_PKG "实际路径"
```

6. 首次运行，让 Git 记住凭据（会弹出一次登录/凭据窗口）：

```powershell
py -V:3.14 "D:\token-monitor\token-usage-sync\sync_github.py"
```

7. 给 A 电脑也加每日自动化（可选）：每天 23:50 运行同一条命令。

## 冲突与数据安全

- 脚本每轮先 `fetch`，再用远端版本覆盖 `PC_A/`（A 的账本，本机无权改动）和 `MERGED/`（派生物，会重算）。
- 本机只重写自己的 `PC_x/usage_ledger.jsonl`，因此两台不会互相覆盖。
- `MERGED/` 按 `(日期, 工具, 模型)` 取 `max` 合并，重复同步不会重复累加。
- **改完 `sync_github.py` 或本 README 后，先 `git commit` 再运行同步**，否则未提交的源码改动可能被远端版本覆盖。
- 推送失败会自动重取一次再重推，不会覆盖另一台已推送的数据。
