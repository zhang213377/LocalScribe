@echo off
setlocal
chcp 65001 >nul
title 听记 LocalScribe - 关闭
cd /d "%~dp0"
set PORT=18768
for /f "usebackq delims=" %%p in (`py -3.11 -c "import sqlite3;c=sqlite3.connect('data/localscribe.db');r=c.execute('select value from sys_settings where key=?',('server_port',)).fetchone();print(r[0] if r and r[0] else 18768)" 2^>nul`) do set PORT=%%p
echo 正在关闭 听记 LocalScribe 工作台（端口 %PORT%）...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$port=%PORT%; $here=[regex]::Escape((Get-Location).Path); $ids=@(); $c=Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue; if($c){$ids+=$c.OwningProcess}; Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.CommandLine -match ($here + '\\app\\(asr|llm|api)_worker\.py') } | ForEach-Object { $ids += $_.ProcessId }; Get-CimInstance Win32_Process | Where-Object { $_.Name -like '听记-LocalScribe*' -and $_.CommandLine -and $_.CommandLine -match $here } | ForEach-Object { $ids += $_.ProcessId }; $ids=$ids|Select-Object -Unique; foreach($id in $ids){ taskkill /PID $id /T /F 2>&1 | Out-Null }; Write-Host ('Stopped ' + @($ids).Count + ' process(es)')"
echo 工作台已关闭。
timeout /t 2 /nobreak >nul
