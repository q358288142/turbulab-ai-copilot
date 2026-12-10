@echo off
chcp 65001 >nul
title 关闭 TurbuLAB 湍流客服
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='SilentlyContinue';" ^
  "Stop-ScheduledTask -TaskName 'TurbuLAB-WeCom-AIAgent';" ^
  "Stop-ScheduledTask -TaskName 'TurbuLAB-WeCom-Tunnel';" ^
  "$existing = Get-NetTCPConnection -LocalPort 8000 -State Listen; if ($existing) { $existing | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force } };" ^
  "Get-Process -Name 'cloudflared' | Stop-Process -Force;" ^
  "Write-Host '[已彻底关闭] TurbuLAB 客服服务与公网隧道均已停止，现在不会回复任何消息。' -ForegroundColor Yellow"
echo.
pause
