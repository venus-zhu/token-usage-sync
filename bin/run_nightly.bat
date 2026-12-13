@echo off
rem 手动触发一次当晚同步（等价于计划任务）。日常无需运行。
rem 日志追加到 <整包>\logs\nightly-sync.log
setlocal
cd /d "%~dp0..\.."
"E:\python\python.exe" "%~dp0nightly_sync.py"
endlocal
