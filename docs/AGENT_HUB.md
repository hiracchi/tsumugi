# Agent Hub 設計(追記案)

- 状態: **追記案**(実装は H1 の途中。接続先の型、設定、`SessionManager` までで、Orca にはまだつながらない)。作成日: 2026-12-28。同日のオーナーの回答と、Orca との接続の確認(H0、4.1 節)を反映済み。決定と未決は 10 節
- 本体の設計は [DESIGN.md](DESIGN.md)。本書の「N 節」は本書内、「DESIGN N 節」は本体の節を指す。
- Agent Hub は、Discord や小型端末から受けた指示を、Orca や Hermes Agent などの**外部エージェント**に渡し、状態、質問、承認待ち、完了を各入口へ返す機能。

決まっていること(オーナーの決定):

- 共通部分は共通として開発する。別リポジトリや別ライブラリに分けず、tsumugi の中に足す。
- **既定で無効**。`personal` のインスタンスだけで有効にできる。
- キャラクター映像は **Discord Activity** を目標にし、先に小さな試作(デスクトップのテキストチャンネル向け)で画面の並びを確かめる。
- 最初につなぐエージェントは **Orca**。
- 外部の承認要求には、Discord に加えて **Cardputer Zero と Tab5** からも答えられるようにする。ただし **Orca の承認は、Discord と端末からは通知と拒否だけ**にする(許可は Orca の画面で行う)。
- 最初は自宅の **Linux ホスト**で動かし、後で **Mac** にも対応する。

## 1. 目的、非目標、既存の設計との関係

### 1.1 目的(追加)

- 外部エージェントの作業を、Discord のスレッドと tailnet 内の端末から指示、確認できるようにする。
- 通信が切れても外部エージェントの作業は続き、再接続後に続きを確認できるようにする。

### 1.2 非目標

- 外部エージェントの内部の操作を、tsumugi の承認レベルで制御すること(できない。5.1 節)。
- `research` と `lab` で使うこと。
- 複数の利用者で外部エージェントを共有すること(操作できるのは admin だけ)。
- 端末やブラウザから使う管理画面やダッシュボード(Activity はキャラクターと状態の表示だけ)。
- Discord の通常ユーザーアカウントの自動操作、bot による音声チャンネルへの映像配信。
- 初期版での添付の受け渡し、音声の入出力。

### 1.3 既存の設計との矛盾と、両立の方法

| # | 既存の記述 | 矛盾する点 | 両立の方法(**変更案**は、既存の文を直すもの) |
|---|---|---|---|
| 1 | DESIGN 1.1 の 6「ツールごとに 1 つの承認レベルを全インスタンスで共通にする」 | 外部エージェントの内部の操作は `ToolGate` を通らない | **変更案**: 「tsumugi が実行するツール」に対象を限ると明記する。Hub の操作(`hub.*`)は同じ `policy/tool_levels.yaml` に載せる |
| 2 | DESIGN 1.1 の 5「インバウンドのポート開放を不要にする」 | 端末 API は待ち受けが必要 | **変更案**: 「インターネットからのポート開放を不要にする。端末 API は、`personal` で有効にしたときだけ tailnet 内に待ち受ける」 |
| 3 | DESIGN 1.2「Web UI は作らない」 | Activity は Web ページ | **変更案**: 「操作や閲覧の Web UI は作らない。状態を映す Activity は例外」 |
| 4 | DESIGN 1.2「1 プロセスで複数のインスタンスを動かさない」 | 矛盾しない | 1 つのインスタンスが複数のバックエンドを持つだけ。ホスト側のブリッジ(5.3 節)はインスタンスではない |
| 5 | DESIGN 1.1 の 3「同じコードを設定だけ変えて配備」 | 矛盾しない | 機能フラグで分ける。`personal` 以外は起動時に拒否する |
| 6 | DESIGN 9.1 の #13、7.3「インスタンスごとに 1 コンテナ」 | ホストの Orca CLI はコンテナから呼べない | **変更案**: `personal` で Hub を使うときだけ、ホストにブリッジを 1 つ置く(5.3 節。10 節の Q4 で決定) |
| 7 | DESIGN 7.3「ポートの公開なし」、`compose.yaml` | 端末 API を使うとポートの公開が要る | 端末 API を使う人だけが足す上書き用の Compose ファイルに分ける |
| 8 | DESIGN 2.5 の `TaskQueue`(順次実行、タスクの時間上限) | 外部の作業は長時間で、キューを塞ぐ | 外部セッションはキューに入れず、`SessionManager` が別に管理する |
| 9 | DESIGN 4.6 のクラウドの扱い | 外部エージェントは、自分の設定で外部の LLM に内容を送る | tsumugi では止められない。セッション開始の承認画面に、その旨を表示する |

## 2. 構成

### 2.1 共通部分と新規部分

```
Discord ─ DiscordAdapter ─┐
端末 ──── DeviceAPI(新規) ─┤→ Dispatcher ─┬→ TaskQueue → TaskRunner → AgentLoop(既存)
                                            │
                                            └→ SessionManager(新規)─ AgentBackend(新規)
                                                                   └→ HubBridge(ホスト側の別プロセス)
                                                                        ├ Orca(最初)/ 後で追加: Hermes Agent、tmux など
```

| 区分 | 部品 | 扱い |
|---|---|---|
| そのまま使う | `Authorizer`、`ApprovalService`、`AuditLog`、`BodyLog`、`Store`、`mask_secrets`、`visible` | 変更なし、または追加だけ |
| 拡張する | `Dispatcher` | Hub のスレッドへの投稿と `/tg agent ...` を `SessionManager` へ振り分ける |
| 拡張する | `Adapter` | `create_thread` を足す。承認ボタンは端末の回答と競わせ、後から無効にできるようにする(2.4 節) |
| 拡張する | `config/models.py` | `hub` の節と、profile の検証 |
| 拡張する | `policy/tool_levels.yaml` | `hub.*` のレベル(コード側の下限も持つ) |
| 新規 | `src/tsumugi/core/hub/`(`session.py`、`backend.py`、`state.py`、`devices.py`) | チャット基盤に依存しない |
| 新規 | `src/tsumugi/hub_api/` | 端末 API(HTTP) |
| 新規 | `src/tsumugi/backends/` と `tsumugi hub-bridge` | 外部エージェントごとの差を吸収する |

依存の向き(adapters → core)は変えない。**LLM のツール呼び出しから Hub の操作はできない**(`hub.*` は LLM に提供しない)。添付や Web ページ経由のプロンプトインジェクションで、外部エージェントが起動されないようにする。

### 2.2 実行役の抽象と型シグネチャ(例)

実装ではなく、境界の形を示すスケッチ。

```python
# core/hub/backend.py
WorkState = Literal["starting", "running", "waiting_input", "waiting_approval",
                    "idle", "failed", "stopped", "unknown"]
ApprovalMode = Literal["internal",   # 実行役の中で tsumugi の ToolGate が承認する(AgentLoop)
                       "relay",      # 外部の承認要求を中継して答える
                       "deny_only",  # 通知と拒否だけ。許可は外部の画面(Orca)
                       "none"]       # 中継できない。外部の画面で答える

@dataclass(frozen=True)
class Capabilities:
    approval: ApprovalMode
    question: bool      # 質問を受け取り、回答できる
    interrupt: bool     # 実行中の作業だけを中断できる
    stop: bool          # セッションを終了できる
    resume: bool        # 終了や切断の後に、同じ文脈で再開できる
    log: bool           # 直近のログを取得できる
    event_stream: bool  # 出来事を受け取れる(False ならポーリング)

@dataclass(frozen=True)
class SessionRef:
    backend: str
    external_id: str    # 外部側の ID(run_id、dispatch の ID など)

@dataclass(frozen=True)
class PendingPrompt:
    prompt_id: str      # 外部側の ID。回答は必ずこれに結び付ける
    kind: Literal["question", "approval"]
    text: str           # 信用しない文字列(5.4 節)
    choices: tuple[str, ...] = ()
    complete: bool = False   # 対象の操作の全体を含むか。False なら承認画面に明記する

@dataclass(frozen=True)
class BackendEvent:
    cursor: str         # 再接続時に、ここから後を取り直す
    state: WorkState
    message: str | None = None
    prompt: PendingPrompt | None = None

class AgentBackend(Protocol):
    name: str
    async def capabilities(self) -> Capabilities: ...
    async def start(self, *, workspace_key: str, agent: str | None,
                    instruction: str, request_id: str) -> SessionRef: ...
    async def send(self, ref: SessionRef, text: str, *, request_id: str) -> None: ...
    async def answer(self, ref: SessionRef, prompt_id: str, text: str) -> None: ...
    async def decide(self, ref: SessionRef, prompt_id: str, *, allow: bool) -> None: ...
    async def interrupt(self, ref: SessionRef) -> None: ...
    async def stop(self, ref: SessionRef) -> None: ...
    async def resume(self, ref: SessionRef, *, request_id: str) -> SessionRef: ...
    async def status(self, ref: SessionRef) -> BackendEvent: ...
    def events(self, ref: SessionRef, *, after: str | None) -> AsyncIterator[BackendEvent]: ...
    async def read_log(self, ref: SessionRef, *, limit: int) -> str: ...
```

- 対応していない操作は呼ばず、ボタンやコマンドも出さない(`Capabilities` を端末 API でも返す)。
- `decide` は「今回だけ許可」と「拒否」だけ。「以後も常に許可」は使わない。`approval` が `deny_only` のバックエンドには、`allow=True` を渡さない(Hub が拒否する)。
- `request_id` は再送しても二重に実行されないための ID。外部側に同じ仕組みがなければ、結果が不明なときに**自動で再送しない**。
- `events()` は、その時点でたまっている分を返して終わる(待ち続けない。繰り返し呼ぶのは `SessionManager`)。
- 接続できず要求が届いていない失敗は `BackendOfflineError`、要求が届いたか分からない失敗は `OutcomeUnknownError`(自動で再送しない)で表す。
- `LocalBackend`(今の `AgentLoop`)も実装の 1 つにする。`TaskQueue` と `TaskRunner` を包み、承認は `internal`(今の `ToolGate` のまま)。ただし**最初の段階では既存の経路を変えない**。外部バックエンドで抽象が固まってから包む(7 節の H5)。

### 2.3 実行役を後で変える、増やす

最初は Orca で作る。後から `AgentBackend` の実装を足せば、ほかのエージェントに切り替えたり、併用したりできる。バックエンドはセッションの開始時に選び、`hub_sessions` に記録する。

| 残る(作り直さない) | 作り直しになる(バックエンドごとに書く) |
|---|---|
| `SessionManager`、状態モデル、スレッドとの対応 | ブリッジ内の接続部分(開始、指示、停止など) |
| 承認の中継と二重回答の防止、レベル、監査 | 外部の状態から作業の状態への変換 |
| 端末 API、端末の権限、キャラクターの状態中継 | 質問と承認要求の取り出し、`complete` の判定 |
| 設定の `hub` の節、ブリッジの認証と固定の操作 | ログの取得、再接続の cursor、`Capabilities` |

- 開いているセッションと会話の文脈は、別のバックエンドに**引き継げない**。切り替えは新しいセッションから。
- 外部側の確認の設定(5.1 節)は、バックエンドごとに改めて確かめる。
- 型は Orca を先に実装して固めるので、2 つ目を足すときに `AgentBackend` の手直しが要る可能性はある。

### 2.4 承認の中継と、入口の間の調停

**許可まで中継するのは、`approval: relay` のバックエンドだけ。** Orca は `deny_only`(4.1 節)で、下の「通知と拒否だけの場合」に従う。

`llm.cloud_task` と同じ形で、外部の承認要求を `ToolCall("hub", "hub.relay_approval", ...)` にして `ApprovalService.handle` に渡す。承認の記録、引数ハッシュ、1 回限りの消費、監査を流用できる。`split_tool_args` に `hub` の区分(対象を平文、本文をハッシュ)を足す。

- 承認の待ち数は、ローカルのタスクと分ける(`ApprovalService` を別に持つ)。
- 答えられる入口は、Discord のボタンと、`approve` の権限を持つ Cardputer Zero / Tab5(6.3 節)。外部の画面(Orca など)で直接答えることもできる。
- タイムアウトは今と同じく拒否として扱い、外部にも拒否を返す。

**通知と拒否だけの場合(`deny_only`、Orca)**

- Discord と端末には、承認待ちの通知と「拒否」、「Orca の画面で確認して許可する」案内だけを出す。「許可」は出さない。
- 表示する対象は、切れている可能性があることを明記する(`complete=False`)。
- 拒否は止める側の操作として扱い(5.2 節)、`ApprovalService` の許可の記録は作らない。回答した人と端末は監査に残す。
- タイムアウトでは**自動で拒否しない**。内容を見て Orca の画面で許可する時間を残す(10.1 節の U3)。
- Orca の画面で先に答えられた後の拒否は `approval_not_open` になる。「外部で回答済み」と表示する。

**二重回答(どの入口で先に答えても、有効なのは 1 回だけ)**

- Discord のボタンと端末の回答は、1 つの `ApprovalChannel` に集め、**1 か所で最初の 1 つだけを確定**する。`ApprovalService` に返る結果は 1 つで、許可は今と同じく 1 回だけ消費する。
- 回答は `approval_id` と表示した内容のハッシュに結び付ける。一致しないもの、期限後、再起動前の承認への回答は無効。
- 2 つ目以降には「回答済み」を返し、内容(許可か拒否か)は変えない。同じ端末の再送には、最初の結果を返す。
- 確定したら、Discord のボタンを無効にし、端末にも回答済みを配信する。どの入口(端末の ID)で答えたかを記録する(`ApprovalResult` に経路を足す)。
- 外部の画面で先に答えられた場合は、外部の結果が正。Hub は `decide` を送らないか、送って拒まれたら「外部で回答済み」と表示する。Hub の回答と外部の回答が同時なら、外部が受け付けた方が有効。
- `decide` の結果が不明なときは自動で再送せず、状態を確認する。
- 質問への回答も、同じ `prompt_id` には 1 回だけ。

**エラーコードと例外の対応(ブリッジのコードは案)**

| ブリッジのコード(案) / 状況 | 例外 |
|---|---|
| `unsupported_operation` | `UnsupportedOperationError` |
| `unknown_session` | `UnknownSessionError` |
| `prompt_not_open`(Orca の `approval_not_open`、`answer_conflict` を含む) | `PromptNotOpenError` |
| 接続できず届いていない | `BackendOfflineError` |
| `outcome_unknown`(送った後の時間切れなど) | `OutcomeUnknownError` |
| その他 | `BackendError` |

## 3. セッション、状態、再起動と切断

### 3.1 スレッドとの対応

- **1 スレッド = 1 セッション**。`/tg agent start` は、承認の後でスレッドを作る(既存のスレッドに重ねて作らない)。
- 対応付けの鍵は `(platform, thread_id)`。Hub のスレッドへの投稿は、ローカルの LLM に渡さず、そのセッションへの指示にする。質問待ちのときは回答にする(複数あれば、ボタンか ID で選ぶ)。
- 操作: `/tg agent start|status|interrupt|stop|resume|log|close`。いずれも admin だけ。
- バックエンドが複数になったら、`/tg agent start` で選ぶ(省略時は設定の既定。最初は Orca だけ)。
- 端末から送った指示は、bot が `[Cardputer Zero]` のように送信元を付けて投稿する。bot 自身の投稿は、今の `DiscordAdapter` が無視するので、ループしない。
- 保存するテーブル(案): `hub_sessions`(スレッド、バックエンド、外部 ID、作業場所のキー、状態、cursor)、`hub_events`(連番、端末の差分取得用)、`hub_devices`(端末とトークンのハッシュ)。
- 同時に開けるセッションは既定 2(`hub.max_sessions`、1〜8、超えたら開始を拒否)。`stop` はセッションを閉じず、`close` で閉じて枠が空く。
- 追加の指示を送れるのは `idle` のときだけ(承認待ちの端末へ文字を送ると許可になりうるため)。
- スレッドへの admin の投稿は指示になり、受け付けたらリアクション(👀)を付ける(付けられなければ実行しない)。添付は渡さない。admin 以外の投稿、閉じたセッションや開始に失敗したスレッドへの投稿は、ローカルの LLM にも外部にも渡さない(外部向けの内容を黙って別の LLM に送らないため)。開始に失敗したスレッドは消さずに残す。
- `close` は外部を止められなければ閉じない。`abandon` を指定すると、外部を止めずに Hub 側の枠だけを空け、監査に残す。
- `interrupt` と `log` は H1 では作らない(`interrupt` は呼び出し層にない。`log` は Orca の画面の写しに環境の情報が混ざり、5.4 節のとおりに投稿できる形がまだない)。
- `resume` は同じ行の外部 ID を更新して `cursor` を消し、スレッドは変えない。
- 指示、返事、プロンプトの本文は `hub_events`(および `hub_sessions`)に保存しない(`tsumugi.db` は長期に残り、本文の置き場は期限と閲覧の監査がある `bodylog.db` だから)。
- 本文ログは既存の種類(`prompt`、`reply`、`tool_args`)を使い、`task_id` に指示の ID を入れる。

### 3.2 状態モデル

構想の状態は、性質の違う 3 つに**分ける**。

| 軸 | 値 | 意味 |
|---|---|---|
| 作業の状態(保存する) | `starting`、`running`、`waiting_input`、`waiting_approval`、`idle`(指示を完了)、`failed`、`stopped`、`unknown` | 外部の作業がどうなっているか |
| 接続の状態(保存しない) | `online`、`offline` | Hub と外部、Hub と端末の接続 |
| 表情(保存しない) | `idle`、`listening`、`thinking`、`running`、`waiting`、`approval`、`speaking`、`done`、`error`、`offline` | 端末と Activity の見せ方 |

- 表情は、作業と接続の状態から決める純粋な関数にする。`done` は完了直後の数十秒だけで、その後は `idle`。
- `offline` を作業の状態にしない(切断しても作業は続いているかもしれない)。
- `thinking`、`listening`、`speaking` は、外部側から取れるとは限らない。取れなければ `running` などで代用する。
- セッションが開いているか閉じたか(`open` / `closed`)は、作業の状態とは別に持つ。
- 全体で 1 つの表情が要る端末には、`approval` > `waiting` > `error` > `running` > `done` > `idle` の順で最も優先するものを出す。

### 3.3 再起動と切断

| 出来事 | 扱い |
|---|---|
| Hub の再起動 | `open` のセッションを読み、いったん `unknown` にして、`status` と `events(after=cursor)` で突き合わせる。外部の作業は止めない |
| 再起動で消えた承認待ち | 記録は今と同じく `cancelled` で閉じる。外部側がまだ待っていれば、新しい承認要求を出し直す |
| 外部やブリッジとの切断 | `offline` にして、間隔を延ばしながら再接続する。切断中の指示は受け付けず、その旨を返す(後からの自動送信はしない) |
| 送信の結果が不明 | 自動で再送せず、状態を確認してもらう |
| 外部にセッションがない | `stopped` にして通知する |
| Discord の切断 | 既存どおりプロセスを再起動する。状態の変化は `hub_events` に残るので再接続後に状態を投稿し、本文は本文ログなどから扱う(方法は後の PR で決める) |
| 端末の切断 | 端末が最後の連番を送って差分を取る |

`TaskQueue` のタスクは今と同じ扱い(`interrupted`)で、変えない。

## 4. 外部エージェントの確認結果

確認日は 2026-12-28。Orca は手元の CLI の help に加え、実機でエージェントを起動して試した(H0)。Hermes Agent は公式文書の「API Server」「Security」のページ(リポジトリは <https://github.com/NousResearch/hermes-agent>)を読んだだけで、**セッションを開始して試してはいない。**

### 4.1 Orca

確認した環境(2026-12-28): Orca 1.4.323、Linux、`orca serve`(画面なし)。試験用のエージェントは Claude Code 2.1.358(Haiku)。「端末の外」は、Orca の環境変数を消した子プロセスで模した。Orca の設定は変えていない。

#### 実機で確かめた事実

**呼び出し元(`--from`)と起動**

- 端末の外でも `status`、`agent list`、`worker-show`、`worker-read` は使える。Run を扱う操作は、`--from` がないと `no_active_sender_terminal` で失敗する。
- 存在しないハンドルは `stable_pane_required`、引数で名乗ったチャットのセッション ID は `session_caller_chat_not_declarable` で拒否される。
- **素のシェル端末**(`terminal create`)のハンドルを `--from` に渡すと、エージェントではないプロセスがコーディネーターになれる。ハンドルを知っていること以外の認証はない。
- `terminal create --command` で権限モードを明示して起動し、`worker-start --terminal` でアタッチできる。
- 端末の外からの `worker-start --agent` は端末型になった。型や権限モードを指定する引数はない。
- 端末の外からの `agent launch --surface chat` は、**権限の確認を省く設定(`--dangerously-skip-permissions`)で起動した**。起動の応答にも状態にも権限モードは出ず、自分で起動したプロセスの引数で分かった。
- チャットをコーディネーターにした `worker-start` はチャット型になり、権限モードは `auto` だった。

**状態、指示、停止**

- 状態は `agent list`(`working`、`waiting`、`done`)と `worker-show`(`state`、`liveness`、`activity`、`waitingOnHuman`)で取れる。
- 端末型への `agent send` は `agent_terminal_unsupported`。`orchestration send` は届くが、本文を読む `orchestration check` が権限の確認で止まる。**待機中の端末への `terminal send --text ... --enter` は通った**。
- チャット型は `agent send` → `agent wait` → `agent read` で、`orchestration check` なしに指示、完了、返事が取れた(1,500 行の返事が欠けなかった)。
- `agent launch` で起動したチャットを閉じる CLI の操作は見つからなかった(`terminal close` は失敗する)。
- `worker-start` が起動したワーカー(端末型、チャット型)は、`worker-stop` だけで止まる(`stopped`)。
- **アタッチした端末**は、`worker-stop` が `stop_unknown` を返す。`terminal close --tab` が別に必要で、その後の状態は `failed` / `exited` になる。

**承認と質問**

- 権限の確認は、`check` の `escalation`(`stopReason: needs-input`)に、承認の ID、ツール名、対象(`summary.detail`)、`allowedActions` つきで届く。
- **対象の全文は取れない。** 約 3,000 字のコマンドでは `detail` が 160 字で切れ(切れた印はない)、ログも約 1,200 字で切れた(`contentComplete: false`)。ファイル書き込みの `detail` はパスだけで、60 行の内容は画面にもログにも一部しか残らない。
- `deny` は CLI からできた。`approve` は `approval_requires_person` で拒否された。`allowedActions` に `allow` があっても、CLI から許可できるとは限らない。
- 確認ありの端末では、ワーカーの `orchestration check` と `worker_done` の送信も、権限の確認になる。
- エージェントの対話式の質問(Claude Code の `AskUserQuestion`)は、質問ではなく**権限の確認**として届く。通知の構造化された項目に選択肢はない。`deny --reason` に回答を書くと、エージェントに渡った(1 回の試行)。
- ワーカーの `ask` は `type: question`(選択肢つき)で届き、`reply` で答える。2 回目の別の回答は `answer_conflict`。これは**素のシェルをワーカー役にした模擬**で、実エージェントでは試していない。

**通知と、完了、失敗の見分け**

| 出来事 | 通知 | `worker-show` |
|---|---|---|
| 成功、失敗の報告(模擬) | `worker_done` の `outcome`(`succeeded` / `failed`) | 監督なしのため参考外 |
| 報告せずにターンを終えた | `escalation`(`stopReason: finished`)。**追加の指示の後には、もう届かなかった** | `ready` / `idle` |
| エージェントが終了した | `escalation`(`stopReason: exited`)。未読があれば、未達の通知も届く | `failed` / `exited` |
| 自分で端末を閉じた | **通知なし**(30 秒待った) | `failed` / `exited`(`lastError` に操作による終了) |

- 消費する `check` は各通知を 1 回返す。`--peek` は何度でも返る。二重の `worker_done` は、2 通目が `status` として届く。
- 取り直しは、同じ `--retry-request` の ID で `check` を再実行するか、`inbox --run <ID> --full`、`check --all`。回答待ちの質問は `inbox --pending-questions`。
- `--json` は `{"ok": true, "result": ...}` か `{"ok": false, "error": {"code", "message"}}`。失敗は終了コードが 0 以外。
- 模擬の `ask` で、回答の前にワーカー側へ「コーディネーターが止まったので自分で決めて」という通知が届いた(後の回答も届いた)。1 回の観測。
- **端末型の返事の全文**(2026-12-28 の確認、Claude Code 2.1.358): Claude Code の `Stop` フックの `last_assistant_message` で、約 500・3,000・10,000 字の返事が完全一致で取れた(`agent read` と `worker-read` は約 1,200 字で切れ、`terminal read` は画面に残る分だけ)。ターンの最後の返事だけが来る。フックの入力には `permission_mode` も含まれ、最初のターンの後に権限モードを確かめられる。

#### help の記述(試していない)

- `approve` は、Orca の設定で「コーディネーターに承認を許す」を有効にした場合だけ使え、今回だけの許可を選ぶ。
- 端末への割り込みは `terminal send --interrupt`。`terminal send` は、権限の確認が出ているエージェントには使えない。
- `orca serve` と pairing で、別のプロセスから接続できる。接続した相手は端末を開ける(ホストで任意のコマンドを実行できる)。

#### 推測、または未確認

- エージェントのいないコーディネーターは、停止扱いになることがある(上の 1 回の観測からの推測)。
- 起動の経路で権限モードが違う理由(コーディネーターから引き継ぐか、経路ごとの既定が違うと推測)。端末の外からの `worker-start --agent` の権限モード。
- 端末型での返事の全文取得は `Stop` フックで解消(上の確認結果)。中断や強制終了のときに `Stop` フックが呼ばれるかは未確認。
- systemd のサービスからの呼び出し、Orca の再起動をまたぐハンドル、Run、通知の保持。
- `approve` の設定を有効にした場合の動作。
- help の出力と `--json` の形式は、安定した API として保証されていない可能性がある。版が変わるたびに確認が要る。

#### H1 での使い方

- **最初の版は Claude Code だけ**を対象とし、**端末型を使う。** ブリッジは、自分用のシェル端末を持ち、そのハンドルを `--from` にする。ワーカーは `terminal create --command`(権限モードを明示)で起動し、`worker-start --terminal` でアタッチする。起動のコマンドとフックの定義はブリッジが固定し、呼び出し側に指定させない。
- 返事の全文は Claude Code の `Stop` フックの `last_assistant_message` で受け取る(ターンの最後の返事だけが来る)。フックの入力の `permission_mode` で、最初のターンの後に権限モードを確かめられる。
- H0 で Claude Code に使った指定は `--permission-mode default` と、サンドボックス内の Bash を自動で許可しない設定(`sandbox.autoAllowBashIfSandboxed: false`)。利用者や作業場所の設定にある許可の規則は、引き続き効くと推測する。
- **チャット型は使わない。** 外からの起動が確認を省く設定で動き、CLI で閉じられないため。確認ありに固定できて CLI で閉じられるようになったら見直す。
- 追加の指示は、ワーカーが待機中のときに `terminal send` で送る。
- 完了は通知だけに頼らず、`worker-show` の状態を定期的に読む。通知で分かるのは最初のターンの終わりだけで、成功と失敗は区別できない(10 節の U1)。
- 停止は `worker-stop` の後に `terminal close`。通知は来ず Orca 上は `failed` になるので、Hub は自分が止めたことを記録して `stopped` にする。
- 通知は、message id で重複を除く。消費する場合は、処理の前に Hub が保存する。状態の正は `worker-show`。
- 質問は、`ask` の `question` と、対話式の質問の承認通知の **2 系統**がある。

### 4.2 Hermes Agent(後で追加する候補)

確認できた事実(公式文書の記述):

- HTTP API がある。Bearer の鍵が必須で、既定の待ち受けは `127.0.0.1`。
- `POST /v1/runs`(`Idempotency-Key` あり)、`GET /v1/runs/{run_id}`、`GET /v1/runs/{run_id}/events`(SSE)、`POST .../stop`、`.../approval`、`.../clarify`。`GET /v1/capabilities` で対応機能が分かる。
- 会話の履歴は `GET /api/sessions/{id}/messages`。
- 承認は `request_id`、`execution_generation`、`choice`(`once`、`deny` など)で答える。
- 危険なコマンドの承認は、**パターンに当たる端末コマンドが中心**。`approvals.mode` の既定は `smart`(LLM が低リスクを自動許可し、危険なものを自動拒否する)。ファイル書き込みのツールには承認がなく、コンテナのバックエンドではコマンドの検査を省く。
- API の鍵を持つ相手は、端末コマンドを含むすべてのツールを使える。

推測、または未確認:

- この環境には導入されていないので、使う版で上の動作が一致するか。
- 質問を知らせる SSE の出来事の名前(回答の API はあるが、一覧にない)。
- 公開の Issue には、API 経由で承認の通知が出ない不具合の報告がある。修正の有無は版ごとに確認が要る。
- 中断した run を、同じ文脈で再開する手順(`session_id` の指定で続けられると推測)。

### 4.3 汎用 tmux(後で追加する候補)

`tmux` の送信と画面の取得だけで、どの CLI にもつなげる。ただし状態、質問、承認は画面の文字から推測するしかないので、`approval: none` とし、承認は中継しない(推測で「許可」を送らない)。

## 5. 安全

### 5.1 どこまで守れるか

**tsumugi の `ToolGate` は、外部エージェントの内部の操作を止められない。** Hub が守れるのは、入口と、中継を通るものだけ。

| tsumugi が守れる | 外部エージェント側の仕組みに頼る |
|---|---|
| だれが指示、回答、承認できるか(admin と端末の権限) | ファイルの変更、コマンドの実行、外部への送信、`git push` の前に確認するか |
| どのバックエンド、作業場所、エージェントで始められるか | 作業場所の外へのアクセスの制限(サンドボックス) |
| セッション開始の承認 | 承認要求を出すかどうか、何を表示するか |
| 届いた承認要求を、承認なしに許可しないこと | 子エージェントの操作 |
| Hub を通った指示、回答、承認の監査 | 外部で実際に実行した内容の記録 |

- 構想にある「削除、push、課金、公開は明示承認を必須」は、**Hub だけでは保証できない**。外部側を、確認を省かない設定で使うことが前提(例: Hermes は `approvals.mode: manual`、Claude Code や Codex は自動承認を使わない)。必要なら OS の権限や資格情報の分離で止める。
- Hub は、外部側の設定が変わっていないことを確認できない。Orca では、起動後の権限モードが CLI の応答に出ないので、自分で指定できる起動方法を使う(4.1 節)。
- 質問への回答や追加の指示が、外部側では実質の許可になることがある。回答も監査に残す。

### 5.2 Hub の操作の承認レベル

| 操作 | レベル | 理由 |
|---|---|---|
| `hub.start_session`、`hub.resume_session` | **L3** | ホストで長時間動く実行役を作る。`personal` は自己承認できるので、毎回、本人の 1 回の確認になる |
| `hub.send`、`hub.answer` | L1 | 開始を承認したセッションの中。毎回の承認は実用にならない |
| `hub.read`(状態、ログ) | L0 | 読み取り |
| `hub.interrupt`、`hub.stop`、`hub.close` | L1 | 止める側の操作は妨げない |
| `hub.relay_approval` | **L3** | 中身のリスクを判定できないので、高い方に倒す。`deny_only` のバックエンドでは使わない |
| 承認要求の拒否(`deny_only`) | L1 | 止める側の操作。`hub.interrupt` と同じ扱い |

入口(Discord など)は `SessionManager` を直接使わず、`HubService`(`core/hub/service.py`)を通す。認可、承認、監査、本文ログはこの層で行う。LLM のツール呼び出しでは `hub.*` を常に L4 にする。開始の結果が不明なときは枠を残すので、Orca の画面を確かめてから `close` する。

Hub の操作は、レベルに加えて **admin だけ**に限る。セッションの開始と再開の承認は、端末から頼んだ場合も Discord のボタンで行う(端末で答えられるのは、外部の承認要求の中継 `hub.relay_approval` だけ)。ローカルの `AgentLoop` の承認(L2/L3)は、今のまま Discord だけ。開始の承認画面には、バックエンド、エージェント、作業場所、指示の全文、「以後の操作は tsumugi の承認の対象外」という注意を表示する。作業場所は、設定に列挙したキーから選ぶ(任意のパスは指定できない)。

### 5.3 コンテナからホストのプログラムを呼ぶ方法

| 案 | 内容 | 危険性、欠点 |
|---|---|---|
| A | Orca の実行ファイルとソケットをコンテナにマウントする | bot を奪われると Orca の全操作、つまりホストでの任意の実行ができる。版の不一致も起きる |
| B | コンテナに pairing code を渡し、ネットワーク経由で Orca に接続する | A と同じ権限に加え、Orca の待ち受けが広がる |
| **C(決定)** | ホストに `tsumugi hub-bridge` を置き、固定の操作だけを Unix ソケットで公開する | 常駐プロセスが 1 つ増える。ブリッジの実装が必要 |
| D | `personal` だけコンテナを使わず、ホストで直接動かす | 権限の分離がなくなる。DESIGN 9.1 の #13 の変更になる |

C の条件:

- API は `AgentBackend` の操作だけ。コマンドの引数列、任意のパス、実行ファイル、フックの定義を呼び出し側に指定させない(フックの定義はブリッジが起動のコマンドで固定する)。シェルを使わない。ID は形式を検査する。
- 作業場所のキーと実パスの対応、外部の API 鍵、Orca への接続は、**ブリッジの設定だけ**が持つ(コンテナに渡さない)。
- ソケットは専用のディレクトリに置き、そのディレクトリだけをマウントする。コンテナ(uid、gid とも 10001)が接続できる所有グループと権限にし、ほかの利用者には開けない。加えてトークンで認証する。
- ブリッジ側にも、同時セッション数と送信頻度の上限、独自のログを持つ。
- Hermes Agent の API もブリッジから呼ぶ(コンテナからはホストの `127.0.0.1` に届かない)。

**C でも残る危険**: bot のコンテナを奪われると、セッション開始の承認(bot 側で行う)は迂回され、許可した作業場所でエージェントに任意の指示を出せる。エージェントはコマンドを実行できるので、被害は作業場所の中にとどまるとは限らない。C は範囲を狭めるだけで、外部側の確認とサンドボックスが最後の防壁になる。

接続方式は OS で差が出るので、設定で切り替えられるようにする(5.6 節)。

**実装(`tsumugi hub-bridge`)**

- 1 接続につき 1 要求で、要求も応答も 1 行の JSON。bot 側は、接続できない失敗を `BackendOfflineError`、送り始めた後の失敗を `OutcomeUnknownError` にし、再送しない。
- ブリッジは自分が開始したセッションの台帳を持ち、台帳にないセッションは操作しない(bot を奪われても、ホストのほかの外部セッションに触れない)。設定から外した作業場所のセッションは、停止と参照だけできる。承認の「許可」は、中継できる接続先(`relay`)でなければ拒否する。
- `start`、`send`、`resume` は、`request_id` を実行の前に記録し、同じ ID の再送は実行しない。記録はブリッジの再起動をまたいで 7 日間残る。実行の途中で落ちた要求は「結果が不明」と答える。状態のディレクトリを失うと、この保証も台帳も失う。
- 指示と回答は、制御文字(改行とタブを除く)、行頭の `!`、先頭の `/` と `#` を拒否する(bot 側でも同じ)。端末型では、外部側の確認を飛ばす入力になりうるため。接続先は、改行で確定しない形(まとめての貼り付け)で送ること。
- 作業場所は、ブリッジの設定ファイル、状態とソケットのディレクトリと重ねられない。
- 同時セッションの上限、同時接続 8、1 分あたりの頻度(全体 1200、変更 30、開始と再開 6、認証の失敗 30)を持つ。停止は頻度の制限をしない。
- ブリッジの停止や再起動で、外部の作業は止めない。

**Orca の接続先(端末型、Claude Code だけ)**

- 4.1 節の `worker-start`、`worker-show`、Run は使わない。`worker-start` は指示の前に指示文を差し込み、U1 の許可がないと承認待ちが続くため。Orca には端末の作成、送信、状態の読み取り、終了だけを使い、状態と返事は Claude Code のフックで受け取る。
- 起動は固定(権限モード `default`、`--setting-sources ''`、MCP とスラッシュコマンドは無効)。ブリッジの状態、設定、Orca の鍵などは、権限の拒否規則とサンドボックスで読み書きを禁じる。フックは、セッションごとの鍵で署名してファイルに置く。
- 開始の途中のセッションは、突き合わせの対象にせず、ほかの操作は終わるまで待たせる。端末を作ったか分からない行は、端末が一覧に出るまで 60 秒は消さない。
- 最初のターンの後、フックの `permission_mode` が `default` でなければ停止する。承認と質問は知らせるだけで、返さない。`read_log`、`resume`、`interrupt` は対応しない。
- 作業場所は、Claude Code でオーナーが一度開いて「信頼する」を選んでおく(確認の画面が出ると起動は失敗する。ブリッジは答えない)。
- **サンドボックス**: 確かめたホストでは、Claude Code の Bash サンドボックスが `apply-seccomp`(Unix ソケットの遮断)で起動できず、シェルのコマンドがすべて失敗した(拒否の側)。直すのはホストの設定(AppArmor など)で、ブリッジは遮断を外さない。
- **シェル**: 既定(`orca.allow_shell: false`)では、起動の指定(`--disallowedTools=Bash,Monitor`)と権限の拒否規則の両方で、`Bash` と `Monitor` を使わせない。`true` にしても、ほかの守りは変えない。
- **包まれた指示**: Claude Code は長めの貼り付けを `<pasted_content id="X">` 〜 `</pasted_content id="X">` で包んで受け取る。届いた文字列そのものか、全体がちょうど 1 組の包み(前後は改行だけ、id が一致、中身に同じタグがない)の中身のどちらかが、送った指示のハッシュと一致した場合だけ、受け取られたとする。部分一致は認めない。
- **理由コード**: 失敗の応答は、`code` に加えて `reason`(固定の集合か `null`)を返す。`trust_prompt`、`not_ready`、`not_submitted`、`input_mismatch`、`terminal_create_failed`、`terminal_missing`、`orca_unavailable`、`orca_unclear`、`not_idle`、`session_limit`、`unknown_workspace`、`rate_limited`、`unauthorized`、`busy`。利用者向けの文は bot が理由コードから選び、外部の文章は使わない。準備ができないときは端末を閉じる前に画面を読み、信頼の確認の文字列があるかだけを見る(画面は保存もログ出力もしない)。
- **パスの置き換え**: ブリッジは、返事、プロンプト、ログの中の作業場所の実パスをキー名に、ホームフォルダのパス(`/` を `-` にした形も)を `~` に、長さを切る前に置き換える。似た名前の別のフォルダは、途中で切って置き換えない。表記を変えたパス(エンコードや分割など)は対象外で、秘密を守る仕組みではない。
- **確認の拒否と送信前の画面確認**: 利用者が端末で確認(`PermissionRequest`)を拒否して止まると Claude Code は `Stop` などのフックを呼ばないため、次の方法で確かめる。`PermissionRequest` の入力には `tool_use_id` がないため、何も出力しない `PreToolUse` のフックで呼び出しの ID、道具名、入力ハッシュを記録し(直近 50 件)、道具名と入力ハッシュが同じ直近の呼び出しの ID を確認待ちに結び付ける(対応がなければ判定しない)。確認の表示中は transcript に呼び出しの行がまだないことがあるので、このセッションの transcript(`~/.claude/projects` の下にある、シンボリックリンクのない自分の通常ファイル、末尾最大 1 MiB)から、その ID の `tool_result` を持つ拒否の行を直接探し、フックの時刻以降(誤差 1 秒)で、後ろに中断の行があって `assistant` の行がないことを確かめる(扱った ID は再利用しない)。さらに端末の画面の末尾 15 行に確認の目印(`esc to cancel`)がないことを確かめたときだけ、`note="rejected"` を付けて `idle` に戻す(本文や道具の出力、画面は保存もログ出力もしない)。`send` でも文字を貼り付ける直前に画面の末尾 15 行を確かめ、`esc to cancel` があれば `not_idle`、読めなければ `orca_unclear` として送らない。

### 5.7 ホストで行う準備(オーナーの作業。Linux)

配備ファイル(`compose.hub.yaml`、`deploy/tmpfiles.d/tsumugi-hub.conf`、`deploy/systemd/tsumugi-hub-bridge.service`)を使った具体的な手順は [AGENT_HUB_DEPLOY.md](AGENT_HUB_DEPLOY.md) にまとめる。次の操作は、tsumugi は自動で行わず、オーナーがホストで準備する。

1. GID `10001` のグループを用意し、ブリッジを動かす利用者だけを加える(グループ追加後は `systemd --user` へ反映するためホストを再起動する)。
2. `tmpfiles.d` でソケット用のディレクトリ(`/run/tsumugi-hub`、所有者・グループ `10001`・権限 `2750`)を作り、状態のディレクトリ(`~/.local/state/tsumugi-hub` など、ソケットの外)を `0700` で作る。
3. 作業場所の外にブリッジ専用の clone(`~/.local/share/tsumugi-hub/app`)と設定ディレクトリ(`~/.config/tsumugi-hub`、`0700`)を置き、32 バイト以上の乱数のトークンをブリッジの環境ファイル(`0600`)と bot の `.env` に同じ値で置く(引数には渡さない)。
4. `configs/hub-bridge.example.yaml` を元に設定(`0600`)を作り、`orca.protected_paths` に設定ディレクトリ、app ディレクトリ、bot の `.env` があるディレクトリを入れる。
5. 作業場所を Claude Code で一度開いて信頼する。`orca.allow_shell: true` にする人だけ、Bash サンドボックスが起動することも確かめる(`/sandbox`。既定は `false`)。
6. `tsumugi hub-bridge --check` と `tsumugi hub-check` で権限と接続を確かめ、`systemd --user`(lingering 有効)と `docker compose -f compose.yaml -f compose.hub.yaml` で常駐させる。rootless Docker や `userns-remap` では GID の対応が変わるため未確認。

### 5.4 外部エージェントの出力は信用しない

- Orca の通知の本文には、画面の写し(起動のコマンド、環境の警告、利用状況など)と、コーディネーター向けの指示文が混ざる。**本文は投稿せず、構造化された項目**(種類、承認の ID、ツール名、対象、選択肢、`outcome`、`stopReason`)**だけを使う。** 項目の中の文字列も信用しない。
- 出力を、命令(`/tg`、`@agent`)として解釈しない。ローカルの LLM の履歴やツールの引数に、自動で入れない。
- 投稿では、メンションと埋め込みを無効にし(既存の `Adapter` の規則)、秘密の形をマスクし、長さを制限する。
- 承認画面は、tsumugi が作る見出しと外部の文章を区切り、制御文字は `visible` で見える形にする。パス、コマンド、URL など対象を示すものは `visible(strict=True)` を使う。
- 端末には、制御文字とエスケープシーケンスを除いた平文だけを送る。
- 出力中の URL やファイルパスを、Hub が自動で取得、実行しない。
- Discord への投稿は、外部サービスへの送信になる。通常は要約と状態だけを投稿し、ログは求められたときに添付する。

### 5.5 設定と lab での禁止

```yaml
hub:                       # この節がなければ無効(既定)
  enabled: true
  max_sessions: 2          # 同時に開けるセッション数(1〜8)
  bridge: { socket: /run/tsumugi-hub/bridge.sock, token_env: PERSONAL_HUB_BRIDGE_TOKEN }
  workspaces: [tsumugi]    # キー名だけ。実パスはブリッジ側の設定
  device_api: { enabled: false }
```

- `instance.profile` が `personal` 以外で `hub` の節があれば、**起動を拒否する**(`enabled: false` でも)。DESIGN 3.4 節の検証に足す。
- 無効のときは、端末 API を待ち受けず、ブリッジに接続せず、`/tg agent` を登録しない。
- テストで、`lab` と `research` の拒否を固定する。
- 監査の出来事: `hub_session_started`(開始、再開)、`hub_instruction`、`hub_session_stopped`(停止、close)、`hub_access_denied`。後の段階の案: `hub_answer`、`hub_device_added`、`hub_device_revoked`。指示の本文は監査に平文で残さない(HMAC)。指示(`prompt`)と返事(`reply`)の全文は本文ログに残し、`task_id` は指示の ID。秘密の扱いと保存期間は本文ログの既存の規則のとおり。

### 5.6 Linux を前提にする部分と、Mac 対応

最初は自宅の Linux ホストで動かす。Hub の本体(`core/hub/`、端末 API、バックエンドの操作)は OS に依存させず、差が出る部分をブリッジの起動と接続、配備の手順に集める。

| 項目 | Linux(最初) | Mac(後の段階) |
|---|---|---|
| ブリッジの常駐 | systemd(ユーザーのサービス。ログアウト後も動かす設定) | launchd。実装と手順が要る |
| コンテナとブリッジの接続 | Unix ソケットをディレクトリごとマウント | Docker Desktop for Mac でホストのソケットを共有できるかは**未確認**。できなければホスト内に限った TCP とトークン |
| ソケットの権限(uid/gid 10001) | ホストのグループと権限で絞る。rootless のランタイムでは ID の対応が変わる | ファイル共有での uid/gid の扱いは**未確認** |
| ソケットの置き場所 | `/run/` 配下など | `/run/` はないので別の場所。パスの長さの上限も短い |
| コンテナからホストを指す名前 | `host.docker.internal` は `extra_hosts` の追加が要る(README) | 追加なしで使えるかは**未確認** |
| 秘密を持つプロセスの保護 | `PR_SET_DUMPABLE`(bot は実装済み。ブリッジでも使う) | 今の実装は Linux 以外では何もしない。代わりの方法は**未確認** |
| `sysinfo`(`/proc/meminfo`、`nvidia-smi`) | そのまま使える | コンテナでは仮想マシン側の値になると推測。GPU の表示は使えない見込み(**未確認**) |
| イメージと CPU | 今の CI と `check_docker.sh` の対象 | Apple Silicon(arm64)でのビルドと動作は**未確認** |
| Orca | 1.4.323 の実機で確認(4.1 節) | `orca serve` はパッケージ版だとデスクトップのログインが要る(help の記述)。ほかは**未確認** |
| Tailscale Serve | 6.1 節の確認が要る | アプリ版での使い方は**未確認** |
| 常時稼働 | サービスとして動かす | スリープすると止まる。対策は**未確認** |

- 接続先は設定で `unix:` と `tcp:`(ホスト内だけ)を切り替えられる形にするが、最初に実装するのは `unix:` だけ。
- `flock`(`data_dir` のロック)、シグナル、プロセスグループは macOS にもある機能だが、Mac での動作は**未確認**。
- M3 の code-interpreter(rootless Podman)の Mac 対応は、この表の外(**未確認**)。

## 6. 端末 API(Cardputer Zero、Tab5、StackChan、Muse)

### 6.1 待ち受け先

- **インターネットに公開しない。** DESIGN 1.1 の 5 は「インターネットからの受信ポートを開けない」として保つ(1.3 節の #2)。
- コンテナのポートはホストの `127.0.0.1` だけに出し、ホストの Tailscale Serve で tailnet 内に公開する方式にする。公開する方式(Funnel)は使わない。Serve の挙動は、導入時に公式文書で確認する(未確認)。
- tailnet 内でも、トークンの認証は省かない。ネットワーク側のアクセス制御で、接続できる端末も絞る。

### 6.2 認証と権限

- 端末ごとにランダムなトークン(256 ビット)を発行する。保存するのは HMAC だけ。発行はホストの CLI(`tsumugi hub device add`)で行い、**Discord に流さない**。
- トークンは端末の種類と権限に限定する。期限(既定 90 日)、`device list`、`device revoke` を持つ。失効は即時で、接続中の配信も切る。回答や指示を受けるたびに、トークンと権限を確かめる。
- 端末は、登録した admin の代理になる。監査には、本人と端末の両方を残す。
- 失敗した認証は回数を制限し、監査に残す。本文の大きさと頻度に上限を置く。

下の表は、端末の種類ごとの**既定の権限**(○)。発行時に減らせる。× の権限は、その種類には付けられない(コードで拒否する)。

| 権限 | 内容 | Cardputer Zero / Tab5 | StackChan | Muse |
|---|---|---|---|---|
| `state` | 表情と件数だけ(承認待ちがあることも分かる) | ○ | ○ | ○ |
| `read` | 会話、質問、ログの要約 | ○ | × | × |
| `instruct` | 指示 | ○ | × | ○ |
| `answer` | 質問への回答 | ○ | × | × |
| `interrupt` | 中断、停止 | ○ | × | × |
| `approve` | 外部の承認要求への許可と拒否(6.3 節) | ○(条件付き) | × | × |

- **StackChan と Muse は、承認要求を知らせるだけ**にする(強い権限を持たせない)。質問への回答は実質の許可になることがあるので、付けない。
- Muse がどこで動き、何を送れるかは未確認。

### 6.3 端末からの承認

**Orca の承認は、端末からは通知と拒否だけ**にする(全文が取れず常に `complete=False` になり、CLI からの許可には Orca の設定が要る)。全文を渡せる版が出たら見直す。以下の条件は、`approval: relay` のバックエンドに適用する。

端末で**許可**できるのは、次をすべて満たすときだけ。判定は Hub が行い、端末の表示だけに頼らない。

- トークンが有効で `approve` の権限があり、その admin に承認の資格がある。
- `PendingPrompt.complete` が真で、対象の全文を送れる。省略した要約では許可させない。
- 全文がその種類の端末の表示の上限に収まり、添付ファイルがない。上限は、登録時の端末の種類ごとに Hub が持つ。
- 端末が、受け取った全文のハッシュを回答に付ける。

満たさないときは、端末に「**拒否**」と「**Discord で開く**」(該当のスレッドの案内。Orca の場合は「Orca の画面で確認」の案内)だけを出し、`allow` が送られても Hub が拒否する。端末側は、全文を最後まで表示してから許可を押せるようにする。Hub は画面に本当に表示されたかまでは確かめられないので、端末のソフトウェアは自分で管理するものに限る。

### 6.4 状態の配信

- `GET /v1/state`(現在の全体)と、`GET /v1/events?after=<連番>`(SSE)。SSE が使いにくい端末は、同じ URL をロングポーリングする。
- 指示は `POST /v1/sessions/{id}/messages`、承認の回答は `POST /v1/approvals/{id}`。端末が付ける ID で、二重の送信を防ぐ。
- Cardputer Zero は Tailscale で接続する。Tab5 と StackChan はマイコンなので、tailnet への接続方法は**未確認**。端末の段階に入る前に確かめ、できなくてもインターネットには公開しない。
- HTTP サーバーは `aiohttp`(`discord.py` の依存で入っている。直接の依存として明記する)。

## 7. 段階的な実装計画

前提: Hub 本体は、**`personal` の実機確認(DESIGN 8 章の M1 の残り)を終えてから**始める。 2026-12-28 に一部を確認済み([SMOKE_TEST.md](SMOKE_TEST.md) の実施記録)で、チェックリストの残りがある。H0 は 2026-12-28 に行った(4.1 節)。H1 以降は M3(lab の強化)より先に行う(10 節の U4)。M2(Slack)とは独立。P は tsumugi に接続しないので、実機確認も Hub 本体も待たずに、いつでも行える。

| 段階 | 内容 | 完了条件 | テスト |
|---|---|---|---|
| **P: Activity の試作** | 8 節 | 8.3 節の基準で、方式を判定した記録がある | 実機の手動確認 |
| H0: 接続の確認(済) | Orca を手で操作し、常駐プロセスから開始、状態、質問、承認、停止ができるか、承認の通知に操作の全体が含まれるかを確かめた(Linux) | 2026-12-28 に実施。結果と残る未確認は 4.1 節 | 実機の手動確認 |
| H1: 最小の範囲 | Orca のバックエンド(**端末型**)、ブリッジ(Linux)、`hub` の設定と検証、開始(L3)、指示、状態、完了の通知、停止、スレッド対応。承認は中継せず「Orca の画面で答えてください」と通知する | 最初に、端末型で返事の全文が取れるかを確かめる。スレッドから開始して完了まで確認でき、再起動後も同じスレッドで続けられる。`lab` は起動を拒否 | `FakeBackend` の単体と結合テスト、設定の検証、ブリッジの引数の拒否、通知の重複の除去、通知なしの終了と停止の検出 |
| H2: 質問と承認(Discord) | 質問の回答(2 系統、4.1 節)、承認待ちの通知と拒否、`relay` のバックエンド向けの承認の中継と入口の間の調停(2.4 節) | Orca に `allow` を返す経路がない。`relay` でも承認なしに `allow` を返さない。どの順で答えても有効なのは 1 回 | 同時の回答(調停に偽の入口を 2 つつなぐ)、再送、期限後、再起動後、外部で先に回答、ID の取り違え、敵意のある出力、`deny_only` への `allow` の拒否 |
| H3: 端末 API と Cardputer Zero | 認証、状態の配信、指示、端末からの承認待ちの通知と回答(**Orca は拒否だけ**) | Cardputer Zero で指示でき、Orca の承認は拒否できる。失効が即時に効く。tailnet 外から届かない | 権限ごとの拒否、失効後の回答の拒否、`deny_only`・`complete=False`・長すぎる全文・添付ありの `allow` の拒否、ハッシュの不一致、Discord と端末の二重回答。到達性は手動確認 |
| H4: キャラクター | 状態の中継と Activity(P の結果による) | 状態の変化が Activity に反映される。本文が中継に出ない | 中継に送る内容の固定、認証、切断時の `offline` |
| H5: 拡張 | Tab5(端末からの承認を含む。Orca は拒否だけ)、`LocalBackend`、2 つ目のバックエンド、StackChan の動き(知らせるだけ)、音声 | Tab5 が Cardputer Zero と同じ条件で使える。既存の `AgentLoop` のテストが通ったまま包める | 端末の種類ごとの上限、Discord・Cardputer Zero・Tab5 の二重回答、バックエンド共通の契約テスト |
| H6: Mac 対応 | 5.6 節の差(常駐、接続方式、権限、手順)の確認と実装 | Mac で H1〜H3 の完了条件を満たす。5.6 節の未確認が解消 | 共通のテストを Mac でも実行、接続と権限の手動確認 |

## 8. Activity の試作(段階 P)

コードはまだ書かない。家の機器や tsumugi には**接続せず**、状態は画面内のボタンで手動で切り替える。

### 8.1 Discord の仕様(<https://docs.discord.com/developers/> で確認)

確認できた事実:

- Activity は iframe で動く Web アプリで、デスクトップ、Web、モバイルで動く。
- 通信は Discord のプロキシを通る。公開された URL を URL Mapping に登録する(Web とデスクトップは HTTPS が必須)。
- WebSocket は使える。WebRTC は使えない。
- 対応プラットフォームは既定で Web(デスクトップ)だけ。iOS と Android は Developer Portal で有効にする。
- 表示の形は、全面、ピクチャーインピクチャー、グリッドの 3 つで、アプリは切り替わりを受け取れる。
- App Launcher か、コマンドやボタンへの応答(`LAUNCH_ACTIVITY`)で起動する。
- 配布していない Activity を起動できるのは、自分と開発チームのメンバーだけ。

実機で分かったこと(2026-12-28、デスクトップ版アプリで、配布されている Activity の Letter League を使った):

- テキストチャンネルでは、上に映像、下にチャットが並ぶ。
- 最小化とポップアウトができる。
- ボイスチャンネルでは、チャットは見えないようだった(断定はしない)。

**未確認**(試作で確かめる): 自作の Activity でも同じ並びになるか(同じと推測)、チャット操作中の再生の継続、動画の自動再生の条件、最小化やポップアウト中の再生、iPhone と iPad の見え方。

### 8.2 確かめること

1. デスクトップ版の**テキストチャンネル**から起動し、映像とチャットが同時に見えるか(上下の並びでよい)。
2. チャットの入力、スクロール、スレッドを開く操作をしても、映像が続くか。別のチャンネルに移る、最小化する、ポップアウトするとどうなるか。
3. 短い動画のループと、状態の切り替え(途切れや黒画面)、操作なしの自動再生(無音、インライン再生で試す。これで再生できるというのは推測)。
4. iPhone と iPad で、映像とチャットを同時に見られるか。向きと、入力欄を開いたときの挙動。

### 8.3 判断の基準と代わりの案

**採用の条件**: デスクトップのテキストチャンネルで、(1) 映像とチャットが同時に見える(上下の並びでよい)、(2) チャットを操作しても映像が続く、(3) 操作なしか最初の 1 回の操作で再生が始まり、切り替えが気にならない。モバイルとボイスチャンネルは記録だけで、不採用の理由にしない。

| 結果 | 次の案 |
|---|---|
| 条件を満たす | Activity で H4 に進む(起動方法を手順に書く) |
| 同時に見えない、または映像が止まる | **代わり 1: 自作の Web 画面**(映像と会話の写しを同時に表示)。tailnet 内だけで配信し、会話の本文は外部に出さない。Discord の画面ではなくなり、非目標の例外(1.3 節の #3)の見直しが要る |
| Web 画面も作らない | **代わり 2: 状態が変わったときに、短い動画をチャットに投稿する**。追加の公開先が要らないが、常時の表示にならず、投稿が増える。自動再生されるかは未確認 |

P の結果: 2026-12-29 にデスクトップ版のテキストチャンネルで確認し、8.3 節の採用の条件を満たした。本番に進む(Agent Hub の後)。モバイルは未確認。

### 8.4 ページの置き場所

| 案 | 内容 | 評価 |
|---|---|---|
| **A(決定)** | Cloudflare Pages などの静的配信 | 家の機器に接続しない。後で状態の中継を同じサービスに足せる |
| B | GitHub Pages | 手軽。サブパスでの URL Mapping が使えるかは未確認。中継は別に要る |
| C | 開発機から cloudflared の一時トンネル | 公式の手順にあり早いが、開発機を一時的に公開する。「家の機器に接続しない」に反するので使わない |

コードはこのリポジトリの `activity/` に置く想定。映像は自作の仮素材にし、大きい動画はコミットしない。

### 8.5 オーナーが手で行う準備

1. 試作専用の Discord アプリを作る(`personal` や `lab` の bot と分ける)。
2. Developer Portal で Activities を有効にし、URL Mapping の `/` に静的配信のホストを登録する。
3. Installation で User Install と Guild Install を有効にする。
4. OAuth2 の Redirects に、仮の値として `https://127.0.0.1` を登録する(公式の手順)。
5. Activities の設定で、iOS を有効にする。
6. 非公開の確認用サーバーに、テキストチャンネルとボイスチャンネルを用意する。
7. 静的配信のアカウントを用意し、公開する。
8. 手元のデスクトップ版、iPhone、iPad で確認し、8.2 節の結果を記録する。

試作は利用者の認証をしないので、client secret は使わない想定(推測)。アプリの ID は秘密ではないが、リポジトリには実際の値を書かない(ビルド時に渡す)。

## 9. 本番のキャラクター映像と、状態の中継(H4)

Activity は公開された URL が必要なので、「自宅の機器を公開しない」と両立させる。

| 案 | 内容 | 評価 |
|---|---|---|
| **A(決定)** | 静的ページは外部の配信サービスに置く。自宅からは**状態の種類だけ**を外向きの HTTPS で中継サービスに送り、Activity は URL Mapping 経由で中継を読む | 自宅の受信ポートは不要。中継の実装と運用、認証が増える |
| B | 自宅の端末 API をトンネルで公開する | 中継は不要だが、自宅の機器をインターネットに公開する。非目標に反する |
| C | 状態を連動させず、Activity は待機の映像や手動切り替えだけ | 公開も中継も不要だが、目的を満たさない |

A の条件:

- 送るのは、表情の値(3.2 節)、時刻、インスタンスを区別する不透明な ID だけ。**指示、会話、ログ、リポジトリ名、パスは送らない。**
- 自宅から中継への書き込みは専用の鍵で認証する。
- 読み取りは、Activity の OAuth で利用者を確かめ、許可した本人だけに返す(client secret は中継側に置く)。中継の URL は、Discord を通さず直接たたける前提で作る。
- 一定時間更新がなければ `offline` にする。
- 状態の種類だけでも、いつ作業しているかは中継の事業者に分かる。

## 10. 決定事項

オーナーの回答(2026-12-28)。Q1〜Q8 の番号は、決定前の未決事項の番号。Q9 以降は H0 の結果を受けた決定。

| # | 項目 | 決定 | 日付 | 理由 |
|---|---|---|---|---|
| Q1 | 最初のエージェント | **Orca**。後から `AgentBackend` で変更、追加できる(2.3 節) | 2026-12-28 | 主に使う道具 |
| Q2 | セッション開始の承認 | 毎回ボタンで確認する | 2026-12-28 | ホストで長く動く実行役を作る操作で、以後は tsumugi の承認の対象外になる |
| Q3 | 外部の承認要求への回答 | Discord、Cardputer Zero、Tab5。全文を表示できる場合だけ許可。StackChan と Muse は知らせるだけ | 2026-12-28 | どこからでも答えたい。強い権限を持たせない端末は除く |
| Q4 | コンテナからの呼び方 | ホストのブリッジ(5.3 節の C) | 2026-12-28 | bot に渡す権限を固定の操作に絞れる |
| Q5 | 状態の中継(H4) | 静的配信と、状態だけの中継(9 節の A) | 2026-12-28 | 自宅を公開せず、本文を外に出さない |
| Q6 | M3 との順序 | M1 の実機確認の後に H0。H1 以降と M3 の順は H0 の結果で決める。P はいつでも行える | 2026-12-28 | Orca を操作できるかで作業量が変わる |
| Q7 | 試作のページの置き場所 | Cloudflare Pages などの静的配信(8.4 節の A) | 2026-12-28 | 家の機器に接続せず、中継を後で足せる |
| Q8 | 自宅のマシン | 最初は Linux、後で Mac にも対応(5.6 節、H6) | 2026-12-28 | 今の実装と検査が Linux 向け |
| Q9 | Orca の承認 | Discord と端末からは通知と拒否だけ。許可は Orca の画面で、内容を見てから行う。全文を渡せる版が出たら見直す | 2026-12-28 | 全文が取れず常に `complete=False` になる。CLI の許可は Orca の設定が要る |
| Q10 | Activity の試作の対象と条件 | デスクトップのテキストチャンネル向け。条件は「映像とチャットが同時に見える(上下の並びでよい)」 | 2026-12-28 | テキストチャンネルは上に映像、下にチャットの並びだった(8.1 節) |
| Q11 | H1 の Orca の起動の型 | 端末型(`terminal create` で権限モードを明示し、アタッチする)。確認ありに固定でき CLI で閉じられるようになったら見直す | 2026-12-28 | 外からのチャット型の起動は、確認を省く設定で動いた |
| Q12 | `events()` の形 | その時点でたまっている出来事を返して終わる(待ち続けない。繰り返し呼ぶのは `SessionManager`) | 2026-12-29 | 再接続やポーリングの制御を `SessionManager` に集約する(2.2 節) |
| Q13 | 同時セッション数 | 既定 2(`hub.max_sessions`、1〜8、超えたら開始を拒否)。`stop` は閉じず、`close` で枠が空く | 2026-12-29 | 長時間動く外部実行役の数を制限し、停止後の再開余地を残す(3.1 節) |
| Q14 | `resume` の扱い | 同じ `hub_sessions` の行の外部 ID を更新して `cursor` を消し、スレッドは変えない | 2026-12-29 | 1 スレッド = 1 セッションの対応を保ったまま同じ文脈で続ける(3.1 節) |
| Q15 | 返事の受け取り方 | Claude Code の `Stop` フックの `last_assistant_message` で受け取る。最初の版は Claude Code だけ | 2026-12-29 | `agent read`・`worker-read` は約 1,200 字で切れ、`Stop` フックは約 10,000 字でも完全一致した(4.1 節) |
| U1 | ワーカーへの `orca orchestration` 許可規則 | H1 では与えない | 2026-12-29 | 前方一致では引数を絞れず、ファイル送信や他端末の受信箱の読み取りに使われうる(10.1 節) |
| U4 | H1 以降と M3(lab の強化)の順 | H1 を M3 より先に行う | 2026-12-29 | H0 と端末型の返事の全文取得の確認が済んだため(7 節) |

### 10.1 未決事項

| # | 項目 | 推奨 | 決める時期 |
|---|---|---|---|
| U2 | Orca の対話式の質問に、`deny` の理由として回答を返すか | 返す。admin の回答として監査に残し、対話式の質問だけに使う | H2 の着手前 |
| U3 | Orca の承認待ちを、タイムアウトで自動拒否するか | しない。Orca の画面で後から許可できるように残し、通知し直す | H2 の着手前 |

**U1 の利点と危険(H1 では与えないと決定した背景)**

- 利点: ワーカーが `worker_done` を送れるので成功と失敗を区別でき、`ask` の質問が届き、`orchestration send` の追加指示を確認なしで読める。
- 危険: 前方一致の規則では引数を絞れないと推測する。`--body-file` でワーカーが読めるファイルを送れる。`--to` で他のエージェントに指示でき、`check` で他の端末のハンドルを指定すれば、その受信箱を読めると推測する(Orca にはハンドル以外の認証がない)。プロンプトインジェクションを受けたワーカーが、確認なしでこれらを使える。
- 推奨の場合の H1: 指示文に「報告と質問のコマンドは使わない」と書き(H0 の試行では守られたが、保証はない)、終了は `worker-show` で判定する。質問が必要になる H2 で、引数を固定した専用のコマンドを許可する案と合わせて見直す。
