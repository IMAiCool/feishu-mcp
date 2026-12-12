#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

if [[ -e .env ]]; then
  echo ".env already exists; refusing to overwrite it."
  exit 1
fi

if ! command -v openssl >/dev/null 2>&1; then
  echo "openssl is required."
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required to generate a Fernet key."
  exit 1
fi

read -r -p "Feishu App ID: " FEISHU_APP_ID
read -r -s -p "Feishu App Secret: " FEISHU_APP_SECRET
echo

if [[ -z "$FEISHU_APP_ID" || -z "$FEISHU_APP_SECRET" ]]; then
  echo "App ID and App Secret are required."
  exit 1
fi

TOKEN_ENCRYPTION_KEY="$(python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
ADMIN_TOKEN="$(openssl rand -hex 32)"
INTERNAL_API_TOKEN="$(openssl rand -hex 32)"
MCP_ACCESS_TOKEN="$(openssl rand -hex 32)"

umask 077
cat > .env <<EOF
FEISHU_APP_ID=${FEISHU_APP_ID}
FEISHU_APP_SECRET=${FEISHU_APP_SECRET}
FEISHU_REDIRECT_URI=https://feishu.imaicool.com/callback
FEISHU_SCOPES=offline_access docx:document docx:document.block:convert
TOKEN_ENCRYPTION_KEY=${TOKEN_ENCRYPTION_KEY}
ADMIN_TOKEN=${ADMIN_TOKEN}
INTERNAL_API_TOKEN=${INTERNAL_API_TOKEN}
MCP_ACCESS_TOKEN=${MCP_ACCESS_TOKEN}
STATE_TTL_SECONDS=600
OAUTH_DB_PATH=/data/oauth.sqlite3
EOF

mkdir -p data
chmod 700 data
chmod 600 .env

echo
echo ".env created with private permissions."
echo "Keep .env and data/ private. Back up TOKEN_ENCRYPTION_KEY securely."
echo "Do not regenerate TOKEN_ENCRYPTION_KEY after tokens have been stored."
