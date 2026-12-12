#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

python3 - <<'PY'
import ast
from pathlib import Path

for path in sorted(Path("app").glob("*.py")):
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    print(f"Python syntax OK: {path}")
PY

python3 -m unittest discover -s tests -v

if command -v docker >/dev/null 2>&1; then
  docker compose config --quiet
  echo "Docker Compose configuration OK"
else
  echo "Docker not installed; skipped Compose validation"
fi
