# syntax=docker/dockerfile:1
# 1 インスタンス = 1 コンテナ。実際の設定と秘密はイメージに入れず、実行時にマウントする。
# MCP サーバーはここで版を固定して入れる(mcp-servers/)。実行時にはダウンロードしない。

FROM python:3.14-slim-bookworm AS uv
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

FROM uv AS build
WORKDIR /app
# 依存だけを先にインストールして、レイヤのキャッシュを効かせる
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# Python の MCP サーバー(本体の依存とは別の環境)。wheel だけを使い、uv.lock のハッシュで検証する
FROM uv AS mcp-python
WORKDIR /opt/mcp/python
COPY mcp-servers/python/pyproject.toml mcp-servers/python/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-build

# npm の MCP サーバー。package-lock.json の integrity で検証し、インストール時スクリプトは実行しない
FROM node:24-bookworm-slim AS node
WORKDIR /opt/mcp/node
COPY mcp-servers/node/package.json mcp-servers/node/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci --omit=dev --ignore-scripts --engine-strict --no-audit --no-fund

FROM python:3.14-slim-bookworm
# 実行時にパッケージを入れることはないので、pip も外す
RUN python -m pip uninstall --yes pip
# npm の MCP サーバーを動かす Node.js 本体だけを入れる(npm、npx は入れない)
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/LICENSE /usr/local/share/licenses/node/LICENSE
COPY --from=node /opt/mcp/node /opt/mcp/node
COPY --from=mcp-python /opt/mcp/python /opt/mcp/python
# 設定の command で使う 4 つだけを PATH に出す
RUN mkdir /opt/mcp/bin \
    && ln -s /opt/mcp/node/node_modules/.bin/mcp-server-filesystem \
        /opt/mcp/node/node_modules/.bin/mcp-server-memory \
        /opt/mcp/python/.venv/bin/duckduckgo-mcp-server \
        /opt/mcp/python/.venv/bin/wikipedia-mcp \
        /opt/mcp/bin/

# 非 root で実行する。書き込みは /data と /tmp だけ(compose で read_only にする)
# config.yaml を「グループ 10001、0640」で読めるように、gid も固定する
RUN groupadd --system --gid 10001 tsumugi \
    && useradd --system --uid 10001 --gid 10001 --create-home --home-dir /home/tsumugi tsumugi \
    && mkdir -p /data /config \
    && chown tsumugi /data
ENV HOME=/tmp \
    PATH=/app/.venv/bin:/opt/mcp/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
# 全インスタンス共通のポリシー(承認レベル表、fetch の許可ドメイン)はイメージに含める
COPY policy /app/policy
COPY prompts /app/prompts
# ライセンスの表示(各パッケージのライセンス本文は、インストール先に含まれる)
COPY LICENSE THIRD_PARTY_LICENSES.md /app/

USER tsumugi
VOLUME ["/data"]
CMD ["tsumugi", "run", "--config", "/config/config.yaml"]
