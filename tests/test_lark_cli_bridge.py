from __future__ import annotations

import os
import unittest
from unittest.mock import AsyncMock, patch

from app.lark_cli_bridge import (
    LarkCliBridge,
    block_id,
    document_token,
    html_file,
    markdown_body,
)

DOC = "RQDFdshxjo88ZLxPWLTc951Qncg"
BLOCK = "doxcnQWERTY12345678"
HTML = (
    '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
    '</head><body><button>Feishu MCP</button></body></html>'
)


class LarkCliValidationTests(unittest.TestCase):
    def test_document_token_requires_bare_token(self):
        self.assertEqual(document_token(DOC), DOC)
        for value in (
            "https://example.feishu.cn/docx/" + DOC,
            "../" + DOC,
            "",
            "short",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                document_token(value)

    def test_block_id_validation(self):
        self.assertEqual(block_id(BLOCK), BLOCK)
        for value in ("", "../../etc/passwd", "short", "block id"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                block_id(value)

    def test_markdown_rejects_xml_images_and_local_files(self):
        self.assertEqual(markdown_body("# Hello\n\nPlain **Markdown**"), "# Hello\n\nPlain **Markdown**")
        for unsafe in (
            "<html><body>x</body></html>",
            "![image](https://example.com/a.png)",
            "file @./secret.txt",
            "file @C:\\secret.txt",
            "",
            "x" * 50001,
        ):
            with self.subTest(unsafe=unsafe[:40]), self.assertRaises(ValueError):
                markdown_body(unsafe)

    def test_html_file_accepts_complete_html(self):
        raw = html_file("widget.html", HTML)
        self.assertEqual(raw, HTML.encode("utf-8"))

    def test_html_file_rejects_path_traversal_and_incomplete_html(self):
        for filename in (
            "../widget.html",
            "/tmp/widget.html",
            "folder/widget.html",
            "C:\\temp\\widget.html",
            ".secret.html",
            "CON.html",
            "widget.txt",
        ):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                html_file(filename, HTML)
        for value in ("<div>not a full document</div>", "x" * 450001):
            with self.subTest(value=value[:30]), self.assertRaises(ValueError):
                html_file("widget.html", value)

    def test_child_environment_injects_user_token_and_strips_all_service_secrets(self):
        source = {
            "LARKSUITE_CLI_APP_ID": "cli_test_app",
            "MCP_ACCESS_TOKEN": "mcp-secret",
            "OAUTH_INTERNAL_TOKEN": "oauth-internal-secret",
            "ADMIN_TOKEN": "admin-secret",
            "INTERNAL_API_TOKEN": "internal-secret",
            "TOKEN_ENCRYPTION_KEY": "fernet-secret",
            "FEISHU_APP_SECRET": "feishu-app-secret",
            "LARKSUITE_CLI_APP_SECRET": "lark-app-secret",
        }
        with patch.dict(os.environ, source, clear=True):
            bridge = LarkCliBridge(lambda: None)
            env = bridge._child_environment("short-lived-user-token")

        self.assertEqual(env["LARKSUITE_CLI_APP_ID"], "cli_test_app")
        self.assertEqual(env["LARKSUITE_CLI_USER_ACCESS_TOKEN"], "short-lived-user-token")
        self.assertEqual(env["LARKSUITE_CLI_BRAND"], "feishu")
        self.assertEqual(env["LARKSUITE_CLI_DEFAULT_AS"], "user")
        self.assertEqual(env["LARKSUITE_CLI_STRICT_MODE"], "user")
        for key in source:
            if key != "LARKSUITE_CLI_APP_ID":
                self.assertNotIn(key, env)


class LarkCliCommandTests(unittest.IsolatedAsyncioTestCase):
    def make_bridge(self):
        async def token_provider():
            return "test-user-access-token"
        return LarkCliBridge(token_provider)

    async def test_fetch_uses_full_markdown_command(self):
        bridge = self.make_bridge()
        bridge._run = AsyncMock(return_value={"ok": True, "data": {}})
        await bridge.fetch(DOC)
        bridge._run.assert_awaited_once_with(
            "fetch",
            ["--as=user", "--doc=" + DOC, "--doc-format=markdown", "--detail=full"],
        )

    async def test_fetch_structure_returns_xml_with_ids(self):
        bridge = self.make_bridge()
        bridge._run = AsyncMock(return_value={"ok": True, "data": {}})
        await bridge.fetch_structure(DOC)
        bridge._run.assert_awaited_once_with(
            "fetch",
            ["--as=user", "--doc=" + DOC, "--doc-format=xml", "--detail=with-ids"],
        )

    async def test_create_writes_markdown_from_stdin(self):
        bridge = self.make_bridge()
        bridge._run = AsyncMock(return_value={"ok": True, "data": {}})
        await bridge.create("测试文档", "# 标题\n\n正文")
        bridge._run.assert_awaited_once_with(
            "create",
            ["--as=user", "--title=测试文档", "--doc-format=markdown", "--content=-"],
            stdin_text="# 标题\n\n正文",
        )

    async def test_append_uses_fixed_append_command(self):
        bridge = self.make_bridge()
        bridge._run = AsyncMock(return_value={"ok": True, "data": {}})
        await bridge.append(DOC, "追加内容")
        bridge._run.assert_awaited_once_with(
            "append",
            [
                "--as=user",
                "--doc=" + DOC,
                "--command=append",
                "--doc-format=markdown",
                "--content=-",
            ],
            stdin_text="追加内容",
        )

    async def test_insert_html_uses_fixed_xml_and_scoped_attachment(self):
        bridge = self.make_bridge()
        bridge._run = AsyncMock(return_value={"ok": True, "data": {"result": "success"}})
        result = await bridge.insert_html_block(DOC, BLOCK, HTML)

        args = bridge._run.await_args
        self.assertEqual(args.args[0], "insert_html")
        self.assertEqual(
            args.args[1],
            [
                "--as=user",
                "--doc=" + DOC,
                "--command=block_insert_after",
                "--block-id=" + BLOCK,
                "--doc-format=xml",
                '--content=<html5-block path="@./widget.html"/>',
            ],
        )
        self.assertEqual(
            args.kwargs["html_attachment"],
            ("widget.html", HTML.encode("utf-8")),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["html_bytes"], len(HTML.encode("utf-8")))

    async def test_insert_html_rejects_invalid_anchor_before_cli(self):
        bridge = self.make_bridge()
        bridge._run = AsyncMock()
        with self.assertRaises(ValueError):
            await bridge.insert_html_block(DOC, "../bad", HTML)
        bridge._run.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
