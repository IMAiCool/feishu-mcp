# Build the official Lark/Feishu CLI in a separate stage.
# The npm package verifies the downloaded release binary with its published SHA-256.
FROM node:22-bookworm-slim AS lark-cli

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tar \
    && rm -rf /var/lib/apt/lists/*

ARG LARK_CLI_VERSION=1.0.101
RUN npm install --global "@larksuite/cli@${LARK_CLI_VERSION}" \
    && test -x /usr/local/lib/node_modules/@larksuite/cli/bin/lark-cli

# Python application runtime.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
ENV HOME=/tmp
ENV LARK_CLI_EXE=/usr/local/bin/lark-cli

WORKDIR /app

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 \
       --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown -R app:app /data

COPY --from=lark-cli /usr/local/lib/node_modules/@larksuite/cli/bin/lark-cli /usr/local/bin/lark-cli
RUN chmod 0755 /usr/local/bin/lark-cli

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=app:app app/ /app/app/
RUN python -m compileall -q /app/app

# Exercise the local-MCP parity bridge during image construction.
COPY tests/test_lark_cli_bridge.py /tmp/test_lark_cli_bridge.py
RUN PYTHONPATH=/app python /tmp/test_lark_cli_bridge.py \
    && rm -f /tmp/test_lark_cli_bridge.py

USER 10001:10001

EXPOSE 8080 8765

CMD ["uvicorn", "app.oauth_service:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
