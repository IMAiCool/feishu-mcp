import os
import unittest
from unittest.mock import patch

from app.lark_cli_bridge import (
    LarkCliBridge,
    block_id,
    document_token,
    html_file,
    markdown_body,
)


class LarkCliValidationTests(unittest.TestCase):
    def test_document_token_requires_bare_token(self):
        self.assertEqual(document_token("AqGjdqK6roKLnNxdbNvc9wz1nke"), "AqGjdqK6roKLnNxdbNvc9wz1nke")
        with self.assertRaises(ValueError):
            document_token("https://example.feishu.cn/docx/AqGjdqK6roKLnNxdbNvc9wz1nke")

    def test_block_id_validation(self):
        self.assertEqual(block_id("blk_12345678"), "blk_12345678")
        with self.assertRaises(ValueError):
            block_id("../../etc/passwd")

    def test_markdown_rejects_xml_images_and_local_files(self):
        self.assertEqual(markdown_body("# Hello\nplain text"), "# Hello\nplain text")
        for unsafe in (
            "<html><body>x</body></html>",
            "![image](https://example.com/a.png)",
            "file @./secret.txt",
            "file @C:\\secret.txt",
        ):
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(ValueError):
                    markdown_body(unsafe)

    def test_html_file_accepts_complete_html(self):
        raw = html_file(
            "widget.html",
            "<!doctype html><html><head></head><body>ok</body></html>",
        )
        self.assertTrue(raw.startswith(b"<!doctype html>"))

    def test_html_file_rejects_path_traversal_and_incomplete_html(self):
        html = "<html><body>ok</body></html>"
        for filename in ("../widget.html", "/tmp/widget.html", ".secret.html", "CON.html"):
            with self.subTest(filename=filename):
                with self.assertRaises(ValueError):
                    html_file(filename, html)
        with self.assertRaises(ValueError):
            html_file("widget.html", "<div>not a full document</div>")

    def test_child_environment_injects_only_user_token_not_mcp_secrets(self):
        with patch.dict(os.environ, {
            "LARKSUITE_CLI_APP_ID": "cli_test_app",
            "MCP_ACCESS_TOKEN": "do-not-pass",
            "OAUTH_INTERNAL_TOKEN": "do-not-pass-either",
            "ADMIN_TOKEN": "do-not-pass-admin",
        }, clear=True):
            bridge = LarkCliBridge(lambda: None)
            env = bridge._child_environment("short-lived-user-token")
        self.assertEqual(env["LARKSUITE_CLI_APP_ID"], "cli_test_app")
        self.assertEqual(env["LARKSUITE_CLI_USER_ACCESS_TOKEN"], "short-lived-user-token")
        self.assertEqual(env["LARKSUITE_CLI_DEFAULT_AS"], "user")
        self.assertEqual(env["LARKSUITE_CLI_STRICT_MODE"], "user")
        self.assertNotIn("MCP_ACCESS_TOKEN", env)
        self.assertNotIn("OAUTH_INTERNAL_TOKEN", env)
        self.assertNotIn("ADMIN_TOKEN", env)


if __name__ == "__main__":
    unittest.main()
