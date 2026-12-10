@echo off
chcp 65001 >nul
title TurbuLAB 湍流客服启动器（跨电脑便携版）
cd /d "%~dp0"

echo ========================================================
echo   TurbuLAB 湍流助理 · 跨电脑客服启动器
echo   启动即开启自动回复，关闭服务则不回复任何消息
echo ========================================================
echo.

set "PATH=%USERPROFILE%\.local\bin;%PATH%"

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] 首次在这台电脑运行，正在自动配置 Python 3.12 环境...
    where uv >nul 2>nul
    if errorlevel 1 (
        powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
        set "PATH=%USERPROFILE%\.local\bin;%PATH%"
    )
    uv venv --python 3.12
    uv pip install -r requirements.txt segno
)

if not exist "bin\cloudflared.exe" (
    echo [2/4] 正在自动下载免费公网 HTTPS 隧道组件...
    mkdir bin >nul 2>nul
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile 'bin\cloudflared.exe'"
)

echo [3/4] 正在启动本地 AI 客服大脑 (Gemini 4 Neon Medium) 与公网隧道...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='SilentlyContinue';" ^
  "$existing = Get-NetTCPConnection -LocalPort 8000 -State Listen; if ($existing) { $existing | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force } };" ^
  "Get-Process -Name 'cloudflared' | Stop-Process -Force;" ^
  "Start-Sleep -Milliseconds 600;" ^
  "if (-not (Test-Path 'data')) { New-Item -ItemType Directory -Path 'data' | Out-Null };" ^
  "Remove-Item -Force 'data\tunnel.log' -ErrorAction SilentlyContinue;" ^
  "Start-Process -WindowStyle Hidden -FilePath 'cmd.exe' -ArgumentList '/c "".venv\Scripts\python.exe"" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 >> data\server.log 2>&1';" ^
  "Start-Process -WindowStyle Hidden -FilePath 'cmd.exe' -ArgumentList '/c ""bin\cloudflared.exe"" tunnel --url http://127.0.0.1:8000 --no-autoupdate > data\tunnel.log 2>&1';" ^
  "$url=''; for($i=0;$i -lt 30;$i++){ Start-Sleep -Milliseconds 500; if(Test-Path 'data\tunnel.log'){ $t=Get-Content 'data\tunnel.log' -Raw; if($t -match '(https://[a-z0-9-]+\.trycloudflare\.com)'){ $url=$matches[1]; break } } };" ^
  "if($url){ " ^
  "  $chat=$url+'/chat'; $admin=$url+'/login';" ^
  "  & '.venv\Scripts\python.exe' -c ""import segno; segno.make('$chat', error='m').save('TurbuLAB_会员入口.png', scale=10, border=3, dark='#0a0c10', light='#ffffff'); segno.make('$admin', error='m').save('TurbuLAB_管理员入口.png', scale=10, border=3, dark='#0a0c10', light='#ffffff')"";" ^
  "  Write-Host '';" ^
  "  Write-Host '[已上线] 会员入口链接: ' $chat -ForegroundColor Green;" ^
  "  Write-Host '[已上线] 管理员入口链接: ' $admin -ForegroundColor Cyan;" ^
  "  Write-Host '[二维码] 已在当前文件夹生成 TurbuLAB_会员入口.png 与 TurbuLAB_管理员入口.png' -ForegroundColor Yellow;" ^
  "} else { Write-Host '[警告] 未获取到公网链接，仅本机可用 http://127.0.0.1:8000/login' -ForegroundColor Red };" ^
  "$apps=@(\"$env:ProgramFiles\Google\Chrome\Application\chrome.exe\",\"${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe\",\"$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe\",\"${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe\",\"$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe\");" ^
  "$b=$apps | Where-Object { Test-Path $_ } | Select-Object -First 1;" ^
  "if($b){ Start-Process -FilePath $b -ArgumentList '--app=http://127.0.0.1:8000/login','--window-size=1380,880' } else { Start-Process 'http://127.0.0.1:8000/login' }"

echo.
echo [4/4] 已打开管理员登录窗口（账号 在 .env 中配置的 ADMIN_USERNAME）。
echo       不用时双击「2_一键关闭客服.bat」即可彻底停止并不再回复任何消息。
echo.
pause
