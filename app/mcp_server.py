from __future__ import annotations

import os
import re
import secrets
import uuid
from typing import Any
from urllib.parse import urljoin

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastmcp import FastMCP


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

OAUTH_BASE_URL = os.getenv(
    "OAUTH_BASE_URL",
    "http://feishu-oauth:8080",
).rstrip("/")
OAUTH_INTERNAL_TOKEN = os.getenv("OAUTH_INTERNAL_TOKEN", "")
MCP_ACCESS_TOKEN = os.getenv("MCP_ACCESS_TOKEN", "")

if len(OAUTH_INTERNAL_TOKEN) < 32:
    raise RuntimeError("OAUTH_INTERNAL_TOKEN must contain at least 32 characters")
if len(MCP_ACCESS_TOKEN) < 32:
    raise RuntimeError("MCP_ACCESS_TOKEN must contain at least 32 characters")

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
RESOURCE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{5,120}$")
DOCUMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,120}$")

mcp = FastMCP("Feishu Workspace")


# ---------------------------------------------------------------------------
# OAuth service communication
# ---------------------------------------------------------------------------

async def oauth_request(method: str, path: str) -> dict[str, Any]:
    url = urljoin(OAUTH_BASE_URL + "/", path.lstrip("/"))
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                url,
                headers={
                    "Authorization": f"Bearer {OAUTH_INTERNAL_TOKEN}",
                    "Accept": "application/json",
                },
            )
            payload = response.json()
    except (httpx.RequestError, ValueError):
        raise RuntimeError("OAuth service is unavailable or returned invalid JSON") from None

    if not response.is_success:
        detail = payload.get("detail", "OAuth service request failed") if isinstance(payload, dict) else "OAuth service request failed"
        raise RuntimeError(f"OAuth service HTTP {response.status_code}: {str(detail)[:200]}")
    if not isinstance(payload, dict):
        raise RuntimeError("OAuth service returned an invalid response")
    return payload


async def get_user_access_token() -> str:
    result = await oauth_request("GET", "/internal/access-token")
    token = result.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("No Feishu user_access_token. Open /authorize first.")
    return token


# ---------------------------------------------------------------------------
# Feishu OpenAPI request helper
# ---------------------------------------------------------------------------

def validate_resource_token(value: str, label: str) -> str:
    if not isinstance(value, str) or not RESOURCE_TOKEN_RE.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def validate_document_id(document_id: str) -> str:
    if not isinstance(document_id, str) or not DOCUMENT_ID_RE.fullmatch(document_id):
        raise ValueError("document_id must be a bare Feishu document token/ID")
    return document_id


async def feishu_request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    access_token = await get_user_access_token()
    url = f"{FEISHU_API_BASE}{path}"

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.request(
                method,
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                params=params,
                json=body,
            )
            payload = response.json()
    except httpx.RequestError:
        raise RuntimeError("Feishu OpenAPI request failed") from None
    except ValueError:
        raise RuntimeError("Feishu OpenAPI returned invalid JSON") from None

    if not isinstance(payload, dict):
        raise RuntimeError("Feishu OpenAPI returned an invalid response")

    if not response.is_success or payload.get("code", 0) != 0:
        error_code = payload.get("code", response.status_code)
        message = payload.get("msg", "Unknown Feishu API error")
        raise RuntimeError(
            f"Feishu API failed: HTTP {response.status_code}, "
            f"code={error_code}, message={str(message)[:240]}"
        )

    data = payload.get("data", {})
    if not isinstance(data, dict):
        raise RuntimeError("Feishu API response data is invalid")
    return data


def page_params(page_size: int, page_token: str = "", maximum: int = 100) -> dict[str, Any]:
    size = max(1, min(int(page_size), maximum))
    params: dict[str, Any] = {"page_size": size}
    if page_token:
        params["page_token"] = page_token
    return params


# ---------------------------------------------------------------------------
# OAuth status and token management tools
# ---------------------------------------------------------------------------

@mcp.tool
async def feishu_auth_status() -> dict:
    """查看飞书 OAuth 授权状态，不返回任何 Token 明文。"""
    return await oauth_request("GET", "/internal/status")


@mcp.tool
async def refresh_feishu_token() -> dict:
    """手动刷新飞书 user_access_token；飞书会轮换 refresh_token。"""
    return await oauth_request("POST", "/internal/refresh")


# ---------------------------------------------------------------------------
# Existing Docs tools
# ---------------------------------------------------------------------------

def remove_readonly_fields(value: Any) -> Any:
    """Remove fields that the Feishu create-descendant API marks read-only."""
    if isinstance(value, dict):
        return {
            key: remove_readonly_fields(item)
            for key, item in value.items()
            if key not in {"merge_info", "revision_id"}
        }
    if isinstance(value, list):
        return [remove_readonly_fields(item) for item in value]
    return value


@mcp.tool
async def get_document_info(document_id: str) -> dict:
    """获取飞书新版云文档基本信息。document_id 使用文档链接中的文档 ID。"""
    document_id = validate_document_id(document_id)
    return await feishu_request(
        "GET",
        f"/docx/v1/documents/{document_id}",
    )


@mcp.tool
async def read_document(document_id: str) -> dict:
    """读取飞书新版云文档的纯文本内容。"""
    document_id = validate_document_id(document_id)
    return await feishu_request(
        "GET",
        f"/docx/v1/documents/{document_id}/raw_content",
    )


@mcp.tool
async def read_document_structure(
    document_id: str,
    max_blocks: int = 2000,
) -> dict:
    """分页读取飞书文档 Block 结构，返回 block_id、类型和内容。"""
    document_id = validate_document_id(document_id)
    max_blocks = max(1, min(int(max_blocks), 2000))

    all_blocks: list[dict[str, Any]] = []
    page_token = ""
    has_more = False

    while len(all_blocks) < max_blocks:
        params = page_params(
            min(500, max_blocks - len(all_blocks)),
            page_token,
            maximum=500,
        )
        params["document_revision_id"] = -1

        result = await feishu_request(
            "GET",
            f"/docx/v1/documents/{document_id}/blocks",
            params=params,
        )

        items = result.get("items", [])
        if not isinstance(items, list):
            raise RuntimeError("Feishu blocks response has no valid items list")
        all_blocks.extend(item for item in items if isinstance(item, dict))

        has_more = bool(result.get("has_more", False))
        page_token = result.get("page_token") or ""
        if not has_more or not page_token:
            has_more = False
            break

    return {
        "document_id": document_id,
        "block_count": len(all_blocks),
        "has_more": has_more,
        "next_page_token": page_token if has_more else None,
        "blocks": all_blocks,
    }


@mcp.tool
async def create_document(
    title: str,
    folder_token: str = "",
) -> dict:
    """创建飞书新版云文档；folder_token 留空时使用默认个人空间。"""
    if not isinstance(title, str) or not title.strip() or len(title) > 800:
        raise ValueError("title must contain 1-800 characters")

    body: dict[str, Any] = {"title": title.strip()}
    if folder_token:
        body["folder_token"] = validate_resource_token(folder_token, "folder_token")

    result = await feishu_request(
        "POST",
        "/docx/v1/documents",
        body=body,
    )
    document = result.get("document", {})
    return {
        "success": True,
        "document_id": document.get("document_id"),
        "title": document.get("title"),
        "revision_id": document.get("revision_id"),
    }


@mcp.tool
async def append_markdown_to_document(
    document_id: str,
    markdown: str,
    client_token: str = "",
) -> dict:
    """
    将 Markdown 转换为飞书原生 Block 并追加到文档末尾。
    当前拒绝含图片的 Markdown。写入超时后先读取文档确认结果，不要盲目重试。
    """
    document_id = validate_document_id(document_id)
    if not isinstance(markdown, str) or not markdown.strip() or len(markdown) > 50000:
        raise ValueError("markdown must contain 1-50000 characters")

    if not client_token:
        client_token = str(uuid.uuid4())
    else:
        try:
            parsed = uuid.UUID(client_token)
        except (ValueError, AttributeError):
            raise ValueError("client_token must be a UUID") from None
        if parsed.version != 4:
            raise ValueError("client_token must be UUIDv4")

    converted = await feishu_request(
        "POST",
        "/docx/v1/documents/blocks/convert",
        body={
            "content_type": "markdown",
            "content": markdown,
        },
    )

    image_refs = converted.get("block_id_to_image_urls") or []
    if image_refs:
        raise ValueError(
            "Markdown contains images. Image upload is not implemented; remove image syntax and retry."
        )

    first_level_ids = converted.get("first_level_block_ids") or []
    blocks = converted.get("blocks") or []

    if not first_level_ids or not blocks:
        return {
            "success": True,
            "document_id": document_id,
            "created_blocks": 0,
            "client_token": client_token,
            "message": "No blocks were produced from the Markdown.",
        }

    if len(blocks) > 1000 or len(first_level_ids) > 1000:
        raise ValueError("This request exceeds the 1000-block limit; split the Markdown.")

    result = await feishu_request(
        "POST",
        f"/docx/v1/documents/{document_id}/blocks/{document_id}/descendant",
        params={
            "document_revision_id": -1,
            "client_token": client_token,
        },
        body={
            "index": -1,
            "children_id": first_level_ids,
            "descendants": remove_readonly_fields(blocks),
        },
    )

    return {
        "success": True,
        "document_id": document_id,
        "client_token": client_token,
        "created_blocks": len(first_level_ids),
        "document_revision_id": result.get("document_revision_id"),
        "message": "Blocks submitted. Read the document to verify the final result.",
    }


# ---------------------------------------------------------------------------
# Wiki tools
# ---------------------------------------------------------------------------

def unwrap_wiki_node(data: dict[str, Any]) -> dict[str, Any]:
    node = data.get("node")
    if isinstance(node, dict):
        return node
    return data


@mcp.tool
async def list_wiki_spaces(
    page_size: int = 50,
    page_token: str = "",
) -> dict:
    """列出当前授权用户可访问的飞书知识空间，支持分页。需要 Wiki 只读或读写权限。"""
    return await feishu_request(
        "GET",
        "/wiki/v2/spaces",
        params=page_params(page_size, page_token, maximum=100),
    )


@mcp.tool
async def get_wiki_node(node_token: str) -> dict:
    """
    解析 Wiki 链接中的 node_token，返回 space_id、obj_token、obj_type、标题等信息。
    注意：Wiki URL 中的 token 是节点 token，不一定是实际文档 token。
    """
    node_token = validate_resource_token(node_token, "node_token")
    result = await feishu_request(
        "GET",
        "/wiki/v2/spaces/get_node",
        params={"token": node_token},
    )
    return unwrap_wiki_node(result)


@mcp.tool
async def list_wiki_nodes(
    space_id: str,
    parent_node_token: str = "",
    page_size: int = 50,
    page_token: str = "",
) -> dict:
    """列出指定知识空间或父节点下的子节点，支持分页。"""
    space_id = validate_resource_token(space_id, "space_id")
    params = page_params(page_size, page_token, maximum=50)
    if parent_node_token:
        params["parent_node_token"] = validate_resource_token(
            parent_node_token,
            "parent_node_token",
        )
    return await feishu_request(
        "GET",
        f"/wiki/v2/spaces/{space_id}/nodes",
        params=params,
    )


@mcp.tool
async def read_wiki_document(node_token: str) -> dict:
    """
    通过 Wiki node_token 自动解析实际文档 obj_token，并读取新版 Docx 正文。
    如果节点是多维表格、电子表格、文件夹或未升级的旧版文档，返回节点类型和实际 token，
    并说明应使用哪个专用工具/API；不会把 node_token 错当成 document_id。
    """
    node = await get_wiki_node(node_token)
    obj_type = str(node.get("obj_type") or "").lower()
    obj_token = node.get("obj_token")

    if not obj_token:
        raise RuntimeError("Wiki node response did not contain obj_token")

    obj_token = validate_resource_token(str(obj_token), "obj_token")

    if obj_type == "doc":
        # Legacy Docs may have been upgraded. Resolve the upgraded token before
        # calling the current Docx API.
        meta = await feishu_request("GET", f"/doc/v2/meta/{obj_token}")
        upgraded_token = meta.get("upgraded_token")
        if not upgraded_token:
            return {
                "node": node,
                "obj_type": obj_type,
                "obj_token": obj_token,
                "readable": False,
                "message": "This Wiki node points to a legacy Docs document without an upgraded Docx token. The legacy document content API is not implemented in this MCP version.",
            }
        obj_token = validate_resource_token(str(upgraded_token), "upgraded document token")
        obj_type = "docx"

    if obj_type not in {"docx"}:
        return {
            "node": node,
            "obj_type": obj_type,
            "obj_token": obj_token,
            "readable": False,
            "message": (
                "This Wiki node is not a Docx document. "
                "For bitable nodes, use the Bitable tools with app_token=obj_token. "
                "For sheet/file/folder nodes, their dedicated APIs are not included yet."
            ),
        }

    content = await feishu_request(
        "GET",
        f"/docx/v1/documents/{obj_token}/raw_content",
    )
    return {
        "node": node,
        "obj_type": obj_type,
        "obj_token": obj_token,
        "readable": True,
        "content": content,
    }


# ---------------------------------------------------------------------------
# Bitable tools
# ---------------------------------------------------------------------------

def validate_bitable_ids(app_token: str, table_id: str) -> tuple[str, str]:
    return (
        validate_resource_token(app_token, "app_token"),
        validate_resource_token(table_id, "table_id"),
    )


@mcp.tool
async def list_bitable_tables(
    app_token: str,
    page_size: int = 100,
    page_token: str = "",
) -> dict:
    """列出多维表格中的数据表。app_token 可从 Base 链接或 Wiki 节点 obj_token 获取。"""
    app_token = validate_resource_token(app_token, "app_token")
    return await feishu_request(
        "GET",
        f"/bitable/v1/apps/{app_token}/tables",
        params=page_params(page_size, page_token, maximum=100),
    )


@mcp.tool
async def list_bitable_fields(
    app_token: str,
    table_id: str,
    page_size: int = 100,
    page_token: str = "",
) -> dict:
    """列出指定多维表格数据表的字段定义。"""
    app_token, table_id = validate_bitable_ids(app_token, table_id)
    return await feishu_request(
        "GET",
        f"/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
        params=page_params(page_size, page_token, maximum=100),
    )


@mcp.tool
async def list_bitable_records(
    app_token: str,
    table_id: str,
    page_size: int = 100,
    page_token: str = "",
    filter: str = "",
    view_id: str = "",
) -> dict:
    """分页读取多维表格记录。filter 使用飞书 Bitable API 的筛选表达式。"""
    app_token, table_id = validate_bitable_ids(app_token, table_id)
    params = page_params(page_size, page_token, maximum=500)
    if filter:
        if len(filter) > 4000:
            raise ValueError("filter is too long")
        params["filter"] = filter
    if view_id:
        params["view_id"] = validate_resource_token(view_id, "view_id")
    return await feishu_request(
        "GET",
        f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
        params=params,
    )


@mcp.tool
async def create_bitable_record(
    app_token: str,
    table_id: str,
    fields: dict[str, Any],
    client_token: str = "",
    user_id_type: str = "open_id",
) -> dict:
    """
    在多维表格中创建一条记录。fields 的键使用字段名称，值按字段类型传入。
    不会自动重试；如需在客户端重试，请复用同一个 UUIDv4 client_token。
    """
    app_token, table_id = validate_bitable_ids(app_token, table_id)
    if not isinstance(fields, dict) or not fields:
        raise ValueError("fields must be a non-empty JSON object")
    if len(fields) > 100:
        raise ValueError("fields contains too many entries")

    if not client_token:
        client_token = str(uuid.uuid4())
    else:
        try:
            parsed = uuid.UUID(client_token)
        except (ValueError, AttributeError):
            raise ValueError("client_token must be a UUID") from None
        if parsed.version != 4:
            raise ValueError("client_token must be UUIDv4")

    result = await feishu_request(
        "POST",
        f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
        params={
            "client_token": client_token,
            "user_id_type": user_id_type,
        },
        body={"fields": fields},
    )
    return {
        "success": True,
        "client_token": client_token,
        **result,
    }


@mcp.tool
async def update_bitable_record(
    app_token: str,
    table_id: str,
    record_id: str,
    fields: dict[str, Any],
    user_id_type: str = "open_id",
) -> dict:
    """更新多维表格记录中的指定字段。将字段值设为 null 可清空单元格。"""
    app_token, table_id = validate_bitable_ids(app_token, table_id)
    record_id = validate_resource_token(record_id, "record_id")
    if not isinstance(fields, dict) or not fields:
        raise ValueError("fields must be a non-empty JSON object")
    return await feishu_request(
        "PUT",
        f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
        params={"user_id_type": user_id_type},
        body={"fields": fields},
    )


@mcp.tool
async def delete_bitable_record(
    app_token: str,
    table_id: str,
    record_id: str,
) -> dict:
    """删除指定多维表格记录。这是不可逆写操作，请确认 record_id 后再调用。"""
    app_token, table_id = validate_bitable_ids(app_token, table_id)
    record_id = validate_resource_token(record_id, "record_id")
    return await feishu_request(
        "DELETE",
        f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
    )


# ---------------------------------------------------------------------------
# MCP Streamable HTTP application and authentication
# ---------------------------------------------------------------------------

mcp_http_app = mcp.http_app(
    path="/",
    transport="streamable-http",
)

app = FastAPI(
    title="Feishu MCP Gateway",
    docs_url=None,
    redoc_url=None,
    lifespan=mcp_http_app.lifespan,
)


@app.middleware("http")
async def authenticate_mcp(request: Request, call_next):
    path = request.url.path
    if path == "/mcp" or path.startswith("/mcp/"):
        scheme, _, supplied = request.headers.get(
            "Authorization", ""
        ).partition(" ")
        if (
            scheme.lower() != "bearer"
            or not supplied
            or not secrets.compare_digest(supplied, MCP_ACCESS_TOKEN)
        ):
            return JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "feishu-mcp",
        "transport": "streamable-http",
        "endpoint": "/mcp/",
        "tool_count": 17,
    }


app.mount("/mcp", mcp_http_app)
