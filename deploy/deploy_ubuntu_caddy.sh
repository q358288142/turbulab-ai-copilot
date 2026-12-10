#!/bin/bash
# One-click 24/7 Ubuntu 22.04 + systemd + Caddy Auto-HTTPS deployment script
# Usage:
#   1. Copy project to /opt/turbulab and create /opt/turbulab/.env from .env.example
#   2. Run: DOMAIN="your-domain-or-ip.sslip.io" bash deploy/deploy_ubuntu_caddy.sh
set -e
export DEBIAN_FRONTEND=noninteractive

DOMAIN="${DOMAIN:?Please set DOMAIN, e.g. DOMAIN=cs.example.com or DOMAIN=1-2-3-4.sslip.io}"
APP_DIR="${APP_DIR:-/opt/turbulab}"

echo "=== [1/4] Optional 1G swapfile for 1GiB RAM VPS ==="
if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1024
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "=== [2/4] Installing uv & Python 3.12 virtualenv ==="
export PATH="/root/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="/root/.local/bin:$PATH"
fi
cd "$APP_DIR"
[ -x ".venv/bin/python" ] || uv venv --python 3.12
uv pip install -r requirements.txt

echo "=== [3/4] Installing systemd service ==="
cat >/etc/systemd/system/turbulab.service <<EOF
[Unit]
Description=TurbuLAB AI Customer Support Copilot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=${APP_DIR}/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable turbulab
systemctl restart turbulab

echo "=== [4/4] Installing Caddy for automatic Let's Encrypt HTTPS ==="
if ! command -v caddy >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  apt-get update -y
  apt-get install -y caddy
fi

cat >/etc/caddy/Caddyfile <<EOF
${DOMAIN} {
    encode gzip
    reverse_proxy 127.0.0.1:8000
}
EOF

systemctl enable caddy
systemctl restart caddy
echo "Done! Visit https://${DOMAIN}/quick and https://${DOMAIN}/admin"
