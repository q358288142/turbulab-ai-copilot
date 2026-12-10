#!/bin/bash
set -e
cd "$(dirname "$0")"

echo "========================================================"
echo "  TurbuLAB 湍流助理 · macOS 便携启动器"
echo "  启动即开启自动回复，关闭服务则不回复任何消息"
echo "========================================================"

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# 1. 自动准备 Python 3.12 虚拟环境（无需手动装 Python）
if [ ! -x ".venv/bin/python" ]; then
  echo "[1/4] 首次在这台 Mac 运行，自动安装 uv 与 Python 3.12 环境..."
  if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  uv venv --python 3.12
  uv pip install -r requirements.txt segno
fi

# 2. 自动准备 macOS 版 cloudflared（免装 Homebrew，自动适配 M 芯片/Intel）
CF_BIN=""
if [ -x "./bin/cloudflared" ]; then
  CF_BIN="./bin/cloudflared"
elif command -v cloudflared >/dev/null 2>&1; then
  CF_BIN="$(command -v cloudflared)"
else
  echo "[2/4] 首次运行，正在自动下载 macOS 公网隧道组件..."
  mkdir -p bin
  ARCH="$(uname -m)"
  if [ "$ARCH" = "arm64" ]; then
    CF_URL="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-arm64.tgz"
  else
    CF_URL="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-amd64.tgz"
  fi
  if curl -fLsS "$CF_URL" -o bin/cloudflared.tgz; then
    tar -xzf bin/cloudflared.tgz -C bin
    rm -f bin/cloudflared.tgz
    chmod +x bin/cloudflared
    xattr -dr com.apple.quarantine bin/cloudflared >/dev/null 2>&1 || true
    CF_BIN="./bin/cloudflared"
  else
    echo "[提示] 自动下载 cloudflared 失败，请检查网络代理后重试（仍可本地打开后台）。"
  fi
fi

# 3. 清理旧进程并启动服务
pkill -f "uvicorn app.main:app" >/dev/null 2>&1 || true
pkill -f "cloudflared tunnel" >/dev/null 2>&1 || true
sleep 0.5
mkdir -p data
rm -f data/tunnel.log

echo "[3/4] 启动 AI 客服服务 (Gemini 4 Neon Medium) 与公网隧道..."
nohup .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 >> data/server.log 2>&1 &

if [ -n "$CF_BIN" ]; then
  nohup "$CF_BIN" tunnel --url http://127.0.0.1:8000 --no-autoupdate > data/tunnel.log 2>&1 &
  URL=""
  for i in $(seq 1 30); do
    sleep 0.5
    URL=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' data/tunnel.log 2>/dev/null | tail -n 1 || true)
    if [ -n "$URL" ]; then break; fi
  done
  if [ -n "$URL" ]; then
    .venv/bin/python -c "import segno; segno.make('${URL}/chat', error='m').save('TurbuLAB_会员入口.png', scale=10, border=3, dark='#0a0c10', light='#ffffff'); segno.make('${URL}/login', error='m').save('TurbuLAB_管理员入口.png', scale=10, border=3, dark='#0a0c10', light='#ffffff')"
    echo ""
    echo "[已上线] 会员入口: ${URL}/chat"
    echo "[已上线] 管理员入口: ${URL}/login"
    echo "[二维码] 已在当前文件夹生成 TurbuLAB_会员入口.png 与 TurbuLAB_管理员入口.png"
  else
    echo "[提示] 暂未获取到公网地址，请检查网络代理，或先用本机地址打开。"
  fi
fi

sleep 1
open "http://127.0.0.1:8000/login"
echo ""
echo "[4/4] 已打开管理员登录页（账号 在 .env 中配置的 ADMIN_USERNAME）。"
echo "      不用时双击「Mac一键关闭客服.command」即可彻底停止并不再回复消息。"
