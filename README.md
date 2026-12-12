# Feishu OAuth + MCP

面向 Ubuntu Server 的飞书用户授权与 MCP 服务，使用 Docker Compose 部署。项目将 OAuth 凭证管理与 MCP 工具服务拆分为两个容器，通过私有 Docker 网络通信。

## 功能

### OAuth 服务（feishu-oauth，8080）

- `/authorize`：发起飞书 OAuth 授权，生成随机 state 与 PKCE S256 参数。
- `/callback`：校验 state 和浏览器 Cookie，接收授权码并兑换 user_access_token。
- 使用 Fernet 加密 Token，并存入 SQLite。
- 内部接口供 MCP 获取有效 Token、查询授权状态及刷新 Token。
- 本机管理接口支持查看状态、手动刷新和删除本地 Token。
- 获取 Token 时检查有效期，接近过期时自动刷新并保存轮换后的 Refresh Token。

### MCP 服务（feishu-mcp，8765）

- MCP Streamable HTTP。
- 使用独立的 Bearer Token 认证。
- 不直接读取 OAuth SQLite，不持有飞书 App Secret 或 Token 加密密钥。
- 通过私有 Docker 网络调用 OAuth 服务获取有效 user_access_token。

当前提供的 MCP 工具：

| 工具 | 用途 |
|---|---|
| `feishu_auth_status` | 查看授权状态，不返回 Token 明文 |
| `refresh_feishu_token` | 手动刷新用户访问令牌 |
| `get_document_info` | 获取新版云文档基本信息 |
| `read_document` | 读取文档纯文本 |
| `read_document_structure` | 分页读取文档 Block 结构 |
| `create_document` | 创建新版云文档 |
| `append_markdown_to_document` | Markdown 转原生 Block 并追加到文档 |

Markdown 图片素材上传和 HTML5 Block 插入尚未实现；含图片的 Markdown 会明确拒绝。

## 架构

```text
Browser
  |
  | HTTPS :443
  v
Nginx
  |-- /authorize, /callback --> 127.0.0.1:8080 --> feishu-oauth
  |
  `-- /mcp/ ----------------> 127.0.0.1:8765 --> feishu-mcp
                                                     |
                                                     | private Docker network
                                                     v
                                               feishu-oauth
                                                     |
                                                     v
                                                Feishu OpenAPI
```

主机只绑定 `127.0.0.1:8080` 和 `127.0.0.1:8765`。不要在云服务器安全组中开放 8080/8765；公网只需开放 TCP 80/443。

## 前置条件

- Ubuntu Server，已安装 Docker Engine 和 Docker Compose v2。
- 域名 `feishu.imaicool.com` 的 A 记录指向服务器公网 IP。
- 阿里云安全组放行 TCP 80、443。
- Nginx 已安装，Certbot 已为域名申请证书。
- 已在飞书开放平台创建应用，取得 App ID 和 App Secret。
- 在飞书开放平台安全设置中添加完全一致的重定向 URL：

```text
https://feishu.imaicool.com/callback
```

- 在应用权限管理中申请并启用实际需要的用户及云文档权限，例如 `offline_access`、`docx:document`、`docx:document.block:convert`。权限变更后按飞书要求发布应用，再重新授权。具体权限以飞书开放平台当前权限清单为准。

## 部署

### 1. 下载项目

```bash
sudo mkdir -p /opt/feishu-mcp-stack
sudo chown "$USER":"$USER" /opt/feishu-mcp-stack
cd /opt/feishu-mcp-stack
git clone https://github.com/IMAiCool/feishu-mcp.git .
```

### 2. 生成环境变量

```bash
chmod +x scripts/init-env.sh
./scripts/init-env.sh
```

脚本会提示输入 App ID 和 App Secret，并生成独立密钥：

- `TOKEN_ENCRYPTION_KEY`：Fernet 数据加密密钥。
- `ADMIN_TOKEN`：本机 OAuth 管理接口密钥。
- `INTERNAL_API_TOKEN`：OAuth 与 MCP 容器之间的内部认证密钥。
- `MCP_ACCESS_TOKEN`：MCP 客户端连接密钥。

检查配置：

```bash
chmod 600 .env
nano .env
```

确认 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_REDIRECT_URI` 正确。不要将 `.env` 上传到 GitHub。

**重要：** `TOKEN_ENCRYPTION_KEY` 必须妥善备份。SQLite 中的令牌由该密钥加密；丢失或更换后，旧令牌无法解密。已有部署迁移时，必须保留旧数据库对应的原加密密钥。

### 3. 初始化数据目录并验证

```bash
mkdir -p data
sudo chown -R 10001:10001 data
sudo chmod 700 data
chmod +x scripts/validate.sh
./scripts/validate.sh
```

### 4. 构建并启动

```bash
docker compose build
docker compose up -d
docker compose ps
```

查看日志：

```bash
docker compose logs --tail=100 feishu-oauth
docker compose logs --tail=100 feishu-mcp
```

本机健康检查：

```bash
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8765/health
```

## Nginx 与 HTTPS

示例配置位于 `nginx/feishu.imaicool.com.conf`。确认 Certbot 证书已存在后，可安装配置：

```bash
sudo cp nginx/feishu.imaicool.com.conf /etc/nginx/sites-available/feishu.imaicool.com
sudo ln -sfn /etc/nginx/sites-available/feishu.imaicool.com /etc/nginx/sites-enabled/feishu.imaicool.com
sudo nginx -t
sudo systemctl reload nginx
```

如果服务器已有同域名 Nginx `server` 块，不要再创建重复的 `server_name`；应将示例中的 `/authorize`、`/callback`、`/mcp/` location 合并进现有 HTTPS server 块。回调和 MCP location 关闭 Nginx access log，避免把授权码写入常规访问日志。

## 发起飞书授权

在浏览器打开：

```text
https://feishu.imaicool.com/authorize
```

用户确认授权后，服务校验 state 与 Cookie，使用 PKCE verifier 兑换授权码，并加密保存访问令牌。若提示权限不足，检查权限是否已申请、启用并发布，然后重新授权。

## MCP 客户端连接

- Transport：**Streamable HTTP**
- URL：`https://feishu.imaicool.com/mcp/`
- Header：`Authorization: Bearer <MCP_ACCESS_TOKEN>`

查看 MCP 密钥（仅在服务器本机执行）：

```bash
grep '^MCP_ACCESS_TOKEN=' .env
```

示例配置：

```json
{
  "mcpServers": {
    "feishu": {
      "url": "https://feishu.imaicool.com/mcp/",
      "headers": {
        "Authorization": "Bearer <MCP_ACCESS_TOKEN>"
      }
    }
  }
}
```

将占位符替换为 `.env` 中的真实密钥。不同 MCP 客户端的配置格式可能略有差异，但连接地址、Streamable HTTP 和 Bearer Header 保持一致。不要把 MCP 密钥或飞书令牌提交到仓库。

### MCP 初始化测试

在服务器项目目录：

```bash
set -a
. ./.env
set +a

curl -i -X POST \
  https://feishu.imaicool.com/mcp/ \
  -H "Authorization: Bearer $MCP_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
      "protocolVersion": "2025-03-26",
      "capabilities": {},
      "clientInfo": {
        "name": "feishu-mcp-smoke-test",
        "version": "1.0"
      }
    }
  }'
```

成功时应返回 MCP initialize 响应。之后客户端会完成 initialized 通知，并通过 `tools/list` 获取工具清单。

## OAuth 管理接口

在服务器项目目录加载环境变量：

```bash
set -a
. ./.env
set +a
```

查看授权状态：

```bash
curl -sS -H "Authorization: Bearer $ADMIN_TOKEN" \
  http://127.0.0.1:8080/admin/status
```

手动刷新：

```bash
curl -sS -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  http://127.0.0.1:8080/admin/refresh
```

删除本地令牌：

```bash
curl -sS -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" \
  http://127.0.0.1:8080/admin/token
```

删除操作只清除本地凭证，不会撤销飞书侧授权。MCP 正常调用时会通过内部接口自动获取有效 access token。

## 常用 Docker 命令

```bash
docker compose ps
docker compose logs -f feishu-oauth
docker compose logs -f feishu-mcp
docker compose restart
docker compose up -d --build
docker compose down
docker stats
```

`docker compose down` 不会删除项目目录下的 SQLite 数据。请定期备份 `data/` 和 `.env` 中的 `TOKEN_ENCRYPTION_KEY`。

## 备份

```bash
tar --exclude='./data/*.sqlite3-shm' \
    -czf feishu-mcp-backup-$(date +%Y%m%d).tar.gz \
    .env data
chmod 600 feishu-mcp-backup-*.tar.gz
```

备份包含敏感凭证，必须存放在受控位置。

## 当前限制与安全说明

- 本项目操作飞书新版云文档（Docx API），不等同于旧版 Doc API。
- Markdown 图片素材上传未实现；含图片 Markdown 会返回明确错误。
- HTML5 Block 插入未实现。
- Markdown 写入是非幂等操作。发生超时后先读取文档确认是否已写入，再决定是否重试；如重试，复用相同 `client_token`。
- Refresh Token 可能轮换，刷新成功后必须保存最新返回值；不要运行多个 OAuth 服务副本并发刷新同一个用户令牌。
- MCP Bearer Token、OAuth 管理密钥、内部服务密钥、飞书 user_access_token 是不同用途的凭证，不要混用。
- 管理与内部接口不应通过 Nginx 对公网开放。

## 官方资料

- [飞书获取访问凭证](https://open.feishu.cn/document/server-docs/api-call-guide/calling-process/get-access-token)
- [飞书 OAuth 与访问凭证](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token)
- [飞书云文档 API](https://open.feishu.cn/document/ukTMukTMukTM/uUDN04SN0QjL1QDN/docs)
- [FastMCP HTTP 部署](https://gofastmcp.com/deployment/http)
