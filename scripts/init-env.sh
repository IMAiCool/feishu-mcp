#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

if [[ -e .env ]] && ! grep -q '^# PROJECT_ENV_TEMPLATE_ONLY=1$' .env; then
  echo ".env already contains a runtime configuration; refusing to overwrite it."
  echo "Back it up before replacing it, or edit it manually."
  exit 1
fi

if ! command -v openssl >/dev/null 2>&1; then
  echo "openssl is required."
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required to validate the IP and generate a Fernet key."
  exit 1
fi

read -r -p "Feishu App ID: " FEISHU_APP_ID
read -r -s -p "Feishu App Secret: " FEISHU_APP_SECRET
echo
read -r -p "Server public IPv4 address: " SERVER_PUBLIC_IP

if [[ -z "$FEISHU_APP_ID" || -z "$FEISHU_APP_SECRET" ]]; then
  echo "App ID and App Secret are required."
  exit 1
fi

if ! python3 - "$SERVER_PUBLIC_IP" <<'PY'
import ipaddress
import sys

try:
    address = ipaddress.ip_address(sys.argv[1])
except ValueError:
    print("Invalid IP address. Enter the server's public IPv4 address.")
    raise SystemExit(1)

if address.version != 4:
    print("Only IPv4 is supported by this setup script.")
    raise SystemExit(1)
PY
then
  exit 1
fi

FEISHU_REDIRECT_URI="http://${SERVER_PUBLIC_IP}:8080/callback"
TOKEN_ENCRYPTION_KEY="$(python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
ADMIN_TOKEN="$(openssl rand -hex 32)"
INTERNAL_API_TOKEN="$(openssl rand -hex 32)"
MCP_ACCESS_TOKEN="$(openssl rand -hex 32)"

umask 077
cat > .env <<EOF
FEISHU_APP_ID=${FEISHU_APP_ID}
FEISHU_APP_SECRET=${FEISHU_APP_SECRET}
FEISHU_REDIRECT_URI=${FEISHU_REDIRECT_URI}
FEISHU_SCOPES="offline_access docx:document docx:document.block:convert wiki:wiki.readonly bitable:app"
TOKEN_ENCRYPTION_KEY=${TOKEN_ENCRYPTION_KEY}
ADMIN_TOKEN=${ADMIN_TOKEN}
INTERNAL_API_TOKEN=${INTERNAL_API_TOKEN}
MCP_ACCESS_TOKEN=${MCP_ACCESS_TOKEN}
MCP_ENABLE_WRITES=1
STATE_TTL_SECONDS=600
OAUTH_DB_PATH=/data/oauth.sqlite3
EOF

mkdir -p data
chmod 700 data
chmod 600 .env

# The repository contains a comments-only .env template. After replacing it
# locally with secrets, hide its working-tree changes from accidental commits.
if git rev-parse --is-inside-work-tree >/dev/null 2>&1   && git ls-files --error-unmatch .env >/dev/null 2>&1; then
  git update-index --skip-worktree .env
fi

echo
echo ".env created with private permissions."
echo "OAuth authorize URL: http://${SERVER_PUBLIC_IP}:8080/authorize"
echo "OAuth redirect URL:  ${FEISHU_REDIRECT_URI}"
echo "MCP endpoint:        http://${SERVER_PUBLIC_IP}:8765/mcp/"
echo
echo "Register the exact redirect URL above in Feishu Open Platform."
echo "Keep .env and data/ private. Back up TOKEN_ENCRYPTION_KEY securely."
echo "Do not regenerate TOKEN_ENCRYPTION_KEY after tokens have been stored."
echo "Default IP:port access uses plain HTTP; use TLS for production."
