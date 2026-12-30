# tsumugi

Discord(Slack は後で追加可能)のチャットからリモート操作できる、AI エージェント bot です。

> 状態: **M1 の core と Discord アダプタ**を実装しています。認可と承認、2 層の監査、ユーザーごとの分離、タスクキュー、LLM、MCP、添付、履歴、制御コマンドを備えます。実機確認は [スモークテスト](docs/SMOKE_TEST.md)、設計は [docs/DESIGN.md](docs/DESIGN.md) を参照してください。

## 目的

- チャットで指示を送ると、ローカル LLM やクラウドの LLM がツール(MCP)を呼びながらタスクを実行し、結果をチャットへ返します。
- **同じコードを、設定ファイルだけ変えて 3 通りにデプロイ**します。
  - `personal`: 個人用
  - `research`: 自分の研究用
  - `lab`: 研究室用(複数人)
- 受信はアウトバウンド接続(Discord Gateway)だけで済ませ、インバウンドのポート開放を不要にします。

## 設計の要点

| 項目 | 方針 |
|---|---|
| 構成 | チャット基盤に依存しない `core` 層と、基盤ごとの `adapters`(Discord。Slack は必要になったら追加)に分けます。 |
| コマンド | スラッシュコマンドは 1 本にまとめ、既定名は `/tg`(`/tg ai ...`、`/tg queue`)。名前はインスタンスの設定で変えられます。 |
| 土台 | `aoi-project` の MCP クライアント管理、LLM のツール呼び出しループ、タスクキューを引き継ぎます。 |
| 安全面 | `my-discord-chatbot` の承認ボタン、コマンド検査、監査ログ、履歴の永続化を移植します。 |
| 承認レベル | ツールごとに L0(自動)〜L4(禁止)を 1 つ決め、**全インスタンス共通**にします。一覧にないツールは使えません(L4)。インスタンスごとに違うのは `admins` と `allow_self_approval`(lab は false)だけです。 |
| 分離 | filesystem の作業ディレクトリと memory は、ユーザーごとに分けます。lab の履歴はユーザー × スレッド単位です。 |
| コード実行 | code-interpreter は、ネットワーク遮断・作業ディレクトリのみマウントのコンテナ内で実行します。 |
| LLM | OpenAI 互換 API(Ollama、vLLM、LM Studio、OpenAI など)を 1 つの実装で扱い、Gemini や Claude などは種類ごとに追加します。名前付きプリセット(fast、heavy、cloud など)を `/tg ai --preset heavy ...` や `/tg model heavy` で手動で選びます。lab のクラウド LLM は、admin が許可したタスクだけです。 |
| 監査 | 2 層です。監査ログ(長期、既定 1 年、追記専用、ハッシュチェーン)と、本文ログ(短期、既定 90 日で自動削除、admin のみ閲覧、閲覧も監査)。 |
| 永続化 | キュー、履歴、設定、承認、監査を SQLite(aiosqlite)に保存します。 |
| 並列実行 | 既定は 1 件ずつ。同時実行数はインスタンスごとに設定できます。承認待ちのタスクはキューから外し、次のタスクを先に進めます。 |
| デプロイ | Docker Compose で、インスタンスごとに 1 コンテナ。bot アプリ(Discord)もインスタンスごとに別に作ります。 |
| 公開リポジトリ | リポジトリは**公開**です。実際の設定、`.env`、データはリポジトリに入れず、リポジトリの外(例: `/etc/tsumugi/<instance>/`)に置いて Docker Compose でマウントします。リポジトリには、ダミー値だけの `*.example.yaml` を置きます。pre-commit と CI で gitleaks とダミー値の検査を行い、GitHub の secret scanning と push protection も有効にします。 |
| 技術 | Python、uv、pyproject.toml、discord.py、mcp、pytest、GitHub Actions(ruff、型検査、pytest、gitleaks、ダミー値の検査)。 |

## 構成(予定)

```
tsumugi/
├── README.md
├── docs/DESIGN.md            # 設計書
├── LICENSE                   # MIT
├── pyproject.toml
├── compose.yaml / Dockerfile
├── mcp-servers/              # イメージに入れる MCP サーバー(版を固定)
├── configs/                  # *.example.yaml のみ(実際の設定はリポジトリの外に置く)
├── policy/                   # 全インスタンス共通(ツールの承認レベル表、fetch の許可ドメインなど)
├── sandbox/                  # code-interpreter 用のコンテナと runner
├── src/tsumugi/
│   ├── core/                 # チャット基盤に依存しない層
│   └── adapters/             # discord(slack は任意・後日)
└── tests/
```

詳しいディレクトリ構成、インターフェース、実装計画、決定事項と未決事項は [docs/DESIGN.md](docs/DESIGN.md) にあります。

## 実装計画(概要)

1. M0: 土台の整備(設定、SQLite、監査の最小実装、CI、Docker、公開リポジトリの安全策、LICENSE)
2. M1: core と Discord アダプタ
3. M2(任意): Slack アダプタ(必要になったら)
4. M3: lab 向けの強化、code-interpreter のコンテナ実行、SSH/SFTP
5. M4 以降: 研究用ツール(ジョブ投入、git、論文検索など)の追加など

## 開発

Python 3.14 以上と [uv](https://docs.astral.sh/uv/) が必要です。

```
uv sync                                  # 依存のインストール
uv run pre-commit install                # コミット前の検査(gitleaks、ダミー値の検査、ruff)を有効にする
uv run pytest --cov                      # テスト
uv run ruff check . && uv run ruff format --check .
uv run mypy                              # 型検査
uv run python scripts/check_examples.py  # ダミー値の検査(CI と同じ)
```

### Docker を使わずに MCP サーバーを動かす

Node.js 24 以上と uv が必要です。版は `mcp-servers/` の lockfile で固定しています。
リポジトリのルートで入れて、実行ファイルを `PATH` に加えてから `tsumugi` を起動してください。

```
(cd mcp-servers/node && npm ci --omit=dev --ignore-scripts)
(cd mcp-servers/python && uv sync --locked --no-build)
export PATH="$PATH:$PWD/mcp-servers/node/node_modules/.bin:$PWD/mcp-servers/python/.venv/bin"
```

`PATH` の後ろに足しているのは、`python` などが本体の環境より優先されないようにするためです。

### MCP サーバーの版の更新

1. `mcp-servers/node/package.json` または `mcp-servers/python/pyproject.toml` の版を変え、
   lockfile を更新します(`npm install --package-lock-only --ignore-scripts`、`uv lock`)。Dependabot の PR では更新済みです。
   依存を含めて、公開から 7 日たった版だけで解決します(`.npmrc` の `min-release-age`。npm 11.10 以上、
   `pyproject.toml` の `exclude-newer`。本体の依存も同じ)。脆弱性の修正が 7 日未満の版にある場合は、
   そのパッケージだけ、`exclude-newer-package`(uv)か `--min-release-age-exclude`(npm)で例外にします。
2. イメージをビルドして `scripts/check_docker.sh` を実行します。公開ツール(名前と引数名)が変わると失敗します。
3. 変わった場合は、`mcp-servers/tools.json` と `policy/tool_levels.yaml` を見直します。現在の一覧は、
   検査用のコンテナで `check_mcp_tools.py` に `--print` を付けると出力できます。

2026-12-31 以降に行う更新:

- npm の `minimatch`(11.0.18)と `@isaacs/nonrecursive-glob-match`(1.1.9)は、GHSA-69rp-mmxg-f33g
  (medium、メモリの保持)の対象です。修正版の公開当日だったので、古い版にしています。影響は、使わなければ
  止まるユーザー別の子プロセス(filesystem)に限られます。修正版(11.0.23、1.1.11)が公開から 7 日たつ
  2027-01-01 09:36(JST)以降に、`npm update minimatch @isaacs/nonrecursive-glob-match --package-lock-only`
  で上げてください。
- `pygments` は本体の `uv.lock`(開発用の依存)と `mcp-servers/python/uv.lock` の両方で 2.21.0 です。
  ReDoS の修正が入った 2.21.1 は公開から 7 日未満だったので見送りました(advisory はなく、リリースノートによる)。
  両方で `uv lock --upgrade-package pygments` を実行して上げてください。
- npm の `hono` は、2026-12-22 の advisory 3 件の脆弱性を修正した 4.13.28 を lockfile で固定しています。
  修正版が公開から 7 日たつ 2026-12-29 より前に `mcp-servers/node` の lockfile を作り直すと、
  脆弱な 4.13.27 に戻るので、それより前に作り直さないでください。作り直したら 4.13.28 以上か確かめてください。
- `duckduckgo-mcp-server` を 0.7.1 以上に上げます(下の「既知の問題」)。
- `pyproject.toml`(本体と `mcp-servers/python/`)の `exclude-newer-package` の例外を消します。

**実際の設定と秘密は、リポジトリに入れないでください。** `configs/*.example.yaml`(ダミー値)を元に、
リポジトリの外(例: `/etc/tsumugi/<instance>/config.yaml`、`.env`)へ作ります。
万一入ってしまったときは [docs/INCIDENT.md](docs/INCIDENT.md) の手順に従います。脆弱性の報告は [SECURITY.md](SECURITY.md) を参照してください。

### Docker Compose

```
TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal docker compose up -d tsumugi-personal
```

`TSUMUGI_PERSONAL_DIR` の中に、`config.yaml`(実際の設定)と `.env`(秘密)を置きます。
コンテナは非 root(uid 10001、gid 10001)で動くので、`config.yaml` はそのユーザーが読める必要があります。
グループを 10001 にして `0640` にします。

```
sudo chgrp 10001 config.yaml && chmod 0640 config.yaml
chmod 0600 .env
```

`.env` は compose がホスト側で読むので、コンテナからは見えません。そのため tsumugi は `.env` の置き場所と
パーミッションを検査しません。リポジトリの外に置き、`0600` にしてください。
監査の HMAC 鍵は 16 バイト以上にします(例: `openssl rand -hex 32`)。
`llm.providers` に書いた provider の `api_key_env` は、その provider を使うプリセットがなくても設定が必要です。
使わない provider は、設定から消してください。

コンテナ内の `localhost` は、コンテナ自身を指します。例の `base_url`(`http://localhost:11434/v1`)のままでは、
ホストの Ollama には届きません。コンテナから届くホスト名にしてください。同じホストの Ollama を使う場合は、
`base_url` を `http://host.docker.internal:11434/v1` にし、Linux ではサービスに次を足します
(`compose.override.yaml` などに書きます)。

```yaml
services:
  tsumugi-personal:
    extra_hosts: ["host.docker.internal:host-gateway"]
```

このとき Ollama は、コンテナから届くアドレスで待ち受ける必要があります(`OLLAMA_HOST`。既定は `127.0.0.1` だけ)。
外部のネットワークには公開しないでください。

監査ログの検証は、bot の動作中でもできます(読み取り専用で開きます)。

```
TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal docker compose exec tsumugi-personal \
  tsumugi audit verify --config /config/config.yaml
```

`tsumugi run` は設定を検証し、DB と各サービスを用意して Discord に接続します。
許可サーバーにはギルドコマンドを登録し、DM が有効なら DM 専用のグローバルコマンドも登録します。
致命的な切断時は終了し、Compose が再起動します。起動失敗時も `restart: unless-stopped` により再起動を繰り返すため、
`docker compose logs -f tsumugi-personal` で原因を確認し、設定を修正してください。
MCP サーバー(filesystem、memory、wikipedia、duckduckgo)は、版を固定してイメージに入れてあり、実行時にはダウンロードしません。
ビルドしたイメージは、次のコマンドで検査できます(CI と同じ。ネットワークを切ったコンテナで、ダミー値の設定を使います)。

```
docker build -t tsumugi:latest .
scripts/check_docker.sh tsumugi:latest
```

`personal` インスタンスで Agent Hub(ホストの外部エージェントとの連携)を使う場合は、`compose.hub.yaml` を重ねて起動し、ホスト側で `tsumugi hub-bridge` を常駐させます。準備と配備の手順は [docs/AGENT_HUB_DEPLOY.md](docs/AGENT_HUB_DEPLOY.md) を参照してください。

## 既知の問題

- `duckduckgo-mcp-server` 0.7.0 は、DuckDuckGo 側の遮断(HTTP 202)で検索が失敗する可能性があります
  (0.7.1 で修正。実際の検索は確認していません)。公開から 7 日の基準に合わせて 0.7.0 にしているので、
  2026-12-31 以降に 0.7.1 以上へ上げます。

## ライセンス

[MIT](LICENSE) です。Copyright (c) 2026 hiracchi。
Docker イメージに含まれる第三者のソフトウェアは [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) を参照してください。

## 未決事項

現時点で、オーナーの決定を待つ未決事項はありません。設計書 9.3 節の仮置き点も採用済みです。
