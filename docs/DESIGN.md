# tsumugi 設計書(v0.3)

- 状態: v0.3(オーナーの決定を反映して確定。**リポジトリは公開、ライセンスは MIT**。9.2 節の未決事項は現時点でなし。9.3 節の仮置き点はオーナーが採用済み)
- 改訂(2026-12-25): M1 の安全まわりの実装を反映。`move_file` の上書きは L3、DM での承認資格、memory の検索語はハッシュのみ、`core/gate.py` と `core/policy.py` の追加、`/tg model` の変更は admin のみ、など。実装レビューを受けて、主体 ID の形式、引数の受け付け条件、承認の期限と取り消し、ワークスペースの直列化、シェル検査と接続先の拒否を具体化。
- 改訂(2026-12-25): M1 の実行まわりの実装を反映。fetch は内蔵実装、自動フォールバックの行き先は `llm.fallback_preset`、承認の必要なクラウドのタスクには履歴を送らない、承認要求に全文と添付を持たせる、MCP プロセスの扱い、制御コマンドの決まり、追加した設定とモジュールなど。
- 改訂(2026-12-26): Discord アダプタの登録、送信、承認、切断時の再起動を反映。
- 追記案(2026-12-28、主な未決事項はオーナーが決定済み): 外部エージェントを操作する Agent Hub([AGENT_HUB.md](AGENT_HUB.md)、10 章)。
- 参照元(読み取りのみ):
  - `aoi-project`: 土台にする。MCP クライアント管理、LLM のツール呼び出しループ(Ollama/Gemini)、タスクキュー、`run.sh`、`/model` 切替、添付取り込み、`prompts.yaml`。
  - `my-discord-chatbot`: 移植元。RBAC、承認ボタン(`ConfirmView`)、`validator.py` の安全検査、監査ログ、履歴/設定の永続化、LLM フォールバック、`ssh_executor`。
- v0.1 からの主な変更: 承認レベル(L0〜L4)の新設とインスタンスごとの `tool_policy` の廃止、ユーザーごとの分離、監査の 2 層化、LLM のプロバイダ抽象とプリセット、承認待ちタスクのキュー退避、Docker Compose 配備、Slack の任意化。
- v0.2 からの主な変更: リポジトリを**公開**とし、秘密情報と研究室の情報がリポジトリに入らない仕組み(3.5 節、7.4 節、M0)を追加。fetch の許可ドメインの初期内容、保存期間の既定値、研究用ツールの決め方を確定(9.1 節)。設計書内の例の ID・ホスト名をダミー値に統一。

---

## 1. 目的と非目標

### 1.1 目的

1. Discord(主)から、AI エージェントをリモート操作できるようにする。Slack などは必要になったときに Adapter を追加する。
2. LLM のツール呼び出しループと MCP サーバー群で、調査、ファイル操作、計算などを実行して結果を返す。
3. **同一コードベースを、設定だけ変えて 3 通りにデプロイする**。
   - `personal`: 個人用。許可ユーザーは自分だけ。
   - `research`: 自分の研究用。研究データの保存先と LLM 接続先を分ける。
   - `lab`: 研究室用。複数人が使う。承認と監査を厳しくする。
4. 2 つの既存プロジェクトの欠点を解消する。
   - aoi-project: 認可、監査、永続化、ツール承認、テストがない。Discord と密結合。
   - my-discord-chatbot: 安全機構はあるが SSH 実行に特化している。MCP やタスクキューがない。
5. インバウンドのポート開放を不要にする(Discord Gateway はアウトバウンド接続。Slack を足す場合も Socket Mode を使う)。
6. ツールの安全性を「**ツールごとに 1 つの承認レベル(L0〜L4)を決め、全インスタンスで共通にする**」方式で担保する。一覧にないツールは使えない(L4)。
7. **リポジトリを公開しても、秘密情報(トークン、API キー)や研究室の情報(ID、ホスト名、ドメイン、データ)が漏れない**ようにする。実際の設定と秘密は、リポジトリの外に置く。誤って入る前に止める検査(pre-commit と CI)を設ける(3.5 節、7.4 節)。

**追記案(Agent Hub)**: `personal` で有効にした場合に限り、Discord や tailnet 内の端末から外部エージェント(Orca、Hermes Agent など)に指示し、状態、質問、承認待ち、完了を返す([AGENT_HUB.md](AGENT_HUB.md))。これに伴う 5 と 6 の変更案は 10 章。

### 1.2 非目標

- Web UI やダッシュボードは初期版では作らない。
- 公開 SaaS 化や不特定多数への提供はしない(許可リストにあるユーザーだけを対象にする)。
- 1 つのプロセスで複数のインスタンスを同時に動かすことはしない。インスタンスごとに別プロセス(別コンテナ)で動かす。
- 独自の LLM 推論基盤は作らない。
- 初期版では、Discord 以外の基盤(Slack、Teams、Matrix)は実装しない。Adapter 抽象だけ先に用意し、Slack は任意のマイルストーン(M2)とする。
- インスタンスごとにツールの許可や承認方針を変える仕組みは作らない(v0.1 の `tool_policy` は廃止)。インスタンス間で違うのは、`admins` と `allow_self_approval` など 4.2 節に挙げた項目だけ。
- Discord のロールやサーバー権限の参照はしない(ロールは設定ファイルだけで決める)。
- LLM のモデルの自動判断(タスクの難易度に応じた自動選択)は初期版では作らない(将来の拡張候補。8 章)。
- **追記案(Agent Hub)**: `research` と `lab` では使えない。外部エージェントの内部の操作を tsumugi の承認レベルで制御することはしない(できない)。

---

## 2. 全体アーキテクチャ

### 2.1 レイヤ構成

```
┌──────────────────────────────────────────────────────────┐
│ Adapters(チャット基盤ごと)                                │
│   DiscordAdapter (discord.py)    [SlackAdapter: 任意・後日]  │
│   受信 → InboundMessage / 応答・編集・ファイル送信・承認UI・DM │
└───────────────▲──────────────────────────┬───────────────┘
                │ Adapter 抽象(Protocol)     │
┌───────────────┴──────────────────────────▼───────────────┐
│ core(チャット基盤に依存しない)                              │
│  Dispatcher ─ Authorizer ─ TaskQueue ─ AgentLoop           │
│        │        ToolLevels   │            │                │
│   CommandRouter  AuditLog    │      LLMProviders(presets)  │
│   ApprovalService BodyLog    │      MCPManager(per-user)   │
│        └────────── Store(SQLite / aiosqlite) ──────────────│
└──────────────────────────────────────────────────────────┘
                │                           │
   OpenAI互換API / Gemini / ...        MCP サーバー群(stdio)
                                      └ code-interpreter(コンテナ内実行)
```

依存の向きは「adapters → core」の一方向。core は discord.py を import しない。core は基盤なしでテストできる。

### 2.2 core 層の責務

| コンポーネント | 責務 | 由来 |
|---|---|---|
| `Dispatcher` | Adapter から届いた `InboundMessage` を、認可 → コマンド解釈 → キュー投入の順に処理する。 | 新規 |
| `ToolGate` | ツールを実行する唯一の入口。レベルの解決、通知、承認、実行直前の再判定、監査、本文ログをまとめて行う。`AgentLoop` は MCP を直接呼ばない。 | 新規 |
| `Authorizer` | 主体(ユーザー)の許可、ロール(admin / member)、コマンドの権限を判定する。 | my-discord-chatbot の RBAC を一般化 |
| `ToolLevels` | ツール呼び出しを承認レベル(L0〜L4)に解決する。引数に依存するツール(fetch、write_file、SSH)は resolver で判定する。一覧にないものは L4。 | 新規 |
| `ApprovalService` | レベルに応じて、通知(L1)、本人確認(L2)、admin 承認(L3)を行う。承認者の資格判定、DM 通知、タイムアウトを扱う。 | `ConfirmView` を一般化 |
| `TaskQueue` | 同時実行数を守って実行する。取消、後回し、強制終了に対応。承認待ちのタスクはスロットを手放す。状態は SQLite に永続化。 | `TaskQueueManager` |
| `AgentLoop` | LLM を呼び、ツール呼び出しを解決しながら最終回答を得る。最大反復回数、ツールのタイムアウトを持つ。 | `ai_engine` |
| `LLMProvider` / `PresetRegistry` | プロバイダの抽象と、名前付きプリセット(fast、heavy、cloud など)の解決。 | 新規(両プロジェクトを一般化) |
| `MCPManager` | MCP サーバーの起動と呼び出し。**ユーザーごとに分離が必要なサーバー(filesystem、memory)はユーザー別のプロセス/設定で起動する**。 | `MCPClientManager` |
| `SafetyChecker` | シェルコマンドやパスの安全検査(許可リスト、ブラックリスト、危険パターン、コマンド置換のブロック)。 | `validator.py` |
| `AuditLog` | 長期の監査ログ(追記専用、ハッシュチェーン)。 | `audit_logger` を強化 |
| `BodyLog` | 短期の本文ログ(指示、回答、ツールの引数と結果の全文)。閲覧は admin のみ。閲覧自体を監査に記録。 | 新規 |
| `Store` | SQLite(aiosqlite)への永続化と、簡単なマイグレーション。 | 新規 |
| `Attachments` | 添付の取り込み(テキスト系、PDF、画像)。 | aoi-project |
| `Prompts` | システムプロンプトの読み込み、現在日時の注入。 | `prompts.yaml` |

### 2.3 Adapter 抽象

Adapter は「基盤との入出力」だけを担う。認可、キュー、LLM は呼ばない。

必要な操作:

1. **受信**: メッセージ、`/tg` コマンド、メンション、専用チャンネルへの投稿を `InboundMessage` に正規化して core へ渡す。
2. **応答**: 新しいメッセージを送る(スレッド返信を含む)。
3. **編集**: 送信済みメッセージを編集する(「考え中...」を最終回答に置き換える)。
4. **ファイル送信**: 長文や生成ファイルを添付で送る(Discord は 2000 文字を超えたら添付にする)。
5. **承認ボタン**: ボタン付きメッセージを出し、押したユーザーを core に返す。押せるユーザーの条件(`eligible`)は core が渡し、Adapter 側でも、条件外のユーザーのクリックを無視する(ephemeral で理由を返す)。
6. **DM 送信**: ユーザーへ個別に通知する(L3 で承認者がいないときの admin 全員への通知に使う)。
7. **DM へのファイル送信**: 本人だけに見える形でファイルを送る(本文ログ、監査ログの要約)。送れなければ失敗を返す。

`start` は、接続の準備ができたら戻る(受信は裏で続ける)。承認要求に `full_text`(`summary` で省略した場合の全文)や `files`(クラウドに送る添付など)があるときは、**承認者に見える形で全文とすべてのファイルを添える**。添えられなければ、承認を求めずに拒否する。

Discord は許可サーバーごとにギルドコマンドを同期し、DM が有効なら DM 専用のグローバルコマンドも同期する。無効なら古いグローバル登録を消す。送信・編集ではプロセスごとの目印付き `mention` だけを通知し、リンクの埋め込みを抑止する。長文は全文を添付し、承認の添付は上限に応じて複数通に分け、最後にボタンを送る。復旧不能な切断ではプロセスを終了し、Compose に再起動を任せる。

ユーザー ID は `"discord:123456789"` のように**基盤名付きの文字列**(`PrincipalId`)として core に渡す。Discord と Slack の同一人物は**別の主体として扱い**、設定の `name` は監査ログの表示用にだけ使う(権限や履歴は共有しない)。

#### 基盤ごとの差の吸収(Slack を足す場合の見通し)

| 項目 | Discord | Slack(任意・後日) |
|---|---|---|
| 接続 | Gateway(WebSocket、アウトバウンド) | Socket Mode(`slack-bolt`、アウトバウンド) |
| コマンド | `/tg <サブコマンド>`(`app_commands` のグループ) | `/tg <サブコマンド>`(1 本のスラッシュコマンドとして受け、本文を解析) |
| 承認 UI | `discord.ui.View` のボタン | Block Kit の `actions` |
| 編集 | `Message.edit` | `chat.update` |
| ファイル | `discord.File` | `files_upload_v2` |
| 文字数上限 | 2000 | 約 4000 |
| ロール | 使わない(設定ファイルのみ) | 使わない(同左) |

### 2.4 処理フロー(1 件のリクエスト)

1. Adapter がイベントを受け取り、`InboundMessage` に正規化する。
2. `Dispatcher` が `Authorizer.check_access` で、基盤、チャンネル、ユーザーを検証する。拒否した場合は監査ログに残す。
3. 制御コマンドは即時に処理する。通常の指示(`/tg ai`、メンション、専用チャンネル)は `TaskQueue` に投入し、「待機中/考え中...」を応答する。
4. キューのワーカーが空きスロットを得て `AgentLoop` を実行する。プリセットで選ばれた LLM を呼ぶ。
5. LLM がツールを呼ぶたびに、`ToolLevels.resolve` で承認レベルを決める。
   - **L0**: そのまま実行。監査ログに残す。
   - **L1**: そのまま実行。チャットに実行内容を表示し、監査ログに残す。
   - **L2**: 依頼者本人に承認ボタンを出す。承認待ちの間、タスクはスロットを手放す(2.5 節)。
   - **L3**: admin に承認ボタンを出す。資格のある admin がいなければ拒否し、admin 全員に DM する(4.3 節)。
   - **L4**: 実行しない。LLM には「このツールは禁止されている」と返す。
6. 結果を Adapter の「編集」で最終回答に置き換える。長ければ添付にする。
7. 監査ログ(ハッシュ化した形)と本文ログ(全文)、履歴、タスク状態を SQLite に保存する。

### 2.5 並列実行と承認待ち

- 既定は **1 件ずつの順次実行**(`queue.max_concurrent: 1`)。同時実行数はインスタンスごとの設定で増やせる(GPU 資源などを見て決める)。
- 承認待ち(L2/L3)のタスクは、状態を `awaiting_approval` に変え、**実行スロットを手放す**。次のタスクを先に進められるため、承認が来ないあいだキューが止まらない。
- 承認(または拒否、タイムアウト)を受けたタスクは、**待機列の先頭**に戻り、スロットが空いたら再開する(承認済みの人を待たせすぎないため)。
- `awaiting_approval` のタスクは、`max_concurrent` の計算には入れない。ただし LLM の文脈などをメモリに保持するので、`queue.max_awaiting`(既定 5)を超えたら、新たな承認要求は拒否する。
- 承認待ちのタスクの状態はプロセス内にある。再起動した場合は `interrupted` として扱い、依頼者に再投入を促す(承認待ちの復元は初期版では行わない)。
- 承認のタイムアウト(既定 300 秒)は拒否として扱い、LLM に「承認されなかった」ことを返す。
- `queue.max_pending_per_user` は、待機中だけでなく、実行中と承認待ちも数える。
- `queue.task_timeout_sec` は実行の開始から数え、承認待ちと、承認後にスロットを待つ時間も含む。
- 再起動後は、待機中のタスクだけを、今の設定でも許可されることを確かめて復元する。添付は取り直せないので、添付のあるタスクは `interrupted` にする。

---

## 3. マルチインスタンス

### 3.1 方針

- **1 コンテナ(1 プロセス)= 1 インスタンス = 1 設定ファイル**。起動は `tsumugi run --config /config/instance.yaml`。
- 設定は YAML。秘密情報(トークン、API キー)は設定ファイルに書かず、環境変数名で参照する(`token_env: LAB_DISCORD_TOKEN` など)。
- **リポジトリは公開**なので、実際の設定ファイルと秘密(`.env`)は**リポジトリの外**に置き、Docker Compose でコンテナにマウントする。リポジトリには `*.example.yaml`(ダミー値)だけを置く(3.5 節)。
- インスタンスごとに次を完全に分ける。
  - Discord の bot アプリとトークン(**インスタンスごとに別の bot アプリを作る**)
  - 許可ユーザー、admin、チャンネル
  - LLM の接続先とプリセット
  - データ保存先(SQLite、作業ディレクトリ、本文ログ、memory)
  - コマンド名(既定 `/tg`。`command_name` で変更可)
- **全インスタンス共通**(コードと一緒にリポジトリで管理し、イメージに含める)のもの:
  - ツールの承認レベル表(`policy/tool_levels.yaml`)
  - fetch の許可ドメインリスト(`policy/fetch_allowlist.yaml`)
  - SSH の読み取り系コマンドの許可リスト(`policy/ssh_readonly.yaml`、M3 以降)
  - ユーザーごとの分離の仕組み(5 章)
  - 監査 2 層の仕組み(4.4 節)

  共通の表を変えるときは、リポジトリで変更してレビューし、全インスタンスを再デプロイする。表の場所は、設定や環境変数では差し替えられない(ソースの作業ツリーの `policy/`、なければイメージ内の `/app/policy`)。

### 3.2 設定ファイルの例

以下は、リポジトリに置く例(`configs/*.example.yaml`)の内容。**ID・ホスト名・ドメインはすべてダミー値**(ID は 0 埋め、ホスト名は `example.com`)にしてあり、実際の設定は 3.5 節のとおりリポジトリの外に置く。

#### `configs/lab.example.yaml`(研究室用、複数人)

```yaml
version: 1
instance:
  name: lab
  profile: lab                     # personal | research | lab。下記の既定値のセットだけを切り替える
  data_dir: /data                  # コンテナ内のパス。ホスト側は Compose のボリュームでインスタンスごとに分ける
  command_name: tg                 # スラッシュコマンド名(既定 tg)

adapters:
  - type: discord
    token_env: LAB_DISCORD_TOKEN
    allowed_guilds: ["0000000000000000001"]
    allowed_channels: ["0000000000000000002"]
    allow_dm: false

auth:                              # ロールは設定ファイルだけで決める(Discord のロールは見ない)
  admins:                          # admin は member の権限を含む
    - { id: "discord:0000000000000000003", name: alice }
    - { id: "discord:0000000000000000005", name: carol }
  members:
    - { id: "discord:0000000000000000004", name: bob }

approval:
  allow_self_approval: false       # lab は false。L3 は依頼者以外の admin が必要
  timeout_sec: 300
  max_awaiting: 5

llm:
  default_preset: fast
  presets:                         # 名前付きプリセット。手動で選ぶ(自動判断はしない)
    fast:
      provider: local-ollama
      model: qwen3:14b
    heavy:
      provider: local-vllm
      model: qwen3:72b
      timeout_sec: 900
    vision:
      provider: local-vllm
      model: qwen3-vl:32b
      vision: true                 # 画像を扱えるモデル
    cloud:
      provider: gemini
      model: gemini-3.8-flash
      cloud: true                  # 外部へ送信される
      vision: true
  providers:
    local-ollama: { kind: openai_compat, base_url: "http://llm.example.com:11434/v1" }
    local-vllm:   { kind: openai_compat, base_url: "http://llm.example.com:8000/v1" }
    gemini:       { kind: gemini, api_key_env: LAB_GEMINI_API_KEY }
  cloud_requires_admin_approval: true   # cloud: true のプリセットは、admin が許可したタスクだけ
  allow_cloud_fallback: false           # 自動フォールバックは lab では無効(固定)

mcp:                               # 使うサーバーの定義だけ。承認レベルは全インスタンス共通の policy/tool_levels.yaml で決まる
  servers:
    wikipedia:   { command: wikipedia-mcp }
    duckduckgo:  { command: duckduckgo-mcp-server, env: { DDG_REF_URL_THRESHOLD: "0" } } # 長い URL も出典として使う
    fetch:       { runner: builtin }          # 内蔵の fetch(4.2 節)
    filesystem:  { scope: per_user, command: mcp-server-filesystem, args: ["${user_workspace}"] }
    memory:      { scope: per_user, command: mcp-server-memory, env: { MEMORY_FILE_PATH: "${user_memory_file}" } }
    code-interpreter: { scope: per_user, runner: sandbox }   # コンテナ内で実行(6.4 節)

queue:
  max_concurrent: 1                # 既定 1。インスタンスごとに増やせる
  max_pending_per_user: 3
  task_timeout_sec: 1800

history:
  isolation: user_thread           # lab: ユーザー × スレッド単位。personal/research は user
  limit: 20

attachments:
  max_bytes: 10485760
  extra_extensions: [.pdb, .xyz, .log]   # 研究用の拡張子を追加

audit:
  retain_days: 365                 # 監査ログ(長期)
  hmac_key_env: LAB_AUDIT_HMAC_KEY # 本文のハッシュ(HMAC-SHA256)に使う鍵の環境変数名
bodylog:
  retain_days: 90                  # 本文ログ(短期)。期限で自動削除
  notify_members: true             # lab は true。記録していることをメンバーに知らせる
```

#### `configs/personal.example.yaml`(差分のみ)

```yaml
version: 1
instance: { name: personal, profile: personal, data_dir: /data, command_name: tg }
adapters:
  - { type: discord, token_env: PERSONAL_DISCORD_TOKEN, allow_dm: true }
auth:
  admins: [ { id: "discord:0000000000000000003", name: me } ]
  members: []
approval:
  allow_self_approval: true        # 本人が admin を兼ねるので L3 も自分で承認できる
llm:
  default_preset: fast
  presets:
    fast:  { provider: local-ollama, model: qwen3:14b }
    cloud: { provider: gemini, model: gemini-3.8-flash, cloud: true, vision: true }
  providers:
    local-ollama: { kind: openai_compat, base_url: "http://localhost:11434/v1" }
    gemini:       { kind: gemini, api_key_env: PERSONAL_GEMINI_API_KEY }
  cloud_requires_admin_approval: false
  allow_cloud_fallback: true       # personal/research は任意で有効にできる
  # fallback_preset: cloud         # 指定したときだけ、ローカルの失敗時に切り替える(内容が外部に送られる)
mcp:
  servers:
    wikipedia:  { command: wikipedia-mcp }
    duckduckgo: { command: duckduckgo-mcp-server, env: { DDG_REF_URL_THRESHOLD: "0" } }
    fetch:      { runner: builtin }
    filesystem: { scope: per_user, command: mcp-server-filesystem, args: ["${user_workspace}"] }
    memory:     { scope: per_user, command: mcp-server-memory, env: { MEMORY_FILE_PATH: "${user_memory_file}" } }
history: { isolation: user }
audit: { hmac_key_env: PERSONAL_AUDIT_HMAC_KEY }
bodylog: { retain_days: 90, notify_members: false }
```

#### `configs/research.example.yaml`

`personal` とほぼ同じで、`data_dir` のボリューム、MCP の追加(研究用データ)、LLM のプリセット(研究用 GPU サーバー)を変える。許可ユーザーは自分だけ。`allow_self_approval: true`。

#### 省略できる設定

| キー | 既定 | 内容 |
|---|---|---|
| `auth.deny_response` | `silent` | 許可していない人への応答。`reply` は短い拒否の応答を返す |
| `llm.fallback_preset` | なし | 自動フォールバックの行き先(`cloud: true` のプリセット)。指定がなければ切り替えない |
| `mcp.idle_timeout_sec` | 900 | 使われていないユーザー別プロセスを止めるまでの時間 |
| `mcp.max_user_processes` | 16 | ユーザー別プロセスの上限 |
| `mcp.start_timeout_sec` | 120 | MCP サーバーの起動を待つ上限 |
| `mcp.call_timeout_sec` | 120 | ツール呼び出し 1 回の上限 |
| `agent.max_iterations` | 10 | 1 タスクで LLM を呼ぶ回数の上限。1 回の応答のツール呼び出しは 8 件まで |

### 3.3 プロファイルが決める既定値

`profile` は、次の 5 項目の既定値を切り替えるだけ。個別に上書きできる。ツールの承認レベルには影響しない(全インスタンス共通)。

| 項目 | personal | research | lab |
|---|---|---|---|
| `approval.allow_self_approval` | true | true | **false** |
| `history.isolation` | user | user | **user_thread** |
| `llm.cloud_requires_admin_approval` | false | false | **true** |
| `llm.allow_cloud_fallback` | true | true | **false(変更不可)** |
| `bodylog.notify_members` | false | false | **true** |

### 3.4 設定の検証

起動時に pydantic で設定を検証し、次の場合は**起動を拒否**する。

- 参照している環境変数が未設定。
- 監査の HMAC 鍵(`audit.hmac_key_env` の値)が 16 バイト未満。
- `admins` が 0 人。許可ユーザー(admins と members の合計)が 0 人。
- 同じ `data_dir` を使う別プロセスがある(ロックファイルで検出。読み取りだけの `audit verify` は対象外)。
- `profile: lab` で `allow_cloud_fallback: true`、または `allow_self_approval: true`。
- `policy/tool_levels.yaml` が読めない、または不正。
- `mcp.servers` のサーバーが、レベル表に 1 つも載っていない(使えるツールが 0 件)。
- 分離が崩れる MCP の設定: filesystem、memory、code-interpreter が `scope: per_user` でない。filesystem の起動が `mcp-server-filesystem ${user_workspace}`(または `npx [-y] @modelcontextprotocol/server-filesystem[@版] ${user_workspace}`)の形でない(許可ディレクトリを `${user_workspace}` だけにするため)。memory の `MEMORY_FILE_PATH` が `${user_memory_file}` でない。code-interpreter が `runner: sandbox` でない。`scope: shared` のサーバーがユーザー別のパスを使う。
- `mcp.servers.fetch` が `runner: builtin` でない。fetch 以外で `runner: builtin` を使う。`sysinfo`(内蔵)を `mcp.servers` に書く。
- `gemini` のプロバイダを使うプリセットに `cloud: true` がない(承認なしで外部へ送らないように)。
- `llm.fallback_preset` が `cloud: true` のプリセットでない、または `allow_cloud_fallback: false` で指定している。

次の場合は**警告**を出す。

- `allow_self_approval: false` で admin が 1 人だけ(その admin 自身の L3 は常に拒否される)。
- MCP サーバーが公開しているツールのうち、レベル表にないもの(L4 として使えないこと、およびツール名を一覧する)。
- MCP サーバーを `npx` や `uvx` で起動している(直接の版を指定しても依存の版は固定されず、実行時にダウンロードする。Docker イメージにはどちらもないので、起動に失敗する)。版の固定は、設定ではなく `mcp-servers/` の lockfile で行う(7.3 節)。
- 設定ファイルが、git の作業ツリーの中にある、または git で追跡されている(3.5 節)。
- 設定ファイルのパーミッションが広い(所有者以外が書ける、または所有者とグループ以外が読める。`0600` または `0640` を推奨)。

`.env` の置き場所とパーミッションは検査しない。tsumugi は `.env` を読まず(Compose などが環境変数にして渡す)、コンテナからは `.env` が見えないため。利用者がリポジトリの外に `0600` で置く。

### 3.5 設定と秘密の置き場所(公開リポジトリ前提)

リポジトリは公開する。そこで、「秘密情報や研究室の情報がリポジトリに入らない」ことを、運用の注意ではなく**仕組み**で担保する。

| 種類 | 置き場所 | リポジトリに入るか |
|---|---|---|
| コード、`policy/`(承認レベル表、fetch の許可ドメイン)、`prompts/`、`docs/` | リポジトリ | 入る(研究室の情報を含めない) |
| 設定の**例**(`configs/*.example.yaml`) | リポジトリ | 入る(**ダミー値のみ**) |
| **実際の設定**(`<instance>.yaml`) | リポジトリの外。例: `/etc/tsumugi/<instance>/config.yaml`、または `~/.config/tsumugi/<instance>/config.yaml` | **入らない** |
| **秘密**(`.env`: bot トークン、API キー、HMAC 鍵) | 同上(`/etc/tsumugi/<instance>/.env`、パーミッション `0600`)。または Docker secrets | **入らない** |
| データ(`*.db`、`data/`、作業ディレクトリ、本文ログ、添付) | Docker のボリューム、またはホスト側の `/var/lib/tsumugi/<instance>/` | **入らない** |

実現方法:

1. **`.gitignore`**: 次を除外する。実際の設定(`configs/*.yaml` のうち `*.example.yaml` 以外)、`.env`、`.env.*`、`data/`、`*.db`、`*.db-wal`、`*.db-shm`、`*.sqlite*`、`*.key`、`*.pem`、`secrets/`、`workspace/`、`blobs/`、ログ、エージェント系ツールのローカル設定(`.claude/` など)。`configs/` には `*.example.yaml` だけを置く。`.dockerignore` も同様にして、イメージに実際の設定やデータが入らないようにする。
2. **例の設定にはダミー値だけを書く**:
   - Discord などの ID: 0 埋めの値(例: `0000000000000000001`)
   - ホスト名、ドメイン: `example.com`(`example.org`、`example.net`、`localhost` も可)
   - IP アドレス: ドキュメント用の範囲(`192.0.2.0/24`、`198.51.100.0/24`、`203.0.113.0/24`)
   - メールアドレス: `@example.com`
   - ユーザー名: `alice`、`bob` などの架空の名前
   - 実際のパス(`/home/<名前>/`、`/mnt/...`)は書かず、`/etc/tsumugi/<instance>/`、`/data` などの共通の形にする
3. **Docker Compose でマウントする**: `compose.yaml` 自体も公開されるので、ホスト側のパスは環境変数で受ける(7.3 節)。実際のパスは、リポジトリの外の `.env` や、シェルの環境変数で渡す。
4. **コミット前の検査(pre-commit)**: `gitleaks`(秘密の検出)と、ダミー値の検査(`scripts/check_examples.py`)を実行する(7.4 節)。
5. **CI でも同じ検査を実行**し、失敗したらマージできないようにする。GitHub の secret scanning と push protection を有効にする(7.4 節)。
6. **誤って入ったときの手順**(トークンの即時再発行、履歴の書き換え)を文書化する(7.4 節)。
7. **実行時の検査**(3.4 節の警告): 設定ファイルが git の作業ツリーの中にある、追跡されている、パーミッションが広い場合に警告する(`.env` は検査しない)。

---

## 4. 認可と安全

### 4.1 認可モデル

- **主体**: `"<基盤>:<ID>"`。基盤名は英小文字で始まる英小文字、数字、`-`(`_` は不可)。ID は英数字と `_` `.` `-` の 1〜64 文字。設定の検証と認可で同じ定義を使う。
- **許可リスト方式**: `auth.admins` と `auth.members` に書かれたユーザーだけが利用できる。リストにいない人には、何も実行せず、短い拒否応答だけを返す(またはまったく応答しない。設定で選べる)。
- **ロール**: `admin` と `member` の 2 つ(設定ファイルだけで決める。Discord のロールは参照しない)。`admin` は `member` の権限を含む。ロールが決めるのは「使えるコマンド」と「L3 の承認者になれるか」だけ。**ツールを使えるかどうかは、ロールではなく承認レベルで決まる**。
- **チャンネル制限**: 許可したチャンネル(と DM の可否)でだけ受け付ける。`allowed_guilds` か `allowed_channels` が空なら、サーバー内の投稿はすべて拒否する(DM を許可していれば DM だけで使える)。
- **判定の順序**: ① 基盤とチャンネル → ② ユーザーの許可 → ③ コマンドの権限 → ④(実行中に)ツールの承認レベル。
- 拒否は常に監査ログに残す。

### 4.2 承認レベル(L0〜L4)

#### レベルの意味

| レベル | 名前 | 動作 |
|---|---|---|
| L0 | 自動 | 承認なしで実行する。監査ログに残す。 |
| L1 | 通知 | 承認なしで実行する。チャットに実行内容(ツール名と主な引数)を表示する。監査ログに残す。 |
| L2 | 本人確認 | **依頼者本人**が承認ボタンを押したときだけ実行する。 |
| L3 | admin 承認 | **admin** が承認ボタンを押したときだけ実行する。`allow_self_approval: false` のインスタンスでは、**依頼者以外の admin** が必要。該当する admin がいなければ**実行を拒否**し、**admin 全員に DM で通知**する。 |
| L4 | 禁止 | 実行しない。 |

- **レベルはツールごとに 1 つだけ決め、全インスタンス共通にする**。インスタンスごとの `tool_policy` は廃止した。
- レベル表に載っていないツールは **L4**。新しい MCP サーバーやそのツールは、レベルを明示するまで使えない。
- インスタンスごとに違うのは、承認まわりでは `admins`(だれが L3 を承認できるか)と `allow_self_approval`(personal・research は true、lab は false)だけ。
- `allow_self_approval: true` のインスタンスでは、admin が依頼者のときは本人が L3 を承認できる(実質 L2 と同じ)。依頼者が member のときは、別の admin が承認する。
- **DM のタスク**では、承認ボタンを依頼者しか見られないので、資格者は依頼者本人だけとする。L3 は、依頼者が admin で `allow_self_approval: true` の場合だけ承認でき、それ以外は「承認者がいない」として拒否し、admin 全員に DM する。
- 承認者に数えるのは、依頼者と同じ基盤の admin だけ。

#### ツールのレベル表(全インスタンス共通)

| レベル | ツール |
|---|---|
| **L0** | wikipedia の読み取りツール(表に名前を挙げたもの。`wikipedia_` 付きの別名は除く)<br>filesystem の読み取り系: `read_text_file`、`list_directory`、`directory_tree`、`search_files`、`get_file_info`<br>memory の読み取り: `read_graph`、`search_nodes`、`open_nodes`<br>サーバーの状態(CPU・GPU・メモリ。tsumugi 内蔵の `sysinfo` ツール) |
| **L1** | duckduckgo 検索<br>fetch(全インスタンス共通の許可ドメインリスト内。**リスト外の URL は L3**)<br>filesystem: `write_file` の**新規作成**、`create_directory`、`move_file`(**移動先がない場合**)<br>memory の書き込み: `create_entities`、`add_observations`、`create_relations`<br>SSH の読み取り系コマンド(許可リスト内。M3 以降)<br>SFTP ダウンロード(M3 以降) |
| **L2** | code-interpreter(コンテナ内で実行)<br>memory の削除: `delete_entities`、`delete_observations`、`delete_relations` |
| **L3** | filesystem: `edit_file`、`write_file` の**上書き**、`move_file` の**移動先が存在する場合**<br>SSH の読み取り系以外のコマンド(M3 以降)<br>SFTP アップロード(M3 以降)<br>fetch の許可ドメイン外の URL |
| **L4** | 上記にないすべてのツール(例: filesystem の `read_multiple_files`、`read_media_file`、`list_allowed_directories`。必要になったときに、レベルを決めて表に追加する) |

研究用ツール(ジョブ投入、git、論文検索など)は、**M3 完了後に、利用状況を見て決める**(8 章の M4 以降の候補)。追加するときは、そのツールのレベルを表に書く。

#### fetch の許可ドメイン(全インスタンス共通、最小で始める)

`policy/fetch_allowlist.yaml` の初期内容は、公開情報の主要なサイトだけにする。足りないものは、必要になったときにリポジトリで追加する(リスト外の URL は L3 なので、使えなくなるわけではなく、admin の承認で取得できる)。

```yaml
version: 1
domains:                  # 完全一致、またはそのサブドメイン
  - wikipedia.org
  - arxiv.org
  - doi.org
  - github.com
  - docs.python.org
  - pypi.org
```

注意: `github.com` は、だれでも書き込める場所(issue、コメント、gist など)を含む。許可ドメインでも、**プロンプトインジェクションの入口**と、**URL に載せたデータの送り先**になりうる。このため、URL・クエリの長さ上限と、監査ログへの URL の平文記録は、許可ドメイン内でも必ず適用する。このリストは公開リポジトリに入るため、研究室固有のドメインは書かない(固有のドメインが必要になった場合の扱いは、その時点で決める)。

#### 表の形式(`policy/tool_levels.yaml`)

```yaml
version: 1
# 書式: "<server>.<tool>": レベル。引数で変わるものは resolver を指定する(コード側の関数)。
# 表にないものは L4。ワイルドカードは使えない(ツール名を 1 つずつ書く)。
tools:
  # wikipedia は読み取り専用。更新で増えたツールが自動で許可されないように、1 つずつ書く。
  # 同じ機能の別名(`wikipedia_` 付き)は載せない(L4)
  wikipedia.search_wikipedia:             L0
  wikipedia.get_article:                  L0
  wikipedia.get_summary:                  L0
  wikipedia.get_sections:                 L0
  wikipedia.get_links:                    L0
  wikipedia.get_coordinates:              L0
  wikipedia.get_related_topics:           L0
  wikipedia.summarize_article_for_query:  L0
  wikipedia.summarize_article_section:    L0
  wikipedia.extract_key_facts:            L0
  wikipedia.test_wikipedia_connectivity:  L0
  filesystem.read_text_file:   L0
  filesystem.list_directory:   L0
  filesystem.directory_tree:   L0
  filesystem.search_files:     L0
  filesystem.get_file_info:    L0
  filesystem.create_directory: L1
  filesystem.move_file:        { resolver: fs_move }       # 移動先がなければ L1、あれば L3
  filesystem.write_file:       { resolver: fs_write }      # 新規なら L1、既存ファイルの上書きなら L3
  filesystem.edit_file:        L3
  memory.read_graph:           L0
  memory.search_nodes:         L0
  memory.open_nodes:           L0
  memory.create_entities:      L1
  memory.add_observations:     L1
  memory.create_relations:     L1
  memory.delete_entities:      L2
  memory.delete_observations:  L2
  memory.delete_relations:     L2
  duckduckgo.search:           L1
  fetch.fetch:                 { resolver: fetch_url }     # 許可ドメイン内なら L1、外は L3、不正な URL は L4
  sysinfo.get_status:          L0
  code-interpreter.run:        L2
  # M3 以降
  ssh.exec:                    { resolver: ssh_command }   # 許可リスト内の読み取り系は L1、ほかは L3、ブラックリストは L4
  sftp.download:               L1
  sftp.upload:                 L3
```

- **引数の受け付け**: JSON として一意に表せない値、対になっていないサロゲート、32 段を超える入れ子は、解決の前に L4 として監査に残して拒否する。
- **resolver の原則**: 判定できない、解析に失敗した、想定外の引数がある場合は、**より高いレベル(判定不能なら L4)** に倒す。
- **レベルの下限**: 表の誤りで承認が外れないように、書き込み・実行系のツールはコード側にも下限を持つ。下限より緩い表は、起動を拒否する。表のキーの重複と、ワイルドカードも拒否する。
- **レビュー指摘(承認の漏れ)への対応**: v0.1 の `filesystem.write_*` だけの規則では、`edit_file`・`move_file`・`create_directory` が承認の対象から漏れ、personal の `"*": allow` では SSH も承認なしで通っていた。v0.2 では、(1) ツールごとに 1 つのレベルを割り当て、(2) 一覧にないものを L4 とし、(3) `"*": allow` に当たる規則を作れなくしたことで解消している。
- **MCP サーバーの更新対策**: ワイルドカードは使わない(更新で増えたツールが自動で許可されないように、ツール名を 1 つずつ書く)。サーバーは版を固定してイメージに入れ(7.3 節)、固定した版の公開ツールの一覧(ツール名と引数名)を `mcp-servers/tools.json` に記録する。CI は、イメージの中でサーバーを起動して記録と突き合わせ、違いがあれば失敗する。版を上げるときは、記録とレベル表を見直してから更新する。起動時にも「公開されているツール一覧」と「レベル表」を突き合わせてログに出す。

#### レベルの解決(resolver)の詳細

| ツール | 判定 |
|---|---|
| `fetch.fetch` | URL を解析し、①スキームは `https` のみ(URL は 2000 文字、クエリは 500 文字まで。超えたら L4。443 以外のポートは L3)②IP アドレスの直接指定、ローカル/プライベートアドレス、ユーザー情報付き URL は L4 ③ホスト名が共通の許可ドメインリストに一致(完全一致、またはリストにある親ドメインのサブドメイン)なら L1 ④それ以外は L3。リダイレクトは、**リダイレクト先ごとに同じ判定をやり直す**(許可ドメインから外へのリダイレクトで抜けられないようにする。MCP の fetch サーバーは使わず、tsumugi の内蔵実装(`core/tools/fetch_guard.py`)が取得する)。承認なしで追うリダイレクトは、行き先が L1 の場合だけ。それ以外は追わずに、新しい呼び出しとして判定する。長さの上限は、データを URL に載せて外へ出すのを難しくするため。名前解決の結果は、グローバルでないアドレスと、IPv4 を埋め込む IPv6(NAT64、6to4、Teredo、IPv4-mapped など)を拒否する。内蔵の fetch は、解決した IP をすべて検査し、**検査した IP に接続する**(TLS の検証と `Host` は元のホスト名)。環境変数のプロキシは使わず、大きさ(2 MiB)と時間(30 秒)に上限がある。追ったリダイレクト先も監査ログに残す(チャットには表示しない)。 |
| `filesystem.write_file` | 呼び出し時点で、ユーザーの作業ディレクトリに対象ファイルが**存在しなければ L1**、存在すれば L3。承認後の実行の直前にもう一度判定し、**判定時と実行時でレベルが上がっていたら、承認をやり直す**(承認待ちのあいだにファイルが作られた場合の対策)。同じユーザーの filesystem の書き込みと `code-interpreter.run` は直列に実行し、再判定と実行の間に割り込まれないようにする。 |
| `filesystem.move_file` | 移動先が**存在しなければ L1**、存在すれば L3(サーバーの実装によっては上書きになり、`write_file` の上書きの承認を迂回できるため)。`write_file` と同じく、実行の直前にもう一度判定する。 |
| filesystem の全ツール | パスは作業ディレクトリ基準の絶対パスに正規化してから、判定、承認、実行する。作業ディレクトリの外、`..`、`~`、配下のシンボリックリンク、想定外の引数は L4。`directory_tree` の `depth`(読む深さ)は、正の整数だけを受け付ける。 |
| `ssh.exec`(M3 以降) | ① `SafetyChecker` のブラックリスト、危険パターン、コマンド置換に該当すれば L4 ②パイプ、`&&`、`;` で分割した各セグメントが、すべて `policy/ssh_readonly.yaml`(読み取り系の許可リスト)に一致すれば L1 ③それ以外は L3。M3 で実装するまでは、常に L4。 |

#### 承認のフロー

1. `AgentLoop` がツール呼び出しを要求する。
2. `ToolLevels.resolve` がレベルを返す(結果は監査に記録する)。
3. レベルに応じて:
   - **L2**: 依頼者本人にだけ承認ボタンを出す。本人以外が押しても無効。
   - **L3**: **資格のある承認者** = `admins`(`allow_self_approval: false` なら、依頼者を除く)。資格者がいれば、その人たちが押せるボタンを出す。資格者が 0 人なら、**実行を拒否**し(LLM には「承認できる admin がいない」と返す)、**admin 全員に DM で通知**する(タスクの依頼者、ツール名、引数の要約を含む。DM が送れない場合は、チャンネルでメンションする。同じ内容の通知を短時間に連発しない)。通知は 10 分間に、同じ内容は 1 回、依頼者ごとに 5 回まで。DM のタスクでは、DM が送れなくてもチャンネルでの代替はしない(admin に届かないため)。
4. 承認ボタンには、**ツール名、レベル、引数(長いものは省略)、依頼者、要約**を表示する。引数の名前に含まれる改行や制御文字は、見える形にする(偽の行を足せないようにする)。コードを実行する code-interpreter は、**実行するコードの全文(または先頭と末尾)**を表示する。
   - 対象を示す引数とクラウドの注意を先に表示し、画面に収まらなければ中央を省略して全文を添付する。資料とボタンの両方にタスク ID と承認 ID の先頭 8 文字を表示する。
5. 承認は**その 1 回の呼び出しにだけ有効**で、引数のハッシュに結び付ける。承認後に引数が変わったら無効。
   - 引数のハッシュには、承認要求に添えたファイルの中身のハッシュも含める。承認後にすり替わったら無効。
   - 引数を省略して表示するときは、省略のない全文を承認要求に持たせる(`full_text`)。Adapter は、承認者に見える形で添え、添えられなければ拒否する(2.3 節)。
6. タイムアウト(既定 300 秒)、拒否は実行しない。期限は core でも確かめ、Adapter が期限後に承認を返しても timeout にする。タスクの取り消しを Adapter が握りつぶしても、実行しない。
7. 承認の要求、結果、承認者はすべて監査ログに残す。

L1 の通知に失敗した場合は実行せず、実行しなかったことを監査ログに残す。

LLM に提供していないツールの呼び出しは、表にあっても L4 にする。1 回の応答の上限を超えた呼び出しは実行せず、監査ログと本文ログに残す。ツールを実行した事実と結果は、直後にタスクが取り消されても、両方の記録に残す。

### 4.3 シェル系の追加検査

SSH などシェルに渡す文字列は、レベルの判定とは別に `SafetyChecker`(`validator.py` の移植)を通す。

- ブラックリスト(`sudo`、`shutdown`、`reboot`、`dd`、`mkfs`、`systemctl` など)は許可リストより優先して拒否(L4)。
- 危険パターン(`rm -rf` 系、デバイスへの `dd`、フォークボム)を正規表現で拒否(L4)。元の文字列と、引用符を解いた後の語の両方を調べる。
- リダイレクトで始まるコマンド(前に fd 番号があるものを含む)と、`$'...'`・`$"..."` の引用は拒否する(L4)。
- `|`、`&&`、`||`、`;` で分割して、各セグメントを個別に検査する。
- コマンド置換(`` ` ``、`$()`)は即ブロック(L4)。
- 移植元より厳しくし、改行と制御文字、先頭の環境変数の代入、別のコマンドを起動するもの(`env`、`bash`、`xargs` など)も拒否する(L4)。リダイレクトを含むものは、読み取り系として扱わない。
- 読み取り系の許可リストに載っていても、機密ファイルの読み取り(秘密鍵、`.env` など)を避けるため、**パスのブラックリスト**も併用する(M3 の設計時に詳細化)。

### 4.4 監査(2 層)

全インスタンス共通の仕組みで、設定でオフにはできない(v0.1 の `log_prompts` は廃止)。

#### 層 1: 監査ログ(長期、既定 1 年、追記専用、ハッシュチェーン)

- 「だれが、いつ、どこで、何を、どんな承認で、結果はどうだったか」を残す。本文は残さない。
- 記録する項目:
  - 時刻、インスタンス名、主体(基盤付き ID と `name`)、チャンネル、タスク ID
  - イベント種別: `access_denied`、`task_submitted`、`tool_call`、`approval_requested`、`approval_granted`、`approval_denied`、`approval_timeout`、`approval_unavailable`、`task_cancelled`、`config_changed`、`llm_preset_used`、`cloud_llm_approved`、`bodylog_viewed` など
  - ツール名、**承認レベル**、**承認者**、結果の状態(成功、失敗、拒否、タイムアウト)、所要時間
  - **平文で残すもの**: ツールの引数のうち**対象を示すもの**(ファイルのパス、URL、SSH コマンド、外部へ送る検索クエリ)
  - **ハッシュで残すもの**: 人の入力本文、LLM の回答、書き込む内容、実行するコード、memory の検索語(外部へ出ず、個人の内容が入りやすいため。全文は本文ログに残る)
  - 添付は、ファイル名、サイズ、ハッシュだけ
- **ハッシュの作り方**: 短い入力は、通常の SHA-256 だと総当たりで元の文が推測できるため、インスタンスごとの秘密鍵(`audit.hmac_key_env`)を使った **HMAC-SHA256** にする(9.3 節。採用済み)。
- **ハッシュチェーン**: 各行に `prev_hash` を持たせ、`hash = SHA256(prev_hash || 行の正規化した内容)` とする。途中の行の改ざん、削除を検出できる。`tsumugi audit verify` で検証する。検証は DB を読み取り専用で開き、1 つの読み取りトランザクションで読むので、bot の動作中でも実行できる(その時点までに確定した行が対象)。
- **保存期間の整理**: 期限を過ぎた行を削除するときは、削除した最後の行のハッシュを「チェックポイント」行として残し、以降のチェーンが検証できるようにする。
- 先頭ハッシュを外部(別ホスト、JSON Lines の外部出力など)に定期的に出力できるようにする(DB ごと差し替えられた場合の検知用。オプション)。
- 秘密情報(トークン、API キー)は書かない。SSH コマンドや URL に秘密が含まれる可能性があるため、既知のパターンはマスクする。長い値は、マスクしてから切り詰める。

#### 層 2: 本文ログ(短期、既定 90 日で自動削除)

- 指示、添付、LLM の回答、ツールの引数と結果の**全文**を残す(障害の調査、再現、利用者の問い合わせ対応用)。
- **閲覧は admin のみ**(`/tg bodylog <task_id>`。結果は実行者にだけ見える形で返す)。**閲覧そのものを監査ログ(`bodylog_viewed`)に残す**(だれが、どのタスクを、いつ見たか)。
- 期限(`bodylog.retain_days`、既定 90)を過ぎたものは、定期ジョブで自動的に削除する。
- 保存先は監査ログと別の SQLite ファイル(`bodylog.db`)と、添付の実体ファイル。削除と権限の管理を分けやすくするため(9.3 節。採用済み)。
- **lab ではメンバーに記録していることを知らせる**(`bodylog.notify_members: true`)。初回の利用時と、チャンネルの案内文に「指示と回答を 90 日間記録し、admin が閲覧できる」旨を表示する。
- 本文ログに秘密が入りうることは避けられないため、保存先ディレクトリのパーミッションを絞り、バックアップの扱いに注意する。

### 4.5 lab の厳しい既定値

- ツールの承認レベルは全インスタンス共通。lab だけ緩める・厳しくする設定はないが、`allow_self_approval: false` により、L3 は**依頼者以外の admin の承認が必須**になる(これが lab の主な違い)。
- 資格のある admin がいない L3 は拒否され、admin 全員に DM される。
- クラウド LLM は、admin が許可したタスクだけ。自動フォールバックは無効。
- 本文ログの閲覧は admin のみで、閲覧は監査に残る。メンバーに記録を告知する。
- 履歴は**ユーザー × スレッド単位**で分離する。ほかの人の履歴を LLM に渡さない。
- 作業ディレクトリと memory は、全インスタンス共通でユーザーごとに分離される(5 章)。
- `/model`(既定プリセットの変更)、`/restart`、`bodylog`、`audit` は admin のみ。
- ユーザーごとのキュー上限と添付の上限を設ける。

### 4.6 クラウド LLM の扱い

- プリセットに `cloud: true` を付けると、そのプリセットは外部サービスへ内容(指示、添付、ツール結果)を送る。
- `llm.cloud_requires_admin_approval: true`(lab の既定)のインスタンスでは、cloud のプリセットを選んだタスクは、**開始前に admin の承認(L3 と同じ資格判定)** を受ける。承認は**そのタスクだけ**に有効で、承認の事実は監査ログ(`cloud_llm_approved`)に残す。
- 自動フォールバック(ローカルが失敗したら cloud へ切り替える動作)は、`allow_cloud_fallback: true` のインスタンスだけ。lab では常に無効。
- cloud のタスクでは、ツール結果(例: ファイルの内容)も外部に送られる。承認ボタンにその旨を表示する。
- admin の承認が必要なクラウドのタスクでは、**承認まで外部へ何も送らない**。承認要求には、指示の全文と添付の実体(PDF は抽出したテキストも)を持たせる。**過去の会話は送らない**(承認者が内容を確認できないため)。
- 自動フォールバックは、`llm.fallback_preset` を指定した場合だけ。次の場合は切り替えない: クラウドに admin の承認が必要なインスタンス、ツールを 1 回でも呼んだ後、画像があって行き先が非対応。切り替える前にチャットに表示し、表示できなければ切り替えない。
- OpenAI 互換のプロバイダは、環境変数のプロキシを使わず、リダイレクトを追わない。外部のサービスを指す場合は、プリセットに `cloud: true` を付ける(設定からは判別できない)。

### 4.7 脅威モデル(簡易)

| 脅威 | 対策 |
|---|---|
| 許可外のユーザーによる操作 | 許可リスト、チャンネル制限、拒否の監査 |
| プロンプトインジェクション(添付、取得した Web ページ、ファイルの中身から、LLM に危険なツールを呼ばせる) | ツールごとの承認レベル(書き込み・実行は L2/L3)、承認画面に引数やコードの全文を表示、一覧にないツールは L4、ツール結果を「データ」として扱うシステムプロンプト |
| **fetch / 検索による外部送信**(LLM が機密を URL やクエリに載せて外部へ送る) | fetch は共通の許可ドメインリスト内だけ L1、**リスト外は L3**。https のみ、IP 直指定とプライベートアドレスの拒否(SSRF 対策)、リダイレクトごとの再判定、クエリ文字列の長さ上限。実行した URL は監査ログに平文で残す。検索クエリも平文で残し、チャットに表示する(L1) |
| L2 での「読まずに承認ボタンを押す」 | 承認画面にコードの全文を出す。コードはコンテナ内(ネットワーク遮断、作業ディレクトリのみ)で実行し、承認を誤っても被害を限定する |
| 承認の使い回しや引数のすり替え | 承認を 1 回の呼び出しと引数ハッシュに結び付ける。write_file は実行直前にレベルを再判定 |
| 依頼者による自己承認(lab) | `allow_self_approval: false`。資格のある admin がいなければ拒否して admin に DM |
| **他人の記憶やファイルの混在**(lab で memory や作業ディレクトリが共有される) | **ユーザーごとの分離を全インスタンス共通の仕組みとする**(5 章)。memory は 1 ファイルを共有せず、ユーザーごとに別ファイル・別プロセスで起動する |
| 作業ディレクトリ外へのアクセス | ユーザーごとの許可ディレクトリ、`SafetyChecker.check_path`(`..`、シンボリックリンクの検査) |
| コード実行からのホスト侵害 | コンテナ内で実行。ネットワーク遮断、作業ディレクトリのみマウント、CPU・メモリ・時間の上限、非 root、`cap-drop ALL`(6.4 節) |
| Docker ソケット経由のホスト奪取 | bot 本体のコンテナにはソケットを渡さない。ソケットは専用の `sandbox` サービスにだけ渡し、rootless を使う(7.3 節) |
| 秘密情報の漏えい | 環境変数参照、ログのマスク、`.gitignore`、設定ファイルに秘密を書かない |
| **公開リポジトリへの秘密・研究室の情報の混入**(トークン、実際の ID・ホスト名・ドメイン、データ、コミットの作者情報) | 実際の設定と秘密をリポジトリの外に置く(3.5 節)、`.gitignore` と `.dockerignore`、pre-commit(gitleaks とダミー値の検査)、CI の同じ検査とマージ禁止、GitHub の secret scanning と push protection、混入時の手順(7.4 節)、コミットの作者メールに GitHub の noreply アドレスを使う |
| 本文ログからの漏えい、admin による覗き見 | admin のみ閲覧、閲覧を監査に記録、90 日で自動削除、メンバーへの告知 |
| 他インスタンスのデータへのアクセス | コンテナ分離、`data_dir` のボリューム分離、別々の bot トークン |
| 過負荷、暴走 | キュー上限、`max_awaiting`、タスクのタイムアウト、LLM の最大反復回数、強制終了 |
| MCP サーバーの更新による意図しないツールの追加 | レベル表にないものは L4(ワイルドカードなし)、版と依存を固定してイメージに入れる、公開ツールの記録と CI・起動時の突き合わせ |

---

## 5. 永続化とユーザーごとの分離

### 5.1 SQLite(aiosqlite)

- インスタンスごとに、`<data_dir>/tsumugi.db`(キュー、履歴、設定、承認、監査ログ)と、`<data_dir>/bodylog.db`(本文ログ)を使う。WAL モードにして、外部キーを有効にする。
- アクセスは `Store` 層に集約し、`aiosqlite` を使う。
- 書き込みの途中でタスクが取り消されても、接続はトランザクションの外に戻す(BEGIN、COMMIT、ROLLBACK は完了を待ってから、取り消しを呼び出し元に伝える)。
- マイグレーションは**自前の簡単なもの**:`migrations/0001_init.sql` のように番号付きの SQL ファイルを置き、`schema_meta.version` と比較して、未適用のものを順に、1 つのトランザクションで適用する。ダウングレードは行わない。起動時に自動で適用し、`tsumugi migrate` でも実行できる。適用前にバックアップを取る。
- バックアップは、オンラインバックアップ API で取る(運用手順は M3)。

### 5.2 テーブル案

| テーブル | 主な列 | 用途 |
|---|---|---|
| `schema_meta` | `version` | スキーマのバージョン |
| `tasks` | `id`, `principal`, `platform`, `channel_id`, `thread_id`, `preset`, `status`(`queued/running/awaiting_approval/done/failed/cancelled/killed/interrupted`), `created_at`, `started_at`, `finished_at`, `position`, `payload`(指示の本文。終了時に消す), `ack_message_id` | タスクキュー(再起動時に `queued` を復元。`running` と `awaiting_approval` は `interrupted`) |
| `conversations` | `id`, `platform`, `channel_id`, `thread_id`, `principal`, `isolation_key` | 履歴の分離単位(user または user_thread) |
| `messages` | `id`, `conversation_id`, `role`, `content`, `tool_name`, `created_at` | 会話履歴(件数で整理する) |
| `settings` | `scope`(`instance` / `user:<principal>`), `key`, `value`, `updated_by`, `updated_at` | 実行中に変えられる設定(既定プリセットなど。変更は監査に残す) |
| `approvals` | `id`, `task_id`, `tool_name`, `level`, `args_hash`, `requester`, `approver`, `decision`, `requested_at`, `decided_at` | 承認の記録 |
| `audit_events` | `id`, `ts`, `event`, `principal`, `platform`, `channel_id`, `task_id`, `tool_name`, `level`, `approver`, `detail_json`, `status`, `prev_hash`, `hash` | 監査ログ(層 1。追記専用) |
| `audit_checkpoints` | `id`, `purged_until`, `last_hash` | 保存期間の整理後のチェーン検証用 |
| `body_records`(`bodylog.db`) | `id`, `task_id`, `principal`, `kind`(`prompt/attachment/reply/tool_args/tool_result`), `content` または `blob_path`, `created_at`, `expires_at` | 本文ログ(層 2。期限で自動削除) |

### 5.3 ユーザーごとの分離(全インスタンス共通の仕組み)

レベルとは別の、**仕組みとしての分離**。インスタンスの設定では切り替えられない。

| 対象 | 分離の方法 |
|---|---|
| filesystem の作業ディレクトリ | `<data_dir>/workspace/<principal の安全な名前>/`(例: `discord_0000000000000000003`)。filesystem MCP サーバーを**ユーザーごとに別プロセス**で起動し、許可ディレクトリをそのユーザーの作業ディレクトリ 1 つだけにする。 |
| memory | memory MCP サーバーを**ユーザーごとに別プロセス**で起動し、`MEMORY_FILE_PATH` を `<data_dir>/memory/<principal>.json` にする。1 インスタンス 1 ファイルを共有しない(レビュー指摘:lab で他人の記憶が混ざる)。 |
| code-interpreter | そのユーザーの作業ディレクトリだけをコンテナにマウントする。 |
| 履歴 | `history.isolation`: personal/research は `user`、lab は `user_thread`(ユーザー × スレッド)。 |
| 添付 | 作業用の保存はしない(メモリ上で処理し、本文ログにだけ残す)。 |

- `MCPManager` は、`scope: per_user` のサーバーを、ユーザーの初回利用時に起動し、一定時間(例: 15 分)使われなければ停止する(プロセス数の増加を抑える)。同時に起動するユーザー別プロセスの上限も設ける。
- 分離の検証(テスト 7.2 節)を重視する。ほかのユーザーのパスを指定しても、アクセスできないこと。
- 設定の `${user_workspace}`、`${user_memory_file}` は、ユーザーごとの実パスに展開される。
- ツールの一覧(説明、スキーマ)は、利用者ごとのプロセスから取り、利用者ごとに持つ。レベル表との突き合わせの警告は、サーバーの初回起動時に出す。
- サーバーは監督プロセス(`core/mcp_supervisor.py`)の下で起動し、サーバーが終了したらプロセスグループごと止める(子孫を残さない)。サーバーが落ちたことは接続の終了で検出し、次の呼び出しで起動し直す。
- 呼び出しが失敗、時間切れ、取り消しになったプロセスは、新しい呼び出しには使わず、実行中のほかの呼び出しが終わってから止める。ユーザー別のプロセスは、止まるまで呼び出し元に戻らない(同じユーザーの書き込みロックを保つ)。10 秒で止まらなければ強制終了する。
- `tsumugi run` は、`PR_SET_DUMPABLE=0` にして、同じ uid の子プロセスが `/proc` から親の環境変数を読めないようにする。MCP サーバーは bot と同じ uid なので、`data_dir` の読み書きは防げない(使うサーバーは信頼できるものに限る)。

### 5.4 設計上の注意

- 設定ファイル(YAML)は「起動時の固定設定」、`settings` テーブルは「実行中に変更できる値」と役割を分ける。
- 本文を DB ではなくファイルに置く場合、パスだけを DB に持つ(DB の肥大化を避ける)。
- 監査ログには、アプリケーションからは `INSERT` だけを行う(`DELETE` は保存期間の整理ジョブだけ)。

---

## 6. ディレクトリ構成案と主要インターフェース

### 6.1 ディレクトリ構成案

```
tsumugi/
├── README.md
├── LICENSE                          # MIT(M0 で追加。著作権者名と年は作成時にオーナーが指定)
├── SECURITY.md                      # 脆弱性の報告先、秘密が入ったときの手順への案内
├── pyproject.toml
├── uv.lock
├── .gitignore                       # 実際の設定、.env、data/、*.db、秘密鍵、.claude/ などを除外(3.5 節)
├── .dockerignore                    # 同上(イメージに入れない)
├── .pre-commit-config.yaml          # gitleaks、ダミー値の検査、ruff など(7.4 節)
├── .gitleaks.toml                   # gitleaks の設定(誤検出の除外は理由付きで最小限に)
├── .github/
│   ├── workflows/ci.yml             # ruff、型検査、pytest、gitleaks、ダミー値の検査、Docker の検査
│   └── CODEOWNERS                   # policy/、scripts/、.github/ の変更はオーナーのレビュー必須
├── Dockerfile
├── compose.yaml                     # インスタンスごとに 1 サービス + sandbox。ホスト側のパスは環境変数で受ける
├── THIRD_PARTY_LICENSES.md          # イメージに含まれる第三者のソフトウェアのライセンス
├── mcp-servers/                     # イメージに入れる MCP サーバー(版を固定。本体の依存とは別)
│   ├── node/                        # package.json、package-lock.json
│   ├── python/                      # pyproject.toml、uv.lock
│   └── tools.json                   # 固定した版の公開ツールの記録
├── configs/                         # *.example.yaml だけを置く(実際の設定はリポジトリの外)
│   ├── personal.example.yaml
│   ├── research.example.yaml
│   └── lab.example.yaml
├── policy/                          # 全インスタンス共通(イメージに含める)
│   ├── tool_levels.yaml             # ツールの承認レベル表
│   ├── fetch_allowlist.yaml         # fetch の許可ドメイン
│   └── ssh_readonly.yaml            # SSH の読み取り系コマンド許可リスト(M3 以降)
├── prompts/
│   └── system.yaml                  # aoi-project の prompts.yaml を移植
├── docs/
│   ├── DESIGN.md
│   ├── INCIDENT.md                  # 秘密が入ったときの手順(7.4 節。M0 で作成)
│   └── SMOKE_TEST.md                # Discord の実機確認
├── scripts/
│   ├── backup.sh                    # SQLite のオンラインバックアップ
│   ├── check_examples.py            # example 設定・docs のダミー値検査(7.4 節)
│   ├── check_docker.sh              # ビルドしたイメージの検査(CI と同じ)
│   ├── compose.check.yaml           # その検査で compose.yaml に重ねる上書き
│   ├── check_mcp_tools.py           # MCP サーバーの公開ツールと記録の突き合わせ
│   └── allowed_domains.txt          # 例や docs に書いてよいドメイン(example.com と、policy の許可ドメインなど)
├── sandbox/                         # code-interpreter 用のコンテナイメージと runner
│   ├── Dockerfile
│   └── runner/
├── src/tsumugi/
│   ├── cli.py                       # `tsumugi run|check-config|migrate|audit verify`
│   ├── app.py                       # インスタンスの組み立て(DI)
│   ├── config/
│   │   ├── models.py                # pydantic の設定モデル
│   │   ├── loader.py                # YAML 読み込み、環境変数の解決
│   │   └── profiles.py              # personal / research / lab の既定値(4 項目)
│   ├── core/
│   │   ├── types.py                 # InboundMessage、Principal、ToolCall など
│   │   ├── dispatcher.py
│   │   ├── commands.py              # /tg のサブコマンド
│   │   ├── auth.py                  # Authorizer(ユーザー、ロール、コマンド)
│   │   ├── levels.py                # ToolLevels と resolver(fetch / fs_write / ssh)
│   │   ├── approval.py              # ApprovalService
│   │   ├── gate.py                  # ToolGate(ツール実行の唯一の入口)
│   │   ├── policy.py                # policy/ の読み込みと、mcp.servers との突き合わせ
│   │   ├── isolation.py             # ユーザーごとのパスと履歴の分離単位
│   │   ├── safety.py                # SafetyChecker(validator.py の移植)
│   │   ├── queue.py                 # TaskQueue(awaiting_approval のスロット解放を含む)
│   │   ├── agent.py                 # AgentLoop
│   │   ├── runner.py                # 1 タスクの実行(添付、クラウドの承認、履歴、回答の送信)
│   │   ├── llm/
│   │   │   ├── base.py              # LLMProvider Protocol
│   │   │   ├── openai_compat.py     # Ollama / vLLM / LM Studio / OpenAI など
│   │   │   ├── gemini.py            # 種類ごとの追加実装(Claude なども同様)
│   │   │   └── presets.py           # PresetRegistry
│   │   ├── mcp_manager.py           # MCPManager(per_user スコープ対応)
│   │   ├── mcp_supervisor.py        # MCP サーバーの監督(子孫を残さない)
│   │   ├── tools/
│   │   │   ├── __init__.py          # Toolbox(MCP と内蔵ツールをまとめる)
│   │   │   ├── sysinfo.py           # 内蔵ツール(CPU・GPU・メモリ)
│   │   │   └── fetch_guard.py       # 内蔵の fetch(リダイレクトの再判定、接続先の IP の固定)
│   │   ├── attachments.py
│   │   ├── pdf_worker.py            # PDF のテキスト抽出(別プロセス)
│   │   ├── audit.py                 # AuditLog(ハッシュチェーン)
│   │   ├── bodylog.py               # BodyLog(期限削除、閲覧の監査)
│   │   ├── prompts.py
│   │   └── store/
│   │       ├── db.py                # aiosqlite の接続、トランザクション
│   │       ├── migrate.py           # 自前のマイグレーション
│   │       ├── migrations/          # 0001_init.sql ...(tsumugi.db)
│   │       ├── bodylog_migrations/  # 0001_init.sql ...(bodylog.db)
│   │       └── repos.py
│   └── adapters/
│       ├── base.py                  # Adapter Protocol
│       ├── discord/
│       │   ├── adapter.py
│       │   ├── views.py             # 承認ボタン(ConfirmView を移植)
│       │   └── formatting.py
│       └── slack/                   # M2(任意)
└── tests/
    ├── unit/
    ├── adapters/
    ├── integration/
    └── fakes/                       # FakeAdapter、FakeLLM、FakeMCP
```

### 6.2 主要インターフェース(型シグネチャの例)

実装ではなく、境界の形を示すスケッチ。

```python
# core/types.py
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable, Literal, Protocol

PrincipalId = str  # "discord:123"

class Level(IntEnum):
    L0 = 0   # 自動
    L1 = 1   # 通知
    L2 = 2   # 本人確認
    L3 = 3   # admin 承認
    L4 = 4   # 禁止

@dataclass(frozen=True)
class Attachment:
    filename: str
    size: int
    content_type: str | None
    fetch: Callable[[], Awaitable[bytes]]     # 取得は遅延させる

@dataclass(frozen=True)
class InboundMessage:
    platform: str                             # "discord" など
    principal: PrincipalId
    channel_id: str
    thread_id: str | None
    message_id: str
    text: str
    attachments: list[Attachment] = field(default_factory=list)
    command: str | None = None                # /tg のサブコマンド("ai", "queue", ...)
    args: dict[str, Any] = field(default_factory=dict)   # preset など
    guild_id: str | None = None               # 許可ギルドとの照合に使う
    is_dm: bool = False

@dataclass(frozen=True)
class ToolCall:
    server: str
    name: str                                 # "filesystem.write_file"
    arguments: dict[str, Any]

@dataclass(frozen=True)
class ToolContext:                            # ツール呼び出しを行うタスクの文脈
    task_id: str
    requester: PrincipalId
    platform: str
    channel_id: str
    thread_id: str | None = None
    cloud: bool = False
    is_dm: bool = field(kw_only=True)         # DM では、承認の資格者は依頼者本人だけ

@dataclass(frozen=True)
class MessageRef:
    platform: str
    channel_id: str
    message_id: str
    thread_id: str | None = None
```

```python
# adapters/base.py
class Adapter(Protocol):
    platform: str
    max_message_chars: int

    async def start(self, handler: "InboundHandler") -> None: ...
    async def stop(self) -> None: ...
    async def send(self, channel_id: str, text: str, *, thread_id: str | None = None) -> MessageRef: ...
    async def edit(self, ref: MessageRef, text: str) -> None: ...
    async def send_file(self, channel_id: str, filename: str, data: bytes, *,
                        thread_id: str | None = None, caption: str | None = None) -> MessageRef: ...
    async def send_dm(self, principal: PrincipalId, text: str) -> bool: ...      # 失敗したら False
    async def send_dm_file(self, principal: PrincipalId, filename: str, data: bytes) -> bool: ...
    async def request_approval(self, channel_id: str, request: "ApprovalRequest", *,
                               eligible: frozenset[PrincipalId],
                               thread_id: str | None = None) -> "ApprovalResult": ...
    def mention(self, principal: PrincipalId) -> str: ...

class InboundHandler(Protocol):
    async def __call__(self, msg: InboundMessage) -> None: ...
```

```python
# core/levels.py
@dataclass(frozen=True)
class LevelDecision:
    level: Level
    reason: str                               # 監査用("fetch: domain not in allowlist" など)

class ToolLevels:
    def normalize(self, call: ToolCall, *, workspace: "Path") -> ToolCall: ...   # パスを絶対パスにする
    def resolve(self, call: ToolCall, *, workspace: "Path") -> LevelDecision: ...
    # 表にない → L4。resolver が失敗 → L4(または上位のレベル)
    def known_tools(self) -> set[str]: ...

# core/approval.py
@dataclass(frozen=True)
class ApprovalRequest:
    task_id: str
    requester: PrincipalId
    call: ToolCall
    level: Level
    summary: str                              # 引数の要約。code-interpreter はコード全文
    args_hash: str                            # 引数と files の中身に結び付く
    timeout_sec: int
    full_text: str | None = None              # summary で省略した場合の全文
    files: tuple["ApprovalFile", ...] = ()    # 承認者に見せるファイル(filename, data)

@dataclass(frozen=True)
class ApprovalResult:
    decision: Literal["approved", "denied", "timeout", "unavailable"]
    approver: PrincipalId | None

class ApprovalService:
    def eligible_approvers(self, level: Level, requester: PrincipalId, *, platform: str,
                           is_dm: bool) -> frozenset[PrincipalId]: ...
    # L2: {requester} / L3: admins(allow_self_approval が false なら requester を除く)
    # DM では、そのうち requester だけ
    async def handle(self, adapter: Adapter, context: ToolContext, req: ApprovalRequest, *,
                     slots: "TaskSlots | None" = None) -> ApprovalResult: ...
    def consume(self, approval_id: str, call: ToolCall, *, context: ToolContext, level: Level) -> bool: ...
    # L3 で資格者が空 → "unavailable" を返し、admin 全員に send_dm
```

```python
# core/auth.py
@dataclass(frozen=True)
class AccessResult:
    allowed: bool
    role: Literal["admin", "member"] | None
    reason: str | None = None

class Authorizer:
    def check_access(self, msg: InboundMessage) -> AccessResult: ...
    def check_command(self, role: str, command: str) -> bool: ...
    def admins(self) -> frozenset[PrincipalId]: ...
```

```python
# core/llm/base.py
@dataclass(frozen=True)
class Preset:
    name: str
    provider: str
    model: str
    cloud: bool = False
    vision: bool = False
    timeout_sec: float | None = None

class LLMProvider(Protocol):                  # openai_compat / gemini / (anthropic ...) を種類ごとに実装
    kind: str
    async def chat(self, messages: list["LLMMessage"], tools: list["ToolSpec"], *,
                   model: str, timeout_sec: float | None = None) -> "LLMReply": ...

class PresetRegistry:
    def get(self, name: str | None) -> Preset: ...            # None なら既定
    def check_usable(self, preset: Preset, *, has_images: bool) -> None: ...   # vision でないプリセットに画像は渡さない
    # cloud のプリセットの承認要否は ApprovalService 側で判定する
```

```python
# core/mcp_manager.py
class MCPManager:
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def list_tools(self, principal: PrincipalId) -> list["ToolSpec"]: ...  # レベル表にあるものだけ LLM に見せる(L4 は見せない)
    async def call(self, principal: PrincipalId, call: ToolCall, *, timeout_sec: float) -> "ToolResult": ...
    # scope: per_user のサーバーは (principal, server) ごとにプロセスを起動し、アイドルで停止

# core/queue.py
class TaskQueue:
    async def submit(self, msg: InboundMessage, preset: str, *, ack=None) -> "Job": ...
    async def cancel(self, task_id: str, by: PrincipalId) -> "Outcome": ...    # ok / not_found / forbidden / wrong_state
    async def defer(self, task_id: str, by: PrincipalId) -> "Outcome": ...
    async def kill_running(self, by: PrincipalId) -> list[str]: ...            # 実行中をすべて。admin だけ
    def list_jobs(self) -> list["Job"]: ...
    def start(self, runner: Callable[["Job"], Awaitable[None]]) -> None: ...
    async def stop(self) -> None: ...                                          # 実行中は interrupted、待機中は残す
    def release_slot(self, task_id: str) -> None: ...         # 承認待ちに入るときに呼ぶ
    async def reacquire_slot(self, task_id: str) -> None: ... # 承認後、待機列の先頭からスロットを待つ
    async def recover(self, allow: Callable[[InboundMessage], bool]) -> list["Job"]: ...  # interrupted にしたもの

# core/audit.py / core/bodylog.py
class AuditLog:
    async def record(self, event: str, *, principal: PrincipalId | None = None, task_id: str | None = None,
                     tool: str | None = None, level: Level | None = None, approver: PrincipalId | None = None,
                     status: str | None = None, plain: dict[str, Any] | None = None,
                     hashed: dict[str, bytes | str] | None = None) -> None: ...
    # plain は対象を示す引数(パス、URL、SSH コマンド)、hashed は本文類。HMAC を取って保存
    async def verify(self) -> bool: ...
    async def purge_expired(self) -> int: ...

class BodyLog:
    async def write(self, task_id: str, kind: str, content: bytes | str) -> None: ...
    async def read(self, task_id: str, *, viewer: PrincipalId) -> list["BodyRecord"]: ...   # 閲覧を AuditLog に記録
    async def purge_expired(self) -> int: ...
```

### 6.3 制御コマンド(案)

スラッシュコマンドは 1 本にまとめる。既定名は `/tg`(`instance.command_name` で変更可)。メンションや専用チャンネルへの投稿でも `ai` と同じ動作をする。

| コマンド | 内容 | 必要なロール |
|---|---|---|
| `/tg ai <prompt> [preset:<名前>] [file:<添付>]` | 指示を投入。`preset` でプリセットを手動で選ぶ(例: `/tg ai --preset heavy ...` と書いたときと同じ。Discord ではオプション名 `preset` として入力し、メッセージ形式の呼び出しでは `--preset heavy` と書く) | member |
| `/tg queue` | 実行中、承認待ち、待機中を表示 | member |
| `/tg cancel <id>` | 待機中・承認待ちのタスクを取り消す(自分のものだけ。admin は全員分) | member / admin |
| `/tg defer <id>` | 待機中のタスクを末尾へ | member / admin |
| `/tg kill` | 実行中のタスクを強制終了 | admin |
| `/tg model [<preset>]` | 既定プリセットの確認と変更(`/tg model heavy`) | 確認: member、変更: admin(全プロファイル) |
| `/tg history clear` | 自分の履歴を削除 | member |
| `/tg bodylog <task_id>` | 本文ログの閲覧(監査に記録) | admin |
| `/tg audit [...]` | 直近の監査ログの要約 | admin |
| `/tg restart` | プロセスの再起動 | admin |

決まり:

- Adapter は、サブコマンドの引数を `InboundMessage.args` に入れる: `ai` は `{preset?}`、`cancel`・`defer`・`bodylog` は `{task_id}`、`history` は `{action: "clear"}`、`model` の確認は `{}`、変更は `{preset}`(`model` は `args` が空でなければ admin が必要)。ほかは `{}`。
- メッセージ形式の呼び出しでは、先頭の `--preset <名前>` を読む。
- `history clear` は、自分の履歴をすべてのスレッドについて削除する。実行中のタスクの分も書き戻さない。
- `kill` は、実行中のタスクをすべて止める。
- `bodylog` と `audit` の結果は、実行した本人の DM に送る。
- `restart` は正常終了し(終了コード 3)、再起動はコンテナの `restart: unless-stopped` に任せる。
- 許可していない人には、既定では何も返さない(`auth.deny_response`)。

---

## 7. 技術スタック、デプロイ、テスト方針

### 7.1 技術スタック

| 項目 | 選定 | 備考 |
|---|---|---|
| 言語 | Python 3.14 以上 | `asyncio` ベース。決定の理由は 9.1 節の #22 |
| パッケージ管理 | uv、`pyproject.toml`、`uv.lock` | |
| Discord | `discord.py` | `app_commands` のグループで `/tg` を実装、`ui.View` |
| Slack(任意・M2) | `slack-bolt`(Socket Mode) | 必要になってから |
| MCP | `mcp`(公式 Python SDK、stdio クライアント) | |
| LLM | OpenAI 互換 API は 1 実装(`httpx` で直接、または `openai` SDK)、Gemini は `google-genai`。Claude などは種類ごとに追加 | プロバイダの抽象で統一し、Gemini を特別扱いしない |
| 設定 | `pydantic` v2、`pyyaml` | |
| DB | `aiosqlite` | 自前の簡単なマイグレーション |
| 添付 | PDF のテキスト抽出(`pypdf` など)、画像は LLM(vision プリセット)へ渡す | |
| テスト | `pytest`、`pytest-asyncio`、`pytest-cov`、`freezegun` | |
| 静的解析 | `ruff`、`mypy`(strict) | |
| CI | GitHub Actions(ruff、型検査、pytest、gitleaks、ダミー値の検査) | 公開リポジトリなので Actions は無料枠の制約が小さい。7.4 節 |
| 秘密・ダミー値の検査 | `pre-commit`、`gitleaks`、自作の `scripts/check_examples.py` | 7.4 節 |
| 配備 | Docker Compose(インスタンスごとに 1 コンテナ) | 7.3 節 |

### 7.2 テスト方針

- **core はチャット基盤なしでテストする**。`FakeAdapter`(送信内容を記録し、承認ボタンの押下をテストから注入できる)、`FakeLLM`、`FakeMCP` を `tests/fakes/` に置く。
- ユニットテストの重点:
  - `ToolLevels`: 表の全エントリ、表にないものが L4、resolver(fetch のドメイン判定、リダイレクト、IP 直指定、`https` 以外、write_file の新規/上書き、判定時と実行時の差、SSH のセグメント分割)。**レビュー指摘の再発防止として、「edit_file、move_file、create_directory、SSH が承認なしで通る」設定が作れないこと**を確認する。
  - `ApprovalService`: L2 は本人のみ、L3 の資格判定、`allow_self_approval` の true/false、資格者ゼロで拒否と DM、タイムアウト、引数の変更で承認が無効になること、DM の失敗時のフォールバック。
  - `TaskQueue`: 順序、取消、後回し、強制終了、再起動時の復元、**承認待ちでスロットが解放され次のタスクが進むこと**、承認後に待機列の先頭へ戻ること、`max_concurrent` > 1 の動作、`max_awaiting`。
  - ユーザーごとの分離: ほかのユーザーのパス・memory にアクセスできないこと、`..` やシンボリックリンク、memory が混ざらないこと、ユーザー別プロセスのアイドル停止。
  - 監査: ハッシュチェーンの検証、改ざん・欠落の検出、チェックポイント、平文とハッシュの区分(本文が平文で入っていないこと)、HMAC。
  - 本文ログ: 期限削除、閲覧が監査に記録されること、admin 以外は読めないこと。
  - LLM: プリセットの解決、`cloud` の承認、lab で自動フォールバックしないこと、vision でないプリセットに画像を渡さないこと。
  - `SafetyChecker`: `validator.py` の既存ケースを移植し、コマンド置換、パイプ、ブラックリストの優先、パストラバーサルを追加。
  - 設定の検証(3.4 節)、マイグレーション(空の DB から最新まで、途中の版から最新まで)。
- 結合テスト: 偽 Adapter から「メッセージ → 認可 → キュー → LLM → ツール → 承認 → 回答」を通す。インスタンスごとに別の `data_dir` を使い、混ざらないことも確認する。
- 回帰: 4.7 節の脅威(プロンプトインジェクション相当の入力で、L2/L3 のツールが承認なしに実行されないこと、fetch で許可外のドメインへ出られないこと)を、テストケースとして用意する。
- code-interpreter の実行: 実際にコンテナを起動する統合テスト(ネットワーク遮断、マウント範囲、時間・メモリの上限を確認する)は、Docker/Podman が使える環境でのみ実行するマークを付け、CI では専用のジョブで実行する。
- Adapter のテスト: SDK 呼び出しはモックにし、イベントの正規化、文字数超過時の添付への切替、承認ボタンのクリックの資格判定を検証する。実際の Discord へ接続する確認は、手動のスモークテスト手順として文書化する。
- CI: GitHub Actions で `ruff`、型検査、`pytest`(カバレッジ付き。`core/levels.py`、`core/approval.py`、`core/auth.py`、`core/audit.py`、`core/safety.py` は下限を高めに設定)に加えて、`gitleaks` とダミー値の検査(7.4 節)を実行する。さらに、イメージをビルドし、`compose.yaml` と同じ制限でネットワークを切ったコンテナの中で、`check-config`、`migrate`、MCP サーバーの起動とツール一覧の突き合わせを行う(`scripts/check_docker.sh`)。
- ダミー値の検査(`scripts/check_examples.py`)自体のテスト: 禁止パターン(17〜20 桁の ID、プライベート IP、許可外のドメインなど)を含む入力が失敗し、許可するダミー値(0 埋めの ID、`example.com` など)が通ることを、`tests/` で確認する。

### 7.3 デプロイ(Docker Compose)

- **インスタンスごとに 1 コンテナ**。`compose.yaml` に `tsumugi-personal`、`tsumugi-research`、`tsumugi-lab` のサービスを定義し、必要なものだけを起動する。
- 各サービスに、独自の設定ファイル(読み取り専用でマウント)、`data_dir` のボリューム(インスタンスごとに別)、環境変数(`.env` ファイルまたは Docker secrets)を渡す。**これらはすべてリポジトリの外に置く**(3.5 節)。`policy/` はイメージに含めるので、全インスタンスで同じ内容になる。
- `compose.yaml` は公開されるので、ホスト側のパスを直接書かず、環境変数で受ける。例(ダミーのパスのみ):

  ```yaml
  services:
    tsumugi-lab:
      image: tsumugi:latest
      command: ["tsumugi", "run", "--config", "/config/config.yaml"]
      env_file: ${TSUMUGI_LAB_DIR:?set TSUMUGI_LAB_DIR}/.env          # 例: /etc/tsumugi/lab/.env(リポジトリの外)
      volumes:
        - ${TSUMUGI_LAB_DIR}/config.yaml:/config/config.yaml:ro       # 実際の設定(リポジトリの外)
        - tsumugi-lab-data:/data                                      # データ(ボリューム。リポジトリの外)
      restart: unless-stopped
  volumes:
    tsumugi-lab-data: {}
  ```

  `TSUMUGI_LAB_DIR` などは、シェルの環境変数、またはリポジトリの外の Compose 用 `.env`(`docker compose --env-file`)で渡す。未設定のときは起動しない(`:?`)。
- 自動再起動は `restart: unless-stopped`(aoi-project の `run.sh` の役割)。
- コンテナは非 root(uid、gid とも 10001)で実行し、可能なら `read_only: true`(書き込みは `data_dir` と tmpfs だけ)、`cap_drop: [ALL]`、`no-new-privileges` を付ける。
- MCP サーバーは bot と同じコンテナで動かし、**版を固定してイメージの構築時に入れる**。実行時にはダウンロードしない。
  - npm のサーバー(filesystem、memory)は `mcp-servers/node/` の `package.json` と lockfile で `npm ci` する(integrity を検証。インストール時スクリプトは実行しない)。
  - Python のサーバー(wikipedia、duckduckgo)は `mcp-servers/python/` の `uv.lock` で、本体とは別の環境に入れる(ハッシュを検証。wheel だけを使う)。
  - 実行ファイルは `/opt/mcp/bin` に置いて PATH に入れ、設定の `command` で直接起動する。イメージには Node.js の本体だけを入れ、`npm`、`npx`、`uv`、`uvx`、`pip` は入れない。
  - 版の更新は Dependabot で追い、公開ツールの変化は CI で検出する(4.2 節)。
  - 乗っ取られた版を拾う危険を減らすため、依存を含めて公開から 7 日たった版だけを使う(uv は `exclude-newer`、npm は `.npmrc` の `min-release-age`、Dependabot は `cooldown`)。この基準は本体の依存(`uv.lock`)にも当てる。脆弱性の修正がこれより新しい版にあるときは、そのパッケージだけを例外にする(uv は `pyproject.toml` の `exclude-newer-package` に修正版の公開直後の日時と理由を書き、7 日たったら消す。npm は解決するときだけ `--min-release-age-exclude` を指定する)。公開された advisory はデータベースへの反映が遅れることがあるので、版を古くするときは、各リポジトリの advisory とリリースノートを確認する。
  - `/tmp` の `noexec`、`read_only`、`cap_drop` などの制限は、このために緩めない。
- fetch は内蔵実装なので、fetch 用の MCP サーバーは要らない。`policy/` と `prompts/` はイメージに含める。
- 含まれる第三者のソフトウェアとライセンスは `THIRD_PARTY_LICENSES.md` にまとめ、イメージにも入れる。イメージを配布する場合は、ライセンス本文を残す。
- ネットワークは、bot のコンテナから外へのアウトバウンドのみ(ポートの公開なし)。LLM の接続先(研究室の GPU サーバー)へ届くネットワークを指定する。

#### code-interpreter のコンテナとの関係

code-interpreter は、**別のコンテナ(Docker または Podman)の中で**コードを実行する。bot 本体のコンテナの中でコードを直接実行しない。

- **方式**: bot 本体のコンテナが、コンテナランタイム(ホストの Docker または Podman)に「兄弟コンテナ(sibling)」の起動を依頼する。コンテナの中にもう 1 つのランタイムを入れる方式(Docker-in-Docker)は使わない。
- **安全上の注意(最重要)**: bot 本体のコンテナに `/var/run/docker.sock` を渡すと、そのコンテナを奪った人はホストの root を奪えるのと同じになる(任意のコンテナを特権付きで起動できるため)。そこで:
  1. **bot 本体のコンテナには、ソケットを渡さない**。
  2. コンテナの起動を担う専用の小さなサービス(`sandbox` サービス。`sandbox/runner/`)だけがソケットを持ち、bot 本体とは内部ネットワークの狭い API(「固定のイメージで、指定された上限内のコードを実行し、標準出力・標準エラー・終了コードを返す」)でだけつながる。API は、イメージ名、マウント、ネットワーク設定、権限を呼び出し側から指定させない。
  3. **ホストのランタイムは rootless Podman(または rootless Docker)を第一候補**とし、専用の非特権ユーザーのソケットを使う。万一奪われても、ホストの root までは届かない。
  4. `sandbox` サービスはインスタンスごとに分ける(personal の runner が lab のデータをマウントできない)。
- **兄弟コンテナへのマウントの注意**: 兄弟コンテナは、ホスト側のパスでマウントを指定する(bot コンテナ内のパスではない)。ユーザーの作業ディレクトリの**ホスト上の実パス**を `sandbox` サービスが知る必要がある(インスタンスごとの設定で渡す)。
- **コンテナの制限**(コードを実行するコンテナ):
  - ネットワーク遮断(`--network none`)
  - マウントは**そのユーザーの作業ディレクトリだけ**(それ以外のホストのパス、ソケット、設定ファイル、`data_dir` のほかの部分はマウントしない)
  - CPU・メモリ・プロセス数・ディスクの上限、実行時間の上限(超えたら強制終了して削除)
  - 非 root ユーザー、`--cap-drop ALL`、`no-new-privileges`、`--read-only`(作業ディレクトリと tmpfs だけ書き込み可)、特権モードなし、デバイスなし
  - 使い捨て(実行ごとに作って削除)
  - 固定のイメージ(依存の追加は、イメージのビルド時に行う。実行中の `pip install` はネットワーク遮断のためできない)
- レベルは L2(本人確認)。承認画面にコードの全文を出す。

#### 運用

- 更新は、イメージの再ビルドと `docker compose up -d`。
- バックアップは、`data_dir` のボリュームを対象に、`scripts/backup.sh` で SQLite のオンラインバックアップを取る。
- トークンの再発行手順、MCP サーバーのバージョン固定の更新手順を README に書く(M3)。秘密が誤ってリポジトリに入ったときの手順は、7.4 節のとおり M0 で `docs/INCIDENT.md` に書く。

### 7.4 公開リポジトリの安全策(M0 で実装する)

リポジトリを公開するので、「秘密情報や研究室の情報がリポジトリに入らない」ことを、次の多層の仕組みで担保する。3.5 節の置き場所の分離が前提で、ここは**入りかけたときに止める**検査と、**入ってしまったときの手順**。

#### (1) コミット前の検査(pre-commit)

`.pre-commit-config.yaml` で、次をコミット前に実行する(インストールは README の開発手順に書き、`uv run pre-commit install` で有効にする)。

- **`gitleaks`**(秘密の検出): ステージされた差分を検査する。設定は `.gitleaks.toml`。誤検出の除外は、理由付きで最小限にする。Discord bot トークン、各種 API キー(Gemini など)、秘密鍵などを検出する。
- **ダミー値の検査**(`scripts/check_examples.py`): 次を検査する。検査の対象は、`configs/*.example.yaml`、`compose.yaml`、`docs/`、`README.md`、`policy/`、`tests/`(フィクスチャを含む)の追跡されているテキストファイル。

  <!-- check_examples: off -->
  | 規則 | 失敗する例 | 許可する例 |
  |---|---|---|
  | 17〜20 桁の数字(Discord の ID らしい値) | `123456789012345678` | 0 埋めの値 `0000000000000000001`(先頭に 0 が 10 個以上並ぶ) |
  | プライベート IP、リンクローカル、そのほかの実在しうる IP アドレス | `10.0.0.5`、`192.168.1.10`、`172.16.0.1`、`100.64.0.1`、`8.8.8.8` | ドキュメント用の範囲(`192.0.2.0/24`、`198.51.100.0/24`、`203.0.113.0/24`)、`127.0.0.1`、IPv6 は `2001:db8::/32` |
  | 許可していないドメイン・ホスト名 | `gpu01.lab.university.ac.jp` | `example.com`、`example.org`、`example.net`、`localhost`、`scripts/allowed_domains.txt` に載っている公開ドメイン(`policy/fetch_allowlist.yaml` の許可ドメインと、`discord.com` など設計上必要なもの) |
  | メールアドレス | `taro@university.ac.jp` | `@example.com` のみ |
  | トークンらしい文字列(Discord トークン形式、`xox[abp]-`、`AIza...`、`sk-...`、PEM ヘッダなど) | (gitleaks と二重に検査) | なし |
  | 実在のユーザー名を含みうる絶対パス | `/home/taro/...`、`/Users/taro/...`、`/mnt/...` | `/etc/tsumugi/<instance>/`、`/var/lib/tsumugi/`、`/data`、`/config`、`~/.config/tsumugi/` |

  <!-- check_examples: on -->

  上の表の「失敗する例」は、検査自体に引っかからないよう、`<!-- check_examples: off -->` から `<!-- check_examples: on -->` までの範囲を検査対象外にする(この除外マーカーは Markdown でだけ有効。YAML や設定ファイルでは使えず、マーカーの追加も `CODEOWNERS` のレビュー対象にする)。表の実在しない値(`taro` など)は、すべて架空のもの。

  許可リスト(`scripts/allowed_domains.txt`)の変更は、`CODEOWNERS` によりオーナーのレビュー必須にする。例外を認める場合は、行の末尾に理由付きのコメントを書く(理由のない例外は検査自体が失敗する)。
- **そのほか**: `ruff`(lint と format)、巨大ファイルの拒否、秘密鍵ファイル名(`*.pem`、`*.key`、`.env`)のコミット拒否。

#### (2) CI での同じ検査とマージ禁止

- GitHub Actions(`.github/workflows/ci.yml`)で、pre-commit と**同じ検査**(`gitleaks`、`check_examples.py`)を実行する。`gitleaks` は**履歴全体**(`fetch-depth: 0`)を対象にする。
- ブランチ保護(または Rulesets)で、`main` への直接 push を禁止し、**これらの検査を含む必須ステータスチェックが成功しないとマージできない**ようにする。管理者にも適用する。
- フォークからのプルリクエストでも検査が動くよう、`pull_request` トリガーを使う。**`pull_request_target` は使わない**(秘密を持つ権限で、信頼できないコードを実行させないため)。CI のジョブには秘密を渡さない(設定の検証テストはダミー値だけで動かす)。
- ワークフローの権限は最小(`permissions: contents: read`)にし、サードパーティの Action はコミット SHA で固定する。Dependabot で更新を追う。
- GitHub の **secret scanning と push protection を有効にする**(公開リポジトリでは無料)。push protection が秘密らしい値を含む push を、サーバー側で拒否する。pre-commit を迂回された場合の最後の防壁になる。
- コミットの作者メールには、GitHub の **noreply アドレス**を使う(公開リポジトリでは、コミットの作者情報が公開されるため)。

#### (3) 秘密が誤って入ったときの手順(`docs/INCIDENT.md` として M0 で作成)

1. **まず、秘密を無効にする**(履歴の書き換えより先。公開された時点で、すでに読まれたと考える)。
   - Discord の bot トークン: Developer Portal で **Reset Token** を実行し、新しいトークンを `/etc/tsumugi/<instance>/.env` に設定して、該当インスタンスを再起動する。
   - Gemini などの API キー: 提供元のコンソールで無効化して再発行する。
   - HMAC 鍵(監査用): 再発行すると過去のハッシュと照合できなくなる。鍵の世代を記録し、旧鍵は監査の検証用に安全な場所に保管する。
   - SSH の鍵: 対象サーバーの `authorized_keys` から削除し、新しい鍵に替える。
2. 影響を調べる。Discord の監査ログ、LLM 提供元の利用履歴、tsumugi 側の監査ログ(`access_denied`、不審なタスク)で、漏えいの期間中に不正な利用がなかったかを確認する。
3. 履歴から取り除く(`git filter-repo` で該当ファイルまたは文字列を全履歴から削除し、強制 push)。ブランチ、タグ、プルリクエストの参照も確認する。GitHub のキャッシュ(プルリクエストのビュー、フォーク)に残る可能性があるため、**取り除いても、無効化は取り消さない**。必要なら GitHub サポートに、キャッシュされたビューの削除を依頼する。
4. フォークや clone にも残るため、公開済みの秘密は「漏れたもの」として扱い続ける。
5. 再発防止: どの検査をすり抜けたかを確認し、`gitleaks` の設定や `check_examples.py` の規則を追加する。事後に、記録(日時、秘密の種類、対応)を残す。
6. 研究室の情報(実際の ID、ホスト名、ドメイン)が入った場合は、秘密ではなくても同様に履歴から取り除く。ID は、必要に応じて研究室のメンバーに知らせる。

---

## 8. 段階的な実装計画

各マイルストーンの終わりに、テストが通り、動作を確認できる状態にする。

### M0: 土台の整備

- `pyproject.toml`、uv、ruff、型検査、pytest、GitHub Actions、`.gitignore`、`.dockerignore`。
- **公開リポジトリの安全策(3.5 節、7.4 節。最初のコミットの前に整える)**:
  - `.gitignore` と `.dockerignore`(実際の設定、`.env`、`data/`、`*.db`、秘密鍵、エージェント系ツールのローカル設定を除外)。
  - `configs/*.example.yaml`(ダミー値のみ)、実際の設定をリポジトリの外に置く前提の `compose.yaml`(パスは環境変数で受ける)。
  - `.pre-commit-config.yaml`(gitleaks、`scripts/check_examples.py`、ruff)と、`.gitleaks.toml`、`scripts/allowed_domains.txt`、`CODEOWNERS`。
  - CI(`.github/workflows/ci.yml`)で同じ検査を実行し、ブランチ保護で必須チェックにする(`pull_request_target` は使わない、Action は SHA で固定)。
  - GitHub の secret scanning と push protection の有効化、コミットの作者メールを noreply にする設定。
  - `docs/INCIDENT.md`(秘密が入ったときの手順)と `SECURITY.md`。
  - `check_examples.py` のテスト。
  - `LICENSE`(**MIT**)を追加する。著作権者名と年は、作成時にオーナーが指定する(設計書では確定させない)。`README.md` にライセンスを記載し、`pyproject.toml` の `license` も `MIT` にし、依存ライブラリのライセンスが MIT と矛盾しないことを確認する。公開(リポジトリを public にする操作)は、`LICENSE` の追加と上記の安全策がそろってから行う。
- 設定モデル(pydantic)、YAML の読み込み、プロファイル既定値、設定の検証。
- `Store`(aiosqlite)、自前のマイグレーション、`AuditLog` の最小実装(ハッシュチェーン)。
- `Dockerfile` と、1 インスタンス分の `compose.yaml`。

### M1: core と Discord アダプタ(最初の動くもの)

- core: `Dispatcher`、`Authorizer`、`ToolLevels`(レベル表と resolver)、`ApprovalService`(L0〜L4、承認資格、admin への DM)、`TaskQueue`(永続化、取消、後回し、強制終了、承認待ちのスロット解放、並列数の設定)、`LLMProvider`(openai_compat、gemini)とプリセット、`MCPManager`(ユーザー別プロセス)、`AgentLoop`、`SafetyChecker`、添付(テキスト系、PDF、画像)、履歴。
- 2 層の監査(監査ログと本文ログ、閲覧の監査、自動削除)。
- ユーザーごとの分離(作業ディレクトリ、memory、履歴)。
- 使うツール: wikipedia、duckduckgo、fetch(許可ドメイン)、filesystem、memory、sysinfo。
- `FakeAdapter`、`FakeLLM`、`FakeMCP` を使った結合テスト。
- Discord アダプタ: `/tg` のサブコマンド、メンション、専用チャンネル、応答、編集、ファイル送信、承認ボタン、DM。
- `personal` の設定で実機確認(ローカル LLM、クラウド LLM のプリセット、MCP 各種、L2/L3 の承認)。
- 完了の目安: 個人用で、L0〜L4 の動作、承認、2 層の監査が動く。

### M2(任意): Slack アダプタ

- **必要になったときに追加する**。Adapter 抽象は M1 で用意済みなので、追加の影響は adapters の中に収まる。
- Slack Bolt の Socket Mode、`/tg` の受信、応答、編集、ファイル送信、Block Kit の承認ボタン、DM。
- 同一人物でも Discord と Slack は別の主体として扱う。

### M3: lab 向けの強化と、コード実行・SSH

- `lab` 設定での運用: `allow_self_approval: false` の検証、cloud LLM の admin 承認、メンバーへの記録の告知、履歴の `user_thread` 分離、ユーザーごとの上限。
- code-interpreter のコンテナ実行(`sandbox` サービス、rootless Podman または Docker、7.3 節の制限、テスト)。
- SSH の読み取り系(L1)と、それ以外(L3)、SFTP のダウンロード(L1)とアップロード(L3)。`policy/ssh_readonly.yaml` とパスのブラックリスト。
- 監査の強化: 先頭ハッシュの外部出力、`tsumugi audit verify`、`/tg audit`。
- 運用: バックアップ手順、トークンの再発行手順、ツールのバージョン固定の手順。
- 完了の目安: 研究室のメンバーに試用してもらえる状態。セキュリティの観点を含むレビューを行う。

### M4 以降(候補)

- 研究用ツールの追加(ジョブ投入、git、論文検索など。**M3 完了後に、利用状況を見て具体的な一覧を決める**)。追加のたびに、レベルを表に書く。
- モデルの自動判断(タスクに応じた preset の自動選択)。
- 承認待ちタスクの再起動後の復元。
- 本文ログと監査の閲覧 UI。
- 追加の基盤(Teams、Matrix など)。

---

## 9. 決定事項と未決事項

### 9.1 決定事項(オーナーの決定。本文に反映済み)

| # | 項目 | 決定 | 本文の場所 |
|---|---|---|---|
| 1 | 名前、コマンド | プロジェクト名は tsumugi のまま。スラッシュコマンドは 1 本にまとめ、既定名は `/tg`(`/tg ai ...`、`/tg queue`)。名前はインスタンスの設定で変更可 | 3.2、6.3 |
| 2 | 対応基盤 | Discord を主にする。Slack は必要になったら追加(M2 は任意)。Adapter 抽象は残す。Discord と Slack の同一人物は別の主体で、`name` は監査の表示用だけ | 2.3、8 |
| 3 | 承認レベル | L0 自動、L1 通知、L2 本人確認、L3 admin 承認、L4 禁止。ツールごとに 1 つ、全インスタンス共通。`tool_policy` は廃止。インスタンスごとに違うのは `admins` と `allow_self_approval`(personal・research は true、lab は false) | 4.2 |
| 4 | ツールのレベル | 4.2 節の表のとおり。一覧にないものは L4。SSH と SFTP は M3 以降。研究用ツールは M4 以降の候補 | 4.2、8 |
| 5 | 分離 | filesystem の作業ディレクトリと memory は、全インスタンス共通の仕組みでユーザーごとに分ける。lab の履歴はユーザー × スレッド | 5.3 |
| 6 | code-interpreter | コンテナ(Docker または Podman)内で実行。ネットワーク遮断、作業ディレクトリのみマウント、CPU・メモリ・時間の上限 | 7.3 |
| 7 | ロール | 設定ファイルだけで決める(Discord のロールは参照しない) | 4.1 |
| 8 | LLM | プロバイダは追加できる抽象。OpenAI 互換 API は 1 実装、Gemini や Claude は種類ごとに追加。名前付きプリセットを手動で選ぶ(自動判断はしない)。lab のクラウド LLM は admin が許可したタスクだけで、自動フォールバックは無効 | 3.2、4.6、6.2 |
| 9 | 監査 | 2 層(監査ログ:長期・追記専用・ハッシュチェーン / 本文ログ:短期・admin のみ閲覧・閲覧を監査・lab では告知)。全インスタンス共通で、`log_prompts` は廃止 | 4.4 |
| 10 | 永続化 | aiosqlite と自前の簡単なマイグレーション | 5.1 |
| 11 | 添付 | テキスト系(研究用の拡張子は設定で追加)、PDF、画像(画像は vision 対応のプリセットで使う) | 3.2、6.2 |
| 12 | 並列実行 | 既定は 1 件ずつ。同時実行数はインスタンスごとに設定可。承認待ちのタスクはキューから一時的に外し、次を先に進める | 2.5 |
| 13 | デプロイ | Docker Compose、インスタンスごとに 1 コンテナ。code-interpreter とは sibling コンテナ方式で、ソケットの扱いに注意 | 7.3 |
| 14 | CI | GitHub Actions(ruff、型検査、pytest。公開リポジトリなので、gitleaks とダミー値の検査も実行し、失敗したらマージ不可) | 7.1、7.2、7.4 |
| 15 | bot アプリ | インスタンスごとに別の Discord bot アプリ | 3.1 |
| 16 | 既存コード | 設計書に沿って新しく書き、必要な部分だけ移植 | 6.1 |
| 17 | リポジトリの公開(旧 Q1) | **公開**にする。そのうえで、秘密情報や研究室の情報がリポジトリに入らない仕組みを M0 で実装する。実際の設定・`.env`・`data/`・`*.db` は入れず、`*.example.yaml`(ダミー値のみ)だけを置く。実際の設定と秘密はリポジトリの外に置き、Compose でマウントする。pre-commit(gitleaks、ダミー値の検査)と CI の同じ検査(失敗したらマージ不可)、GitHub の secret scanning と push protection、混入時の手順を用意する | 1.1、3.5、7.3、7.4、8(M0) |
| 18 | fetch の許可ドメインの初期内容(旧 Q2) | 最小で始める(wikipedia.org、arxiv.org、doi.org、github.com、docs.python.org、pypi.org)。足りないものは必要になったら追加。リスト外は L3 | 4.2 |
| 19 | 保存期間(旧 Q3) | 監査ログ 1 年、本文ログ 90 日(設定で変更可) | 4.4 |
| 20 | 研究用ツール(旧 Q4) | M3 完了後に、利用状況を見て決める | 4.2、8(M4 以降) |
| 21 | ライセンス | **MIT**。`LICENSE` の追加は M0 の作業項目(著作権者名と年は作成時にオーナーが指定)。ファイルはまだ作らない | 6.1、8(M0) |
| 22 | プログラミング言語 | **Python 3.14 以上**。書き方は ruff と mypy strict で統一する。理由: Discord、MCP、Gemini のライブラリがそろう。LLM や外部ツールの待ち時間が中心で、言語の速さは効きにくい。研究用ツールを足しやすい。M1 までの実装とテストがある | 7.1 |

### 9.2 残る未決事項(オーナーに決めてもらう点)

**現時点では、オーナーの決定を待つ未決事項はない**(ライセンスは MIT に決定。9.1 節の #21)。次の段階で出てくる細かな判断は、各マイルストーンの着手時に確認する。9.3 節の仮置き点は、オーナーがそのまま採用した。

### 9.3 設計書側で仮置きにした点(オーナーが採用済み)

- **code-interpreter の時期**: コンテナのサンドボックスが前提なので M3 に置いた。個人用で早く使いたい場合は、M1 の後に前倒しできる。
- **ハッシュの作り方**: 本文のハッシュは、インスタンスごとの秘密鍵を使う HMAC-SHA256 にした(短い文の総当たり対策)。鍵の管理(環境変数)が増える。
- **検索クエリと URL**: duckduckgo の検索クエリと fetch の URL は、外部へ出る情報なので、監査ログに平文で残す方針にした(A-9 の「対象を示すもの」に含めた)。
- **本文ログの保存先**: 監査ログと別の SQLite ファイル(`bodylog.db`)にした。
- **lab の告知**: 初回利用時の告知とチャンネルの案内文だけにした(同意ボタンは付けない)。
- **コンテナランタイム**: ソケットを持つ `sandbox` サービスは、rootless Podman を第一候補にした(Docker も可)。
- **ロール**: `admin` と `member` の 2 つに固定した(任意のロールの定義は作らない)。
- **承認待ちタスクの復元**: 初期版では再起動後に復元せず `interrupted` にする。

---

## 10. Agent Hub(追記案)

詳細は [AGENT_HUB.md](AGENT_HUB.md)。要点:

- tsumugi の中に足す。**既定で無効**。`personal` 以外で設定すると起動を拒否する。
- 最初につなぐのは Orca。実行役は `AgentBackend` で後から変更、追加できる。今の `AgentLoop` も実装の 1 つにするが、最初の段階では既存の経路を変えない。
- 外部の作業は `TaskQueue` に入れず、1 スレッド = 1 セッションで管理する。作業、接続、表情の状態を分ける。
- **`ToolGate` は外部エージェントの内部の操作を止められない。** 守れるのは、指示する人、開始の承認(L3、毎回)、中継される承認要求だけ。
- ホストのプログラムは、固定の操作だけを公開するブリッジから呼ぶ。端末 API は tailnet 内だけで、端末ごとのトークンを使う。
- 外部の承認要求には、Discord に加えて Cardputer Zero と Tab5 からも答えられる(全文を表示できる場合だけ許可。Orca は当面、通知と拒否だけ)。StackChan と Muse には知らせるだけ。有効になる回答は 1 回だけ。
- 最初は自宅の Linux ホストで動かし、後で Mac にも対応する。
- キャラクター映像は Discord Activity を目標にし、先に独立した試作で画面の並びを確かめる。
- Hub 本体は、M1 の実機確認の残りを終えてから着手する。試作は tsumugi に接続しないので、いつでも行える。

本文の次の記述には、変更案がある(本文は実装する段階で直す。それまでは今の記述が有効)。

| 対象 | 変更案 |
|---|---|
| 1.1 の 5 | 「インターネットからのポート開放を不要にする。端末 API は、有効にしたときだけ tailnet 内に待ち受ける」 |
| 1.1 の 6、4.2 節 | 対象を「tsumugi が実行するツール」と明記し、Hub の操作(`hub.*`)をレベル表に加える |
| 1.2 の Web UI | 状態を映す Discord Activity を例外にする |
| 3.4 節 | `personal` 以外で `hub` の節があれば起動を拒否する |
| 7.3 節、9.1 の #13 | Hub を使う `personal` だけ、ホスト側のブリッジを置き、端末 API のポートはホスト内にだけ公開する |

Agent Hub の決定事項は [AGENT_HUB.md の 10 節](AGENT_HUB.md#10-決定事項)(9.2 節の「未決事項なし」は本体についてのもの。Agent Hub の未決事項は AGENT_HUB.md の 10.1 節)。
