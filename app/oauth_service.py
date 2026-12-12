from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

APP_ID = os.getenv("FEISHU_APP_ID", "").strip()
APP_SECRET = os.getenv("FEISHU_APP_SECRET", "").strip()
REDIRECT_URI = os.getenv(
    "FEISHU_REDIRECT_URI",
    "http://YOUR_SERVER_PUBLIC_IP:8080/callback",
).strip()
SCOPES = os.getenv(
    "FEISHU_SCOPES",
    "offline_access docx:document docx:document.block:convert",
).strip()

REDIRECT_PARSED = urlparse(REDIRECT_URI)
REDIRECT_HOST = REDIRECT_PARSED.hostname or ""
COOKIE_SECURE = REDIRECT_PARSED.scheme == "https"

DB_PATH = Path(os.getenv("OAUTH_DB_PATH", "/data/oauth.sqlite3"))
STATE_TTL_SECONDS = int(os.getenv("STATE_TTL_SECONDS", "600"))
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
INTERNAL_API_TOKEN = os.getenv("INTERNAL_API_TOKEN", "")
TOKEN_ENCRYPTION_KEY = os.getenv("TOKEN_ENCRYPTION_KEY", "")

AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
CODE_TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
REFRESH_TOKEN_URL = "https://accounts.feishu.cn/oauth/v3/token"

if not APP_ID or not APP_SECRET:
    raise RuntimeError("FEISHU_APP_ID and FEISHU_APP_SECRET must be configured")
if REDIRECT_PARSED.scheme not in {"http", "https"} or not REDIRECT_HOST:
    raise RuntimeError("FEISHU_REDIRECT_URI must be a valid HTTP or HTTPS URL")
if REDIRECT_PARSED.username or REDIRECT_PARSED.password or REDIRECT_PARSED.fragment:
    raise RuntimeError("FEISHU_REDIRECT_URI must not contain credentials or a URL fragment")
if len(ADMIN_TOKEN) < 32:
    raise RuntimeError("ADMIN_TOKEN must contain at least 32 characters")
if len(INTERNAL_API_TOKEN) < 32:
    raise RuntimeError("INTERNAL_API_TOKEN must contain at least 32 characters")
if not 30 <= STATE_TTL_SECONDS <= 1800:
    raise RuntimeError("STATE_TTL_SECONDS must be between 30 and 1800")

try:
    FERNET = Fernet(TOKEN_ENCRYPTION_KEY.encode("ascii"))
except Exception as exc:
    raise RuntimeError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key") from exc

refresh_lock = asyncio.Lock()

app = FastAPI(
    title="Feishu OAuth Service",
    docs_url=None,
    redoc_url=None,
)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=[
        REDIRECT_HOST,
        "feishu-oauth",
        "127.0.0.1",
        "localhost",
    ],
)


# ---------------------------------------------------------------------------
# Security headers and database
# ---------------------------------------------------------------------------

@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


@contextmanager
def database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(DB_PATH), timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=15000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.on_event("startup")
def initialize_database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(DB_PATH.parent, 0o700)
    with database() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS oauth_states (
                state TEXT PRIMARY KEY,
                verifier TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS oauth_tokens (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                encrypted_payload TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
    if DB_PATH.exists():
        os.chmod(DB_PATH, 0o600)


# ---------------------------------------------------------------------------
# State / PKCE
# ---------------------------------------------------------------------------

def create_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


def save_state(state: str, verifier: str) -> None:
    now = int(time.time())
    with database() as connection:
        connection.execute(
            "DELETE FROM oauth_states WHERE expires_at < ?",
            (now,),
        )
        connection.execute(
            """
            INSERT INTO oauth_states(state, verifier, created_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (state, verifier, now, now + STATE_TTL_SECONDS),
        )


def consume_state(state: str) -> str | None:
    now = int(time.time())
    with database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT verifier, expires_at
            FROM oauth_states
            WHERE state = ?
            """,
            (state,),
        ).fetchone()
        if row is None:
            return None
        connection.execute(
            "DELETE FROM oauth_states WHERE state = ?",
            (state,),
        )
        if int(row["expires_at"]) < now:
            return None
        return str(row["verifier"])


# ---------------------------------------------------------------------------
# Encrypted token storage
# ---------------------------------------------------------------------------

def unwrap_token_response(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def save_tokens(
    response_payload: dict[str, Any],
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = unwrap_token_response(response_payload)
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise HTTPException(502, "Feishu did not return an access_token")

    now = int(time.time())
    stored: dict[str, Any] = dict(previous or {})
    stored["access_token"] = access_token
    stored["token_type"] = payload.get("token_type", "Bearer")
    stored["scope"] = payload.get("scope", stored.get("scope", ""))
    stored["expires_in"] = int(payload.get("expires_in", 0))
    stored["access_expires_at"] = now + stored["expires_in"]

    new_refresh_token = payload.get("refresh_token")
    if isinstance(new_refresh_token, str) and new_refresh_token:
        stored["refresh_token"] = new_refresh_token
        stored["refresh_token_expires_in"] = int(
            payload.get("refresh_token_expires_in", 0)
        )
        refresh_lifetime = stored["refresh_token_expires_in"]
        stored["refresh_expires_at"] = (
            now + refresh_lifetime if refresh_lifetime > 0 else None
        )
    elif previous is not None:
        # A refresh token is single-use. Do not retain an old token after a
        # successful refresh response that did not issue a replacement.
        stored.pop("refresh_token", None)
        stored.pop("refresh_token_expires_in", None)
        stored.pop("refresh_expires_at", None)

    encrypted = FERNET.encrypt(
        json.dumps(stored, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")

    with database() as connection:
        connection.execute(
            """
            INSERT INTO oauth_tokens(id, encrypted_payload, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                encrypted_payload = excluded.encrypted_payload,
                updated_at = excluded.updated_at
            """,
            (encrypted, now),
        )

    if DB_PATH.exists():
        os.chmod(DB_PATH, 0o600)
    return stored


def load_tokens() -> dict[str, Any] | None:
    with database() as connection:
        row = connection.execute(
            "SELECT encrypted_payload FROM oauth_tokens WHERE id = 1"
        ).fetchone()
    if row is None:
        return None
    try:
        decrypted = FERNET.decrypt(row["encrypted_payload"].encode("ascii"))
        result = json.loads(decrypted.decode("utf-8"))
    except (InvalidToken, ValueError, UnicodeError):
        raise HTTPException(
            500,
            "Stored token data cannot be decrypted; check TOKEN_ENCRYPTION_KEY",
        ) from None
    if not isinstance(result, dict):
        raise HTTPException(500, "Stored token data is invalid")
    return result


# ---------------------------------------------------------------------------
# Authentication for local admin and internal MCP service
# ---------------------------------------------------------------------------

def require_bearer(
    authorization: str | None,
    expected_token: str,
    label: str,
) -> None:
    scheme, _, supplied = (authorization or "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not supplied
        or not secrets.compare_digest(supplied, expected_token)
    ):
        raise HTTPException(
            401,
            "Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_admin(authorization: str | None) -> None:
    require_bearer(authorization, ADMIN_TOKEN, "admin")


def require_internal(authorization: str | None) -> None:
    require_bearer(authorization, INTERNAL_API_TOKEN, "internal")


# ---------------------------------------------------------------------------
# Feishu OAuth token endpoints
# ---------------------------------------------------------------------------

async def post_json_token(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            response = await client.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            data = response.json()
    except (httpx.RequestError, ValueError):
        raise HTTPException(502, "Feishu OAuth token endpoint is unavailable") from None

    if not isinstance(data, dict):
        raise HTTPException(502, "Feishu returned an invalid OAuth response")

    body = unwrap_token_response(data)
    if not response.is_success or body.get("code", 0) not in (0, None):
        error_code = body.get("code", response.status_code)
        message = body.get("msg") or body.get("error_description") or body.get("error") or "Unknown error"
        raise HTTPException(
            502,
            f"Feishu OAuth failed (code={error_code}): {str(message)[:180]}",
        )
    return body


async def exchange_authorization_code(
    code: str,
    code_verifier: str,
) -> dict[str, Any]:
    payload = {
        "grant_type": "authorization_code",
        "client_id": APP_ID,
        "client_secret": APP_SECRET,
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": code_verifier,
    }
    return await post_json_token(CODE_TOKEN_URL, payload)


async def refresh_tokens(force: bool = False) -> dict[str, Any]:
    async with refresh_lock:
        stored = load_tokens()
        if stored is None:
            raise HTTPException(404, "No Feishu authorization is stored")

        now = int(time.time())
        if (
            not force
            and int(stored.get("access_expires_at", 0)) > now + 300
        ):
            return stored

        refresh_token = stored.get("refresh_token")
        if not refresh_token:
            raise HTTPException(
                409,
                "No refresh_token is available; open /authorize and authorize again",
            )

        payload = {
            "grant_type": "refresh_token",
            "client_id": APP_ID,
            "client_secret": APP_SECRET,
            "refresh_token": refresh_token,
        }

        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                response = await client.post(
                    REFRESH_TOKEN_URL,
                    data=payload,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
                data = response.json()
        except (httpx.RequestError, ValueError):
            raise HTTPException(502, "Feishu refresh endpoint is unavailable") from None

        if not isinstance(data, dict):
            raise HTTPException(502, "Feishu returned an invalid refresh response")

        body = unwrap_token_response(data)
        if not response.is_success or body.get("code", 0) != 0:
            error_code = body.get("code", response.status_code)
            message = (
                body.get("error_description")
                or body.get("msg")
                or body.get("error")
                or "Unknown error"
            )
            raise HTTPException(
                502,
                f"Feishu refresh failed (code={error_code}): {str(message)[:180]}. Re-authorize if the refresh token expired.",
            )

        return save_tokens(body, previous=stored)


# ---------------------------------------------------------------------------
# HTML response helper
# ---------------------------------------------------------------------------

def result_page(title: str, message: str, status_code: int = 200) -> HTMLResponse:
    safe_title = html.escape(title)
    safe_message = html.escape(message)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{safe_title}</title>
</head>
<body style="font-family:system-ui;background:#f4f6fa;padding:8vh 6vw">
<main style="max-width:560px;margin:auto;background:#fff;padding:32px;border-radius:20px">
<h2>{safe_title}</h2><p>{safe_message}</p>
</main></body></html>""",
        status_code=status_code,
    )


def clear_state_cookie(response: HTMLResponse) -> HTMLResponse:
    response.delete_cookie(
        "feishu_oauth_state",
        path="/callback",
        secure=COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )
    return response


# ---------------------------------------------------------------------------
# Public OAuth routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok", "service": "feishu-oauth", "port": 8080}


@app.get("/authorize")
async def authorize():
    state = secrets.token_urlsafe(32)
    verifier, challenge = create_pkce_pair()
    save_state(state, verifier)

    params = {
        "client_id": APP_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "consent",
    }
    response = RedirectResponse(
        f"{AUTHORIZE_URL}?{urlencode(params)}",
        status_code=302,
    )
    response.set_cookie(
        "feishu_oauth_state",
        state,
        max_age=STATE_TTL_SECONDS,
        path="/callback",
        secure=COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get("/callback", response_class=HTMLResponse)
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
):
    cookie_state = request.cookies.get("feishu_oauth_state")
    if (
        not state
        or not cookie_state
        or not secrets.compare_digest(state, cookie_state)
    ):
        return clear_state_cookie(
            result_page("授权失败", "OAuth state 校验失败，请重新发起授权。", 400)
        )

    verifier = consume_state(state)
    if verifier is None:
        return clear_state_cookie(
            result_page("授权失败", "授权请求已过期或已使用，请重新发起授权。", 400)
        )

    if error:
        # The provider's error_description is untrusted input and is HTML-escaped.
        message = error_description or error
        return clear_state_cookie(
            result_page("未完成授权", f"飞书返回授权错误：{message}", 400)
        )

    if not code or len(code) > 4096:
        return clear_state_cookie(
            result_page("授权失败", "回调中没有有效的 authorization code。", 400)
        )

    try:
        token_response = await exchange_authorization_code(code, verifier)
        save_tokens(token_response)
    except HTTPException as exc:
        return clear_state_cookie(
            result_page("Token 兑换失败", str(exc.detail), exc.status_code)
        )

    return clear_state_cookie(
        result_page(
            "飞书授权成功",
            "授权码已验证，user_access_token 已加密保存。可以关闭此页面。",
        )
    )


# ---------------------------------------------------------------------------
# Internal routes: only for the MCP container on the private Docker network
# ---------------------------------------------------------------------------

@app.get("/internal/status")
async def internal_status(
    authorization: str | None = Header(default=None),
):
    require_internal(authorization)
    stored = load_tokens()
    if stored is None:
        return {"authorized": False}
    return {
        "authorized": True,
        "scope": stored.get("scope", ""),
        "access_expires_at": stored.get("access_expires_at"),
        "refresh_token_available": bool(stored.get("refresh_token")),
        "refresh_expires_at": stored.get("refresh_expires_at"),
    }


@app.get("/internal/access-token")
async def internal_access_token(
    authorization: str | None = Header(default=None),
):
    require_internal(authorization)
    stored = await refresh_tokens(force=False)
    return {
        "access_token": stored["access_token"],
        "token_type": stored.get("token_type", "Bearer"),
        "scope": stored.get("scope", ""),
        "access_expires_at": stored.get("access_expires_at"),
    }


@app.post("/internal/refresh")
async def internal_refresh(
    authorization: str | None = Header(default=None),
):
    require_internal(authorization)
    stored = await refresh_tokens(force=True)
    return {
        "success": True,
        "scope": stored.get("scope", ""),
        "access_expires_at": stored.get("access_expires_at"),
        "refresh_token_available": bool(stored.get("refresh_token")),
        "refresh_expires_at": stored.get("refresh_expires_at"),
    }


# ---------------------------------------------------------------------------
# Admin routes: host port is bound to 127.0.0.1 and these routes are not proxied
# ---------------------------------------------------------------------------

@app.get("/admin/status")
async def admin_status(
    authorization: str | None = Header(default=None),
):
    require_admin(authorization)
    stored = load_tokens()
    if stored is None:
        return {"authorized": False, "message": "No token stored"}
    return {
        "authorized": True,
        "token_type": stored.get("token_type", "Bearer"),
        "scope": stored.get("scope", ""),
        "access_expires_at": stored.get("access_expires_at"),
        "refresh_token_available": bool(stored.get("refresh_token")),
        "refresh_expires_at": stored.get("refresh_expires_at"),
    }


@app.get("/admin/token")
async def admin_get_token(
    authorization: str | None = Header(default=None),
):
    require_admin(authorization)
    stored = await refresh_tokens(force=False)
    return {
        "access_token": stored["access_token"],
        "token_type": stored.get("token_type", "Bearer"),
        "scope": stored.get("scope", ""),
        "access_expires_at": stored.get("access_expires_at"),
    }


@app.post("/admin/refresh")
async def admin_refresh(
    authorization: str | None = Header(default=None),
):
    require_admin(authorization)
    stored = await refresh_tokens(force=True)
    return {
        "success": True,
        "scope": stored.get("scope", ""),
        "access_expires_at": stored.get("access_expires_at"),
        "refresh_token_available": bool(stored.get("refresh_token")),
        "refresh_expires_at": stored.get("refresh_expires_at"),
    }


@app.delete("/admin/token")
async def admin_delete_token(
    authorization: str | None = Header(default=None),
):
    require_admin(authorization)
    with database() as connection:
        connection.execute("DELETE FROM oauth_tokens WHERE id = 1")
    return {
        "success": True,
        "message": "Local token data deleted; Feishu-side authorization is not revoked.",
    }
