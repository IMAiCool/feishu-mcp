"""Restricted adapter for the official lark-cli.

Only fixed document operations are exposed. No shell, arbitrary argv, raw XML,
or user-controlled filesystem paths are accepted.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as html_module
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Awaitable, Callable

LOG = logging.getLogger("feishu.audit")

DOCUMENT_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{10,100}$")
BLOCK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
HTML_FILENAME_RE = re.compile(r"^[\w.-]{1,80}\.html$", re.IGNORECASE)
WINDOWS_RESERVED_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)",
    re.IGNORECASE,
)
MAX_HTML_BYTES = 450_000
MAX_CLI_OUTPUT_BYTES = 2_000_000
CLI_TIMEOUT_SECONDS = 60

ALLOWED_OPERATIONS = {
    "fetch": ["docs", "+fetch"],
    "create": ["docs", "+create"],
    "append": ["docs", "+update"],
    "insert_html": ["docs", "+update"],
}


def document_token(value: str) -> str:
    if not isinstance(value, str) or not DOCUMENT_TOKEN_RE.fullmatch(value):
        raise ValueError("Use a bare Feishu document token, not a URL or path")
    return value


def block_id(value: str) -> str:
    if not isinstance(value, str) or not BLOCK_ID_RE.fullmatch(value):
        raise ValueError(
            "Provide a real Feishu block ID; locate it with read_document_structure first"
        )
    return value


def markdown_body(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 50_000
        or "\x00" in value
    ):
        raise ValueError("Markdown must contain 1-50000 characters and no NUL byte")

    # The CLI Markdown dialect supports XML/media directives and local-file
    # references. This MCP deliberately exposes text Markdown only.
    if (
        "<" in value
        or re.search(r"!\s*\[|@\./|@\.\\|@(?:[A-Za-z]:|/|\\)", value)
    ):
        raise ValueError(
            "Media, XML and local-file references are disabled in Markdown tools"
        )
    return value


def html_file(filename: str, content: str) -> bytes:
    if (
        not isinstance(filename, str)
        or not HTML_FILENAME_RE.fullmatch(filename)
        or filename.startswith(".")
        or ".." in filename
        or WINDOWS_RESERVED_RE.match(filename)
        or "/" in filename
        or "\\" in filename
    ):
        raise ValueError(
            "filename must be a plain .html basename without path components"
        )

    if not isinstance(content, str) or "\x00" in content:
        raise ValueError("html_content must be UTF-8 HTML text")

    raw = content.encode("utf-8")
    if not raw or len(raw) > MAX_HTML_BYTES:
        raise ValueError("HTML content must be between 1 and 450000 UTF-8 bytes")

    if (
        not re.search(r"<html(?:\s|>)", content, re.IGNORECASE)
        or not re.search(r"</html\s*>", content, re.IGNORECASE)
    ):
        raise ValueError(
            "Provide a complete HTML document including <html> and </html> tags"
        )
    return raw


class LarkCliBridge:
    """Runs a narrow, fixed set of lark-cli document operations as the OAuth user."""

    def __init__(self, token_provider: Callable[[], Awaitable[str]]):
        self.token_provider = token_provider
        self.executable = (
            os.getenv("LARK_CLI_EXE")
            or shutil.which("lark-cli")
            or "/usr/local/bin/lark-cli"
        )
        self.lock = asyncio.Lock()

    def _child_environment(self, access_token: str) -> dict[str, str]:
        # Never pass MCP/OAuth service secrets to the CLI process. The
        # user_access_token is injected per invocation and is not persisted.
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("MCP_", "OAUTH_"))
            and key not in {
                "ADMIN_TOKEN",
                "INTERNAL_API_TOKEN",
                "TOKEN_ENCRYPTION_KEY",
                "FEISHU_APP_SECRET",
                "LARKSUITE_CLI_APP_SECRET",
            }
        }

        app_id = os.getenv("LARKSUITE_CLI_APP_ID") or os.getenv("FEISHU_APP_ID")
        if not app_id:
            raise RuntimeError("LARKSUITE_CLI_APP_ID is not configured")

        env.update(
            {
                "LARKSUITE_CLI_APP_ID": app_id,
                "LARKSUITE_CLI_BRAND": "feishu",
                "LARKSUITE_CLI_DEFAULT_AS": "user",
                "LARKSUITE_CLI_STRICT_MODE": "user",
                "LARKSUITE_CLI_USER_ACCESS_TOKEN": access_token,
                "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
                "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
            }
        )
        return env

    async def _run(
        self,
        operation: str,
        args: list[str],
        *,
        stdin_text: str | None = None,
        html_attachment: tuple[str, bytes] | None = None,
    ) -> dict:
        if operation not in ALLOWED_OPERATIONS:
            raise ValueError("CLI operation is not allowed")

        executable = Path(self.executable)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise RuntimeError(
                "Official lark-cli binary is unavailable; rebuild the feishu-mcp image"
            )

        access_token = await self.token_provider()
        env = self._child_environment(access_token)
        input_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
        started = time.monotonic()

        async with self.lock:
            with tempfile.TemporaryDirectory(prefix="feishu-mcp-") as cwd:
                if html_attachment is not None:
                    if operation != "insert_html":
                        raise ValueError(
                            "HTML attachments are only supported for insert_html"
                        )
                    filename, raw = html_attachment
                    # filename is already validated as a basename.
                    (Path(cwd) / filename).write_bytes(raw)

                try:
                    process = await asyncio.create_subprocess_exec(
                        str(executable),
                        *ALLOWED_OPERATIONS[operation],
                        *args,
                        cwd=cwd,
                        env=env,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                except FileNotFoundError:
                    raise RuntimeError("Official lark-cli executable was not found") from None

                try:
                    stdout, stderr = await asyncio.wait_for(
                        process.communicate(input_bytes),
                        timeout=CLI_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
                    LOG.warning("operation=%s outcome=timeout", operation)
                    raise RuntimeError(
                        "CLI timed out; inspect the document before retrying any write"
                    ) from None
                except asyncio.CancelledError:
                    process.kill()
                    await process.wait()
                    LOG.warning("operation=%s outcome=cancelled", operation)
                    raise

        duration_ms = int((time.monotonic() - started) * 1000)
        LOG.info(
            "operation=%s exit=%s duration_ms=%d",
            operation,
            process.returncode,
            duration_ms,
        )

        if len(stdout) + len(stderr) > MAX_CLI_OUTPUT_BYTES:
            raise RuntimeError("CLI response exceeded the 2 MB safety limit")

        if process.returncode != 0:
            # Do not forward raw stderr: it may contain URLs, credentials,
            # authorization hints, or sensitive document content.
            raise RuntimeError(
                f"lark-cli failed (exit {process.returncode}); verify Feishu "
                "authorization, scopes, and document permissions. Writes are not retried."
            )

        try:
            result = json.loads(stdout.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise RuntimeError("lark-cli returned invalid JSON") from None

        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("lark-cli did not report a successful operation")

        return result

    async def fetch(self, token: str) -> dict:
        token = document_token(token)
        return await self._run(
            "fetch",
            [
                "--as=user",
                "--doc=" + token,
                "--doc-format=markdown",
                "--detail=full",
            ],
        )

    async def fetch_structure(self, token: str) -> dict:
        """Read native XML with block IDs for exact insertion anchors."""
        token = document_token(token)
        return await self._run(
            "fetch",
            [
                "--as=user",
                "--doc=" + token,
                "--doc-format=xml",
                "--detail=with-ids",
            ],
        )

    async def create(self, title: str, markdown: str) -> dict:
        if (
            not isinstance(title, str)
            or not title
            or len(title) > 200
            or "\x00" in title
        ):
            raise ValueError("title must contain 1-200 characters and no NUL byte")

        return await self._run(
            "create",
            [
                "--as=user",
                "--title=" + title,
                "--doc-format=markdown",
                "--content=-",
            ],
            stdin_text=markdown_body(markdown),
        )

    async def append(self, token: str, markdown: str) -> dict:
        token = document_token(token)
        return await self._run(
            "append",
            [
                "--as=user",
                "--doc=" + token,
                "--command=append",
                "--doc-format=markdown",
                "--content=-",
            ],
            stdin_text=markdown_body(markdown),
        )

    async def insert_html_block(
        self,
        token: str,
        after_block_id: str,
        html_content: str,
        filename: str = "widget.html",
    ) -> dict:
        """Insert a real HTML5 block immediately after an existing block ID."""
        token = document_token(token)
        anchor = block_id(after_block_id)
        raw = html_file(filename, html_content)

        # This is a fixed XML fragment. The only interpolated value is a
        # validated basename; arbitrary XML and arbitrary paths are rejected.
        fragment = (
            '<html5-block path="@./'
            + html_module.escape(filename, quote=True)
            + '"/>'
        )

        result = await self._run(
            "insert_html",
            [
                "--as=user",
                "--doc=" + token,
                "--command=block_insert_after",
                "--block-id=" + anchor,
                "--doc-format=xml",
                "--content=" + fragment,
            ],
            html_attachment=(filename, raw),
        )

        data = result.get("data", {})
        if isinstance(data, dict) and data.get("result") == "failed":
            raise RuntimeError(
                "lark-cli reported failed HTML5 insertion; inspect the document before retrying"
            )

        return {
            "ok": True,
            "document_token": token,
            "after_block_id": anchor,
            "filename": filename,
            "html_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "cli_result": data,
            "verification": (
                "Inspect the document or call read_document_structure before any retry"
            ),
        }
