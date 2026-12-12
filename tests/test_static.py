import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ProjectStaticTests(unittest.TestCase):
    def test_python_files_parse(self):
        for path in (ROOT / "app").glob("*.py"):
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    def test_compose_has_both_services(self):
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("feishu-oauth:", compose)
        self.assertIn("feishu-mcp:", compose)
        self.assertIn("127.0.0.1:8080:8080", compose)
        self.assertIn("127.0.0.1:8765:8765", compose)

    def test_nginx_has_expected_routes(self):
        nginx = (ROOT / "nginx" / "feishu.imaicool.com.conf").read_text(encoding="utf-8")
        self.assertIn("location = /callback", nginx)
        self.assertIn("location ^~ /mcp/", nginx)
        self.assertIn("access_log off", nginx)

    def test_secrets_not_in_example(self):
        env = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("FEISHU_APP_SECRET=replace_me", env)
        self.assertNotIn("cli_aad189b54a389be4", env)


if __name__ == "__main__":
    unittest.main()
