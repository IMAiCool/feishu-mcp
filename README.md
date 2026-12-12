# Feishu OAuth + MCP

面向 Ubuntu Server 的飞书用户授权与 MCP 服务，使用 Docker Compose 部署。OAuth 凭证管理与 MCP 工具服务运行在两个容器中，通过私有 Docker 网络通信。支持服务器公网 IP + 端口直连，也支持 Nginx + HTTPS 域名访问；Docker 默认将后端端口绑定到 loopback，推荐经 Nginx 对外提供服务。

## 功能

### OAuth 服务（feishu-oauth，8080）

- `/authorize`：发起飞书 OAuth 授权，生成随机 state 与 PKCE S256 参数。
- `/callback`：校验 state 和浏览器 Cookie，接收授权码并兑换 user_access_token。
- 使用 Fernet 加密 Token，并存入 SQLite。
- 内部接口供 MCP 获取有效 Token、查询授权状态及刷新 Token。
- 管理接口支持查看授权状态、获取 Token、手动刷新和删除本地 Token。
- 获取 Token 时检查有效期，接近过期时自动刷新并保存轮换后的 Refresh Token。

### MCP 服务（feishu-mcp，8765）

- MCP Streamable HTTP。
- 使用独立 Bearer Token 认证。
- 不直接读取 OAuth SQLite，不持有飞书 App Secret 或 Token 加密密钥。
- 通过私有 Docker 网络调用 OAuth 服务获取有效 user_access_token。

当前提供 **19 个 MCP 工具**。其中云文档操作与本机 MCP 的工具名称、参数和行为保持一致。

#### OAuth 与 Token

| 工具 | 用途 |
|---|---|
| `feishu_auth_status` | 查看授权状态，不返回 Token 明文 |
| `refresh_feishu_token` | 手动刷新用户访问令牌 |

#### 云文档（Docx）

| 工具 | 用途 |
|---|---|
| `get_document_info` | 获取新版云文档基本信息 |
| `read_document` | 读取完整 Markdown 文档 |
| `read_document_structure` | 读取原生 XML，包含真实 Block ID |
| `create_document` | 按标题和 Markdown 创建文档 |
| `append_document` | 向指定文档追加 Markdown |
| `insert_html_block` | 在指定 Block 后插入原生 HTML5 交互块 |
| `append_markdown_to_document` | `append_document` 的兼容别名 |

云文档工具使用官方 `lark-cli`，不是用简化的 Docx REST 接口模拟本机能力：

- `read_document` 使用 `docs +fetch --doc-format=markdown --detail=full`。
- `read_document_structure` 使用 `docs +fetch --doc-format=xml --detail=with-ids`，返回可用于精确定位的真实 Block ID。
- `create_document` 使用 `docs +create`，创建时直接写入 Markdown。
- `append_document` 使用 `docs +update --command=append`。
- `insert_html_block` 使用 `docs +update --command=block_insert_after` 和原生 `<html5-block path="@./widget.html"/>`，把 HTML 文件作为附件放入隔离的临时工作目录后执行。

在线 MCP 不单独保存第二份用户登录态。每次 CLI 调用前，先从 OAuth 服务取得当前有效的 `user_access_token`，再通过官方 CLI 的环境凭证提供器以用户身份执行；不会把 Token 写入 CLI 配置文件或临时文件。

写工具由 `MCP_ENABLE_WRITES=1` 控制。HTML5 插入只接受完整 HTML 文档、纯 `.html` 文件名和真实 Block ID；HTML 最大 450,000 UTF-8 字节，不接受任意路径、原始 XML 或 URL。Markdown 写入仅允许纯文本，不接受 HTML/XML、图片和本地文件引用。所有写操作均不自动重试；超时后必须先读取文档确认状态。

### HTML5 Block 插入流程

先读取结构并从返回的 XML 中找到目标段落的真实 Block ID。确认插入位置后，再调用写工具：

```json
{
  "document_token": "飞书文档 token",
  "after_block_id": "目标 Block ID",
  "filename": "widget.html",
  "html_content": "<!doctype html><html><head><meta charset=\"utf-8\"></head><body><h1>交互组件</h1><button onclick=\"document.body.insertAdjacentHTML('beforeend','<p>已点击</p>')\">点击</button></body></html>"
}
```

`insert_html_block` 会在隔离的临时目录中创建该 HTML 文件，再调用官方 CLI 的原生 XML 插入命令。它只接受文件名，不接受用户指定路径；返回 SHA-256 和插入结果。写入超时后先重新调用 `read_document_structure` 检查文档，不要直接重复插入。 HTML 内容不会经过浏览器级安全沙箱审计；只向自己有权编辑的文档插入可信 HTML，不要在 HTML 中嵌入凭据或敏感 Token。

#### Wiki 知识库

| 工具 | 用途 |
|---|---|
| `list_wiki_spaces` | 列出当前用户可访问的知识空间 |
| `get_wiki_node` | 通过 Wiki node_token 解析真实 obj_token、obj_type |
| `list_wiki_nodes` | 分页列出知识空间或父节点下的子节点 |
| `read_wiki_document` | 自动解析 Wiki 节点并读取新版 Docx 正文 |

Wiki 链接中的 token 是 `node_token`，不是底层文档 token。读取流程先调用 Wiki「获取节点信息」接口，取得 `obj_token` 和 `obj_type`，再按实际资源类型调用对应 API。当前 `read_wiki_document` 支持新版 Docx；旧版未升级文档、电子表格、文件夹和附件会返回节点元信息及明确提示，不会把 Wiki node_token 错当成 document_id。

#### 多维表格（Bitable）

| 工具 | 用途 |
|---|---|
| `list_bitable_tables` | 列出 Base 中的数据表 |
| `list_bitable_fields` | 列出数据表字段 |
| `list_bitable_records` | 分页读取记录，支持 filter 和 view_id |
| `create_bitable_record` | 创建记录，支持 UUIDv4 client_token |
| `update_bitable_record` | 更新指定记录字段 |
| `delete_bitable_record` | 删除指定记录 |

Bitable 的 `app_token` 可以来自 Base 链接，也可以来自 Wiki 节点解析结果中的 `obj_token`。写入操作不会自动重试；创建记录时可传入 UUIDv4 `client_token`，超时后先确认记录状态，再决定是否使用同一 token 重试。

## 架构

推荐通过已有 Nginx 和 TLS 证书统一对外提供 HTTPS。Docker 默认只在服务器本机发布 8080、8765，避免绕过 Nginx 直接暴露后端端口。

```text
浏览器 / MCP 客户端
        |
        | HTTPS :443
        v
       Nginx
        |
        +-- /authorize、/callback --> 127.0.0.1:8080 --> feishu-oauth
        |
        +-- /mcp/ -----------------> 127.0.0.1:8765 --> feishu-mcp
                                                           |
                                                           | Docker 私有网络
                                                           v
                                                      feishu-oauth
                                                           |
                                                           v
                                                      Feishu OpenAPI
```

默认 Docker 端口映射为 `127.0.0.1:8080:8080` 和 `127.0.0.1:8765:8765`。如果不使用 Nginx、需要直接通过公网 IP + 端口访问，必须自行将 Compose 映射改为 `8080:8080`、`8765:8765`，并同步修改 OAuth 回调地址及云安全组规则；不建议在生产环境使用未加密的 HTTP。

## 前置条件

- Ubuntu Server，已安装 Docker Engine 和 Docker Compose v2。
- 一台具有公网 IPv4 地址的服务器。
- 云服务器安全组及系统防火墙允许所需端口。
- 已在飞书开放平台创建应用，取得 App ID 和 App Secret。
- 在飞书开放平台应用的安全设置中添加完全一致的重定向 URL。默认格式为：

```text
http://<服务器公网IP>:8080/callback
```

将占位符替换为真实公网 IPv4，例如 `http://203.0.113.10:8080/callback`。飞书安全设置中的重定向 URL 必须与 `.env` 中的 `FEISHU_REDIRECT_URI` 完全一致（协议、IP、端口、路径均一致）。

> **传输安全提醒：** 默认 IP + 端口模式使用 HTTP，不加密浏览器到服务器之间的流量。它适合受控测试环境；在公共网络或生产环境中，建议使用带有效 TLS 证书的 HTTPS 反向代理，并把重定向 URL 改为对应的 `https://IP:端口/callback`。飞书只接受在应用安全设置中登记的回调地址。官方开发者文章提供了 `http://YOUR_IP:YOUR_PORT/auth` 形式的 IP + 端口重定向地址示例，详见[飞书网页应用登录实战指南](https://open.feishu.cn/community/articles/7317091221654224898)。

- 在应用权限管理中申请并启用用户身份权限：`offline_access`、`docx:document`、`docx:document.block:convert`、`wiki:wiki.readonly`、`bitable:app`。其中 Wiki 只读权限用于查询知识空间、解析节点和读取 Wiki 文档；Bitable 完整权限用于读取及创建、更新、删除记录。文档 XML/HTML5 编辑通过官方 lark-cli 使用当前用户令牌执行。权限变更后按飞书要求发布应用，并重新执行 OAuth 授权。具体权限以飞书开放平台当前权限清单为准。

## 部署

### 1. 下载项目

```bash
sudo mkdir -p /opt/feishu-mcp-stack
sudo chown "$USER":"$USER" /opt/feishu-mcp-stack
cd /opt/feishu-mcp-stack
git clone https://github.com/IMAiCool/feishu-mcp.git .
```

### 2. 初始化环境变量

仓库中的 `.env` 是**仅含说明注释的模板文件**，不包含真实凭证。运行初始化脚本后，脚本会用本机生成的私密配置替换该模板：

```bash
chmod +x scripts/init-env.sh
./scripts/init-env.sh
```

脚本会要求输入：

1. 飞书 App ID。
2. 飞书 App Secret。
3. 服务器公网 IPv4。

脚本默认生成 `http://<服务器公网IP>:8080/callback` 作为 OAuth 回调地址，并生成以下独立密钥：

- `TOKEN_ENCRYPTION_KEY`：Fernet 数据加密密钥。
- `ADMIN_TOKEN`：OAuth 管理接口密钥。
- `INTERNAL_API_TOKEN`：OAuth 与 MCP 容器之间的内部认证密钥。
- `MCP_ACCESS_TOKEN`：MCP 客户端连接密钥。

检查配置：

```bash
chmod 600 .env
nano .env
```

确认 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 和 `FEISHU_REDIRECT_URI` 正确。初始化脚本会在 Git 工作区中将本地 `.env` 标记为 skip-worktree，降低误提交真实密钥的风险。**不要把生成后的真实 `.env` 上传到 GitHub。**

**重要：** `TOKEN_ENCRYPTION_KEY` 必须妥善备份。SQLite 中的令牌由该密钥加密；丢失或更换后，旧令牌无法解密。已有部署迁移时，必须保留旧数据库对应的原加密密钥。

### 3. 配置飞书重定向 URL

复制初始化脚本生成的 `FEISHU_REDIRECT_URI` 值，在飞书开放平台对应应用的「开发配置 → 安全设置 → 重定向 URL」中添加同一个地址，并保存、发布应用。

默认地址形式：

```text
http://<服务器公网IP>:8080/callback
```

### 4. 初始化数据目录并验证

```bash
mkdir -p data
sudo chown -R 10001:10001 data
sudo chmod 700 data
chmod +x scripts/validate.sh
./scripts/validate.sh
```

### 5. 配置云服务器安全组

使用 Nginx + HTTPS（推荐）时，公网只需开放：

| 端口 | 协议 | 用途 |
|---|---|---|
| 80 | TCP | HTTP 跳转 HTTPS、Certbot 验证 |
| 443 | TCP | OAuth 和 MCP HTTPS 入口 |

不要将 8080、8765 或数据库端口开放到公网。Nginx 在服务器本机通过 loopback 访问 Docker 后端。

如果明确选择直接 IP + 端口模式，才需要开放 TCP 8080、8765，并将 Compose 端口映射改为公网绑定；该模式使用 HTTP 明文传输，不建议用于生产环境。

### 6. 构建并启动

Docker 构建分为两个阶段：先通过官方 npm 安装包下载并校验 `lark-cli` 原生二进制，再构建 Python MCP/OAuth 服务镜像。运行时不需要 Node.js，也不需要在容器中单独登录 lark-cli；MCP 会按请求从 OAuth 服务取得当前用户令牌。

```bash
docker compose build
docker compose up -d
docker compose ps
```

写工具默认启用（`MCP_ENABLE_WRITES=1`）。如需只开放读取工具，可在服务器私有 `.env` 中设置 `MCP_ENABLE_WRITES=0`，然后重新创建 MCP 容器：

```bash
docker compose up -d --force-recreate feishu-mcp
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

## 发起飞书授权

使用 Nginx + HTTPS 时，在浏览器打开：

```text
https://example.com/authorize
```

将 `example.com` 替换为实际域名，并确保 `.env` 中的 `FEISHU_REDIRECT_URI` 与飞书开放平台登记的回调地址完全一致。只有选择直接 IP + 端口模式时，才使用 `http://<服务器公网IP>:8080/authorize`。

用户确认授权后，服务校验 state 与 Cookie，使用 PKCE verifier 兑换授权码，并加密保存访问令牌。若提示权限不足，检查权限是否已申请、启用并发布，然后重新授权。

## MCP 客户端连接

- Transport：**Streamable HTTP**
- 推荐 URL：`https://example.com/mcp/`
- Header：`Authorization: Bearer <MCP_ACCESS_TOKEN>`

如果不使用 Nginx，且已将 Docker 端口改为公网绑定，直连地址才是 `http://<服务器公网IP>:8765/mcp/`。

查看 MCP 密钥（仅在服务器本机执行）：

```bash
grep '^MCP_ACCESS_TOKEN=' .env
```

示例配置：

```json
{
  "mcpServers": {
    "feishu": {
      "url": "https://example.com/mcp/",
      "headers": {
        "Authorization": "Bearer <MCP_ACCESS_TOKEN>"
      }
    }
  }
}
```

将 `example.com` 替换为实际域名，将 Token 占位符替换为 `.env` 中的真实密钥。不同 MCP 客户端的配置格式可能略有差异，但连接地址、Streamable HTTP 和 Bearer Header 保持一致。

> 某些托管型 MCP 客户端只允许 HTTPS 连接。如果客户端拒绝 HTTP，请配置支持 IP 证书的 TLS 反向代理，使用 `https://<服务器公网IP>:<TLS端口>/mcp/`，并将 OAuth 回调地址同步改为 HTTPS。不要为了绕过客户端限制而关闭 TLS 校验。

### MCP 初始化测试

在服务器项目目录：

```bash
set -a
. ./.env
set +a

curl -i -X POST \
  http://127.0.0.1:8765/mcp/ \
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

## Nginx + example.com 域名 HTTPS 反向代理

推荐使用此方式对外提供服务。Docker 后端端口默认只绑定服务器本机，Nginx 负责 TLS 终止和路径反向代理。使用 `nginx/example.com.conf`。

1. 将 `example.com` 的 DNS A 记录指向服务器公网 IP。
2. 在云服务器安全组放行 TCP 80、443。
3. 先为域名申请 Let's Encrypt 证书：

```bash
sudo certbot --nginx -d example.com
```

4. 安装 Nginx 配置：

```bash
sudo cp nginx/example.com.conf /etc/nginx/sites-available/example.com
sudo ln -sfn /etc/nginx/sites-available/example.com /etc/nginx/sites-enabled/example.com
sudo nginx -t
sudo systemctl reload nginx
```

5. 在服务器私有 `.env` 中将回调地址改为：

```ini
FEISHU_REDIRECT_URI=https://example.com/callback
```

6. 在飞书开放平台安全设置中添加完全一致的 `https://example.com/callback`，保存并发布应用。
7. 重建 OAuth 容器以加载新环境变量：

```bash
docker compose up -d --force-recreate feishu-oauth
```

8. MCP 客户端改用：

```text
https://example.com/mcp/
```

将配置中的 `example.com` 替换为自己的真实域名。启用 Nginx 反向代理后，建议在云服务器安全组中关闭 8080、8765 的公网访问，只保留 80、443；Nginx 在服务器本机通过 127.0.0.1 访问 Docker 服务。

## Wiki 与 Bitable 使用示例

### 读取 Wiki 链接

对于类似 `https://example.feishu.cn/wiki/<node_token>` 的链接，将最后一段 token 传给 `read_wiki_document`：

```json
{
  "node_token": "Wiki 链接中的 node_token"
}
```

如果需要先检查节点类型和底层资源 token，调用 `get_wiki_node`。如果需要浏览知识库目录，先调用 `list_wiki_spaces` 获取 `space_id`，再调用 `list_wiki_nodes`，并通过返回的 `page_token` 继续分页。

### 读取 Bitable

从多维表格 URL 中取得 `app_token`，先列出数据表，再读取字段和记录：

```json
{
  "app_token": "Base 的 app_token",
  "page_size": 100
}
```

调用 `list_bitable_tables` 后，使用返回的 `table_id` 调用 `list_bitable_fields` 或 `list_bitable_records`。

### 写入 Bitable

创建记录示例：

```json
{
  "app_token": "Base 的 app_token",
  "table_id": "数据表 table_id",
  "fields": {
    "名称": "测试记录",
    "数量": 3
  }
}
```

字段名称和字段值必须符合目标表的字段定义。更新或删除记录前，先读取记录并确认 `record_id`。删除操作不可逆。

## 当前限制与安全说明

- 本项目操作飞书新版云文档（Docx API），不等同于旧版 Doc API。
- 默认 IP + 端口模式为 HTTP 明文传输；生产环境建议使用 TLS。
- Markdown 图片素材上传未实现；含图片 Markdown 会返回明确错误。
- HTML5 Block 插入已通过官方 `lark-cli` 实现；不对任意 HTML 做浏览器级安全审计，只应向有编辑权限的文档写入可信 HTML。
- Markdown 写入是非幂等操作。发生超时后先读取文档确认是否已写入，再决定是否重试；如重试，复用相同 `client_token`。
- Refresh Token 可能轮换，刷新成功后必须保存最新返回值；不要运行多个 OAuth 服务副本并发刷新同一个用户令牌。
- MCP Bearer Token、OAuth 管理密钥、内部服务密钥、飞书 user_access_token 是不同用途的凭证，不要混用。
- 管理与内部接口有 Bearer Token 保护；仍建议限制管理端口的网络来源，并避免在不可信网络上传输凭证。

## 官方资料

- [飞书获取访问凭证](https://open.feishu.cn/document/server-docs/api-call-guide/calling-process/get-access-token)
- [飞书 OAuth 与访问凭证](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token)
- [飞书网页应用登录实战指南（IP + 端口回调示例）](https://open.feishu.cn/community/articles/7317091221654224898)
- [飞书云文档 API](https://open.feishu.cn/document/ukTMukTMukTM/uUDN04SN0QjL1QDN/docs)
- [Lark/Feishu 官方 CLI（lark-cli）](https://github.com/larksuite/cli)
- [飞书 Wiki API 概述与节点接口](https://open.feishu.cn/document/server-docs/docs/wiki-v2/wiki-overview)
- [飞书 Bitable 创建记录 API](https://open.feishu.cn/document/server-docs/docs/bitable-v1/app-table-record/create)
- [飞书 Bitable API 使用教程](https://open.feishu.cn/document/agile-project-cycle-management-based-on-bitable/introduction)
- [飞书 API 权限申请说明](https://open.feishu.cn/document/server-docs/application-scope/introduction)
- [FastMCP HTTP 部署](https://gofastmcp.com/deployment/http)
