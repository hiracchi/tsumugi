# syntax=docker/dockerfile:1
# 1 インスタンス = 1 コンテナ。実際の設定と秘密はイメージに入れず、実行時にマウントする。

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# 依存だけを先にインストールして、レイヤのキャッシュを効かせる
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm
# MCP サーバー(npx / uvx で起動するもの)のために Node.js と uv を含める
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /uvx /usr/local/bin/

# 非 root で実行する。書き込みは /data と /tmp だけ(compose で read_only にする)
RUN useradd --system --uid 10001 --create-home --home-dir /home/tsumugi tsumugi \
    && mkdir -p /data /config \
    && chown tsumugi /data
ENV HOME=/tmp \
    NPM_CONFIG_CACHE=/tmp/.npm \
    UV_CACHE_DIR=/tmp/.uv-cache \
    PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
# 全インスタンス共通のポリシー(承認レベル表、fetch の許可ドメイン)はイメージに含める
COPY policy /app/policy
COPY prompts /app/prompts

USER tsumugi
VOLUME ["/data"]
CMD ["tsumugi", "run", "--config", "/config/config.yaml"]
