# tsumugi

Discord(Slack は後で追加可能)のチャットからリモート操作できる、AI エージェント bot です。

> 状態: **M1 の実行まわりまで**実装済みです。認可と承認、2 層の監査、ユーザーごとの分離(安全まわり)に加えて、タスクキュー、LLM(OpenAI 互換、Gemini)、MCP、内蔵の fetch と sysinfo、添付、履歴、制御コマンドがあります。**Discord アダプタがないので、bot はまだ起動できません**(M1 の残り)。設計の詳細は [docs/DESIGN.md](docs/DESIGN.md) を参照してください。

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

Python 3.12 以上と [uv](https://docs.astral.sh/uv/) が必要です。

```
uv sync                                  # 依存のインストール
uv run pre-commit install                # コミット前の検査(gitleaks、ダミー値の検査、ruff)を有効にする
uv run pytest --cov                      # テスト
uv run ruff check . && uv run ruff format --check .
uv run mypy                              # 型検査
uv run python scripts/check_examples.py  # ダミー値の検査(CI と同じ)
```

**実際の設定と秘密は、リポジトリに入れないでください。** `configs/*.example.yaml`(ダミー値)を元に、
リポジトリの外(例: `/etc/tsumugi/<instance>/config.yaml`、`.env`)へ作ります。
万一入ってしまったときは [docs/INCIDENT.md](docs/INCIDENT.md) の手順に従います。脆弱性の報告は [SECURITY.md](SECURITY.md) を参照してください。

### Docker Compose

```
TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal docker compose up -d tsumugi-personal
```

`TSUMUGI_PERSONAL_DIR` の中に、`config.yaml`(実際の設定)と `.env`(秘密)を置きます。
コンテナは非 root(uid 10001)で動くので、`config.yaml` はそのユーザーが読める必要があります(例: グループ 10001、`0640`)。
現時点の `tsumugi run` は、設定と policy の検証、DB の準備、期限切れのログの削除だけ行って終了します(Discord アダプタがないので、bot はまだ起動できません)。
また、現在の `compose.yaml` では `/tmp` が `noexec` になり、`npx`・`uvx` で起動する MCP サーバーが動きません(設計書 7.3 節の既知の問題)。

## ライセンス

[MIT](LICENSE) です。Copyright (c) 2026 hiracchi。

## 未決事項

現時点で、オーナーの決定を待つ未決事項はありません。設計書 9.3 節の仮置き点も採用済みです。
