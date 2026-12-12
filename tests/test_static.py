import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ProjectStaticTests(unittest.TestCase):
    def test_python_files_parse(self):
        for path in (ROOT / "app").glob("*.py"):
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    def test_compose_binds_services_to_loopback(self):
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("feishu-oauth:", compose)
        self.assertIn("feishu-mcp:", compose)
        self.assertIn('"127.0.0.1:8080:8080"', compose)
        self.assertIn('"127.0.0.1:8765:8765"', compose)

    def test_compose_injects_lark_cli_user_identity(self):
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        for setting in (
            "LARKSUITE_CLI_APP_ID:",
            "LARKSUITE_CLI_BRAND: feishu",
            "LARKSUITE_CLI_DEFAULT_AS: user",
            "LARKSUITE_CLI_STRICT_MODE: user",
            "MCP_ENABLE_WRITES:",
        ):
            self.assertIn(setting, compose)
        self.assertNotIn("LARKSUITE_CLI_APP_SECRET:", compose)

    def test_dockerfile_installs_official_lark_cli(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("node:22-bookworm-slim AS lark-cli", dockerfile)
        self.assertIn("@larksuite/cli@", dockerfile)
        self.assertIn("/usr/local/bin/lark-cli", dockerfile)

    def test_lark_cli_bridge_matches_local_docs_operations(self):
        bridge = (ROOT / "app" / "lark_cli_bridge.py").read_text(encoding="utf-8")
        for command in (
            '"fetch": ["docs", "+fetch"]',
            '"create": ["docs", "+create"]',
            '"append": ["docs", "+update"]',
            '"insert_html": ["docs", "+update"]',
            '"--doc-format=xml"',
            '"--detail=with-ids"',
            '"--command=block_insert_after"',
            '<html5-block path="@./',
            "LARKSUITE_CLI_USER_ACCESS_TOKEN",
        ):
            self.assertIn(command, bridge)

    def test_oauth_supports_http_ip_redirect(self):
        oauth = (ROOT / "app" / "oauth_service.py").read_text(encoding="utf-8")
        self.assertIn("urlparse(REDIRECT_URI)", oauth)
        self.assertIn("COOKIE_SECURE = REDIRECT_PARSED.scheme == \"https\"", oauth)
        self.assertIn("REDIRECT_HOST", oauth)

    def test_authorization_code_exchange_sends_redirect_uri(self):
        oauth = (ROOT / "app" / "oauth_service.py").read_text(encoding="utf-8")
        start = oauth.index("async def exchange_authorization_code")
        end = oauth.index("async def refresh_tokens", start)
        exchange_function = oauth[start:end]
        self.assertIn('"redirect_uri": REDIRECT_URI', exchange_function)

    def test_env_file_is_comments_only_template(self):
        env = (ROOT / ".env").read_text(encoding="utf-8")
        self.assertIn("# PROJECT_ENV_TEMPLATE_ONLY=1", env)
        self.assertFalse(any(
            line.strip() and not line.lstrip().startswith("#")
            for line in env.splitlines()
        ))

    def test_readme_uses_ip_and_port_examples(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("http://<服务器公网IP>:8080/authorize", readme)
        self.assertIn("http://<服务器公网IP>:8765/mcp/", readme)
        self.assertNotIn("https://feishu.imaicool.com", readme)
        self.assertIn("nginx/example.com.conf", readme)
        self.assertIn("https://example.com/mcp/", readme)
        self.assertIn("insert_html_block", readme)

    def test_nginx_tls_example_uses_example_domain(self):
        nginx = (ROOT / "nginx" / "example.com.conf").read_text(encoding="utf-8")
        self.assertIn("listen 443 ssl", nginx)
        self.assertIn("server_name example.com", nginx)
        self.assertIn("/etc/letsencrypt/live/example.com/fullchain.pem", nginx)

    def test_local_mcp_tools_are_registered_online(self):
        mcp = (ROOT / "app" / "mcp_server.py").read_text(encoding="utf-8")
        for tool_name in (
            "read_document",
            "read_document_structure",
            "create_document",
            "append_document",
            "insert_html_block",
        ):
            self.assertIn(f"async def {tool_name}", mcp)
        self.assertIn('MCP_ENABLE_WRITES = os.getenv("MCP_ENABLE_WRITES", "0") == "1"', mcp)
        self.assertIn('"tool_count": 12 + (7 if MCP_ENABLE_WRITES else 0)', mcp)
        self.assertGreaterEqual(mcp.count("if MCP_ENABLE_WRITES:"), 2)

    def test_wiki_and_bitable_tools_are_registered(self):
        mcp = (ROOT / "app" / "mcp_server.py").read_text(encoding="utf-8")
        for tool_name in (
            "list_wiki_spaces",
            "get_wiki_node",
            "list_wiki_nodes",
            "read_wiki_document",
            "list_bitable_tables",
            "list_bitable_fields",
            "list_bitable_records",
            "create_bitable_record",
            "update_bitable_record",
            "delete_bitable_record",
        ):
            self.assertIn(f"async def {tool_name}", mcp)

    def test_oauth_scopes_include_wiki_and_bitable(self):
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("wiki:wiki.readonly", env_example)
        self.assertIn("bitable:app", env_example)
        self.assertIn("MCP_ENABLE_WRITES=1", env_example)
        init_script = (ROOT / "scripts" / "init-env.sh").read_text(encoding="utf-8")
        self.assertIn("wiki:wiki.readonly", init_script)
        self.assertIn("bitable:app", init_script)
        self.assertIn("MCP_ENABLE_WRITES=1", init_script)

    def test_secrets_not_in_env_example(self):
        env = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("FEISHU_APP_SECRET=replace_me", env)
        self.assertNotIn("cli_aad189b54a389be4", env)


if __name__ == "__main__":
    unittest.main()
