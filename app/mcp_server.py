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
DOCUMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,100}$")

mcp = FastMCP("Feishu Documents")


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
# Feishu API request helper
# ---------------------------------------------------------------------------

def validate_document_id(document_id: str) -> str:
    if not isinstance(document_id, str) or not DOCUMENT_ID_RE.fullmatch(document_id):
        raise ValueError("document_id must be a bare Feishu document token/ID")
    return document_id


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
    except (httpx.RequestError, ValueError):
        raise RuntimeError("Feishu OpenAPI request failed") from None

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


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

@mcp.tool
async def feishu_auth_status() -> dict:
    """查看飞书 OAuth 授权状态，不返回任何 Token 明文。"""
    return await oauth_request("GET", "/internal/status")


@mcp.tool
async def refresh_feishu_token() -> dict:
    """手动刷新飞书 user_access_token；飞书会轮换 refresh_token。"""
    return await oauth_request("POST", "/internal/refresh")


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
    page_token: str | None = None
    has_more = False

    while len(all_blocks) < max_blocks:
        page_size = min(500, max_blocks - len(all_blocks))
        params: dict[str, Any] = {
            "page_size": page_size,
            "document_revision_id": -1,
        }
        if page_token:
            params["page_token"] = page_token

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
        page_token = result.get("page_token")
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
        if len(folder_token) > 256:
            raise ValueError("folder_token is too long")
        body["folder_token"] = folder_token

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
    当前拒绝含远程图片的 Markdown；图片上传需单独实现。
    写入请求不自动重试，发生超时后应先读取文档确认结果。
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
            "Markdown contains images. This package does not upload image assets; remove image syntax and retry."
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
        raise ValueError(
            "This request exceeds the 1000-block API limit; split the Markdown into smaller sections."
        )

    blocks = remove_readonly_fields(blocks)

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
            "descendants": blocks,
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
# ASGI application and MCP authentication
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
    }


app.mount("/mcp", mcp_http_app)
