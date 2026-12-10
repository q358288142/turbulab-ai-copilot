#!/bin/bash
cd "$(dirname "$0")"
pkill -f "uvicorn app.main:app" >/dev/null 2>&1 || true
pkill -f "cloudflared tunnel" >/dev/null 2>&1 || true
echo "========================================================"
echo "  [已关闭] TurbuLAB AI 客服与公网隧道已彻底停止"
echo "  关闭状态下不会自动回复任何消息"
echo "========================================================"
