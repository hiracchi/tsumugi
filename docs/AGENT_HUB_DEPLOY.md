# Agent Hub 配備手順書(personal・Linux)

`personal` インスタンスの bot(Docker Compose)と、ホスト側で外部エージェント(Orca 上の Claude Code)へ橋渡しする `tsumugi hub-bridge` を配備する手順です。設計の背景は [AGENT_HUB.md](AGENT_HUB.md) の 5 章を参照してください。

本文中の `BRIDGE_USER` はホストで `hub-bridge` を動かす利用者名、`/etc/tsumugi/personal` は bot の設定ディレクトリ(`TSUMUGI_PERSONAL_DIR`)の例です。自分の環境に合わせて置き換えてください。

## 1. 前提

- **Linux ホスト**、および **rootful の Docker**(Docker Engine と Compose プラグイン)。rootless Docker や `userns-remap` 環境ではコンテナ内外の GID の対応が変わるため未確認です。
- ホストに **Python 3.14 以上**、**uv**、**Orca**、**Claude Code** が導入されていること。
- `personal` インスタンス用の Discord bot 設定(`TSUMUGI_PERSONAL_DIR` 配下の `config.yaml` と `.env`)が用意されていること([README.md](../README.md) の「Docker Compose」を参照)。

## 2. 守れる範囲の注意

- 外部エージェント(Claude Code)は、ホスト上の `hub-bridge` と**同じ利用者(`BRIDGE_USER`)の権限**で動きます。開始後のエージェント内部の操作は tsumugi の承認(`ToolGate`)を通りません。
- ブリッジのコード、設定、トークン、状態は、**エージェントの作業場所(`workspaces`)の外**に置きます(重なると起動時に拒否されます)。
  - ブリッジのコード: 開発用とは別の専用 clone を `~/.local/share/tsumugi-hub/app` に置く
  - ブリッジの設定とトークンの環境ファイル: `~/.config/tsumugi-hub/`(ディレクトリ `0700`、ファイル `0600`)
  - ブリッジの状態(台帳とログ): `~/.local/state/tsumugi-hub`(`0700`)
- `hub-bridge.yaml` の `orca.protected_paths` には、設定のディレクトリ(`~/.config/tsumugi-hub`)、app のディレクトリ(`~/.local/share/tsumugi-hub/app`)、bot の `.env` があるディレクトリ(`/etc/tsumugi/personal` など)、データの控え(`~/tsumugi-backup`。会話などの秘密を含む)を絶対パスで指定し、同じ利用者で動くエージェントからの読み書きを禁じます。
- `compose.yaml`・`compose.hub.yaml` と bot の Docker image のビルド元になる clone も、エージェントの作業場所にしないでください(いまの bot を動かしている clone を別のディレクトリへ移す場合は、5 節のとおり Compose のプロジェクト名を揃えます)。

## 3. `sudo` が要る操作の一覧

導入でホストの管理者権限(`sudo`)が要るのは次の 4 つです。元に戻すとき(10.1 節)とソケットディレクトリの作り直し(12 節)にも使います。

| # | 操作 | 目的 |
|---|---|---|
| 1 | GID `10001` のグループを用意する | コンテナ内のプロセス(gid `10001`)にだけソケットディレクトリの通過とソケットへの接続を許す |
| 2 | `BRIDGE_USER` を GID `10001` のグループへ加える | `hub-bridge` がソケットの所有グループを `10001` に設定できるようにする |
| 3 | `tmpfiles.d` の設置と適用 | 再起動で消える `/run/tsumugi-hub` を `2750`(`BRIDGE_USER:10001`)で自動作成する |
| 4 | `loginctl enable-linger` の有効化 | ログアウト中やホスト再起動後もユーザーサービスで `hub-bridge` を常駐させる |

1. GID `10001` を使っているグループと利用者を確かめます。`getent group 10001` は主グループの利用者を表示しないため、`getent passwd` でも確かめます。
   ```sh
   getent group 10001
   getent passwd | awk -F: '$4==10001{print $1}'
   ```
   - `BRIDGE_USER` の主グループがすでに GID `10001` なら、ここでの `groupadd` と次の 2 の `usermod` は要りません。
   - グループがまだない場合は、専用グループを作ります。
     ```sh
     sudo groupadd --system --gid 10001 tsumugi-hub
     ```
   - 既に別の用途のグループや `BRIDGE_USER` 以外の利用者が GID `10001` を使っている場合は、そのグループの利用者がソケットを開けることを理解した上で使うか、配備を中止してください。
2. `BRIDGE_USER` の主グループが GID `10001` でない場合は、`BRIDGE_USER` だけをグループ `10001` に加えます(ほかの利用者は加えない)。
   ```sh
   sudo usermod -aG 10001 BRIDGE_USER
   ```
3. `deploy/tmpfiles.d/tsumugi-hub.conf` の `BRIDGE_USER` を実際の利用者名に書き換えて `/etc/tmpfiles.d/tsumugi-hub.conf` に置き、適用します。
   ```sh
   sudo systemd-tmpfiles --create /etc/tmpfiles.d/tsumugi-hub.conf
   ```
4. ユーザーサービスの常駐(lingering)を有効にします。
   ```sh
   sudo loginctl enable-linger BRIDGE_USER
   ```

**グループ追加後の注意**: 2 で `usermod -aG` を行ったあとも、すでに動いているユーザーの systemd(`systemd --user`)は古いグループ一覧のままです。lingering が有効だとログインし直しても `systemd --user` は再起動しないため、**ホストを再起動するのが確実**です。このホスト再起動は、必ず bot の `config.yaml` に `hub` の節を足す前(この時点)に済ませてください。動いている古い版の bot は `hub` の節を知らないため、先に足してからホストを再起動すると起動に失敗します。

## 4. 設定の用意

以下の操作は `BRIDGE_USER` で行います。

### 4.1 ブリッジ用の clone と状態ディレクトリ

```sh
mkdir -p ~/.local/share/tsumugi-hub ~/.config/tsumugi-hub ~/.local/state/tsumugi-hub
chmod 0700 ~/.local/share/tsumugi-hub ~/.config/tsumugi-hub ~/.local/state/tsumugi-hub
git clone <リポジトリの URL> ~/.local/share/tsumugi-hub/app
(cd ~/.local/share/tsumugi-hub/app && uv sync --locked --no-dev)
```

手元の管理用 clone から複製しても構いません。bot の image をビルドするコミットと同じコミットに揃えます。

### 4.2 トークンの作成と配布

トークン(32 バイト以上の乱数)を画面に出さず、コマンドの引数にも渡さずに作成して `hub-bridge.env` に書き込みます(既存ファイルがあれば上書きせず失敗します)。

```sh
(umask 077 && python3 -c '
import os, secrets
path = os.path.expanduser("~/.config/tsumugi-hub/hub-bridge.env")
with open(path, "x", encoding="utf-8") as f:
    f.write(f"PERSONAL_HUB_BRIDGE_TOKEN={secrets.token_urlsafe(32)}\n")
')
```

同じ行を、値は画面に出さずに既存の bot の `.env` へ追記します(`.env` がなければ新しく作らず失敗します。`.env` の末尾に改行がない場合は改行を補ってから追記します)。実行すると、追記したか、すでに同じ名前の行があるため追記しなかったかだけを表示します。

```sh
(umask 077 && TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal python3 -c '
import os, sys
key = "PERSONAL_HUB_BRIDGE_TOKEN"
src = os.path.expanduser("~/.config/tsumugi-hub/hub-bridge.env")
dst = os.path.join(os.environ["TSUMUGI_PERSONAL_DIR"], ".env")
if not os.path.isfile(dst):
    sys.exit(f"エラー: {dst} がありません")
with open(src, encoding="utf-8") as f:
    line = next(x.strip() for x in f if x.startswith(key + "="))
with open(dst, encoding="utf-8") as f:
    existing = f.read()
if any(x.lstrip().startswith(key + "=") for x in existing.splitlines()):
    print(f"{key} はすでに {dst} にあるため、追記しませんでした")
else:
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    with open(dst, "a", encoding="utf-8") as f:
        f.write(f"{prefix}{line}\n")
    print(f"{key} を {dst} に追記しました")
')
```

`すでに ... にあるため、追記しませんでした` と出たときは、`hub-bridge.env` と値が違うと接続時に `unauthorized` になるため、bot の `.env` から古い `PERSONAL_HUB_BRIDGE_TOKEN=` の行を消してからやり直してください。

### 4.3 ブリッジの設定(`hub-bridge.yaml`)

`configs/hub-bridge.example.yaml` を `~/.config/tsumugi-hub/hub-bridge.yaml` にコピーし、権限を `0600` にします。

```sh
cp ~/.local/share/tsumugi-hub/app/configs/hub-bridge.example.yaml \
  ~/.config/tsumugi-hub/hub-bridge.yaml
chmod 0600 ~/.config/tsumugi-hub/hub-bridge.yaml
```

YAML 内では `~` は展開されないため、`state_dir`、`workspaces`、`orca.cli`、`orca.claude`、`orca.worktree`、`orca.protected_paths` はすべて**絶対パス**で記入します(`which orca` と `which claude` で実行ファイルの場所を確認します)。`orca.protected_paths` には次の 4 つを絶対パスで入れます。

- `~/.config/tsumugi-hub` の絶対パス(設定と `hub-bridge.env` がある場所)
- `~/.local/share/tsumugi-hub/app` の絶対パス(ブリッジのコード)
- `/etc/tsumugi/personal`(bot の `.env` があるディレクトリ)
- `~/tsumugi-backup` の絶対パス(データの控え。会話などの秘密を含む)

### 4.4 bot の設定(`config.yaml`)の `hub` 節

**追加する時期**: 動いている古い版の bot は `config.yaml` の `hub` の節を知らず、再起動(ホストの再起動を含む)すると起動に失敗します。そのため、**`hub` の節は切り替えの直前(6 節で bot を止めて image をビルドした後、7 節で起動する前)に足します。足す前の `config.yaml` は控えておきます。**

`configs/personal.example.yaml` を元にした `/etc/tsumugi/personal/config.yaml`(`instance.profile: personal`、グループ `10001`・権限 `0640`)に足す内容は次のとおりです。`bridge.socket` は `/run/tsumugi-hub/bridge.sock` にし、`workspaces` のキーは `hub-bridge.yaml` と同じ名前にします(実パスはここには書きません)。

```yaml
hub:
  enabled: true
  max_sessions: 2
  bridge:
    socket: /run/tsumugi-hub/bridge.sock
    token_env: PERSONAL_HUB_BRIDGE_TOKEN
  workspaces:
    - tsumugi
  device_api:
    enabled: false
```

`/tg agent` は Discord サーバーのテキストチャンネルにスレッドを作るため、`adapters` の `allowed_guilds` に対象サーバーが含まれていることと、bot にスレッド作成・メッセージ送信・リアクション追加の権限があることを確認してください(DM では使えません)。

### 4.5 作業場所の信頼とサンドボックスの確認

- **作業場所の信頼**: `workspaces` に指定した各ディレクトリを `BRIDGE_USER` で一度 `claude` で開き、信頼の確認画面(`Trust this folder?`)が出たら内容を自分で判断して信頼しておきます(確認画面が残っているとブリッジからの起動は失敗します)。
- **Bash サンドボックスの確認(`orca.allow_shell: true` にする人だけ)**: 既定は `allow_shell: false` で、シェル(`Bash` と `Monitor`)は無効です。`allow_shell: true` にする場合だけ、Claude Code で `/sandbox` を実行して Bash サンドボックスが起動することを確かめてください。起動しない環境では、守りを緩める設定変更は行わず `allow_shell: false` のまま使います。

## 5. 確認(起動の前)

起動する前に、ユーザーの systemd 環境での設定・権限検査、Orca の状態、Compose のプロジェクト名と定義を順に確かめます。

```sh
systemd-run --user --wait --pipe --collect \
  -p EnvironmentFile="$HOME/.config/tsumugi-hub/hub-bridge.env" \
  "$HOME/.local/share/tsumugi-hub/app/.venv/bin/tsumugi" \
  hub-bridge --config "$HOME/.config/tsumugi-hub/hub-bridge.yaml" --check
```

`ブリッジの設定と権限: OK` と出れば成功です(`--check` はファイルやソケットを一切作りません)。

続けて、ホストで Orca が動いていることを確かめます。後の `hub-check`(7 節)が確かめるのはブリッジのソケットへの接続とトークンだけで、Orca が動いているかは分かりません(接続先の `capabilities()` は固定値を返すため)。Orca の稼働は `orca status` で確かめます。

```sh
orca status
```

**Compose のプロジェクト名と実行ディレクトリ**: 今まで使っていたのと別のディレクトリから `docker compose` を実行すると、Compose のプロジェクト名(既定はディレクトリ名)が変わり、**空の新しい volume** ができてしまいます。これ以降の `docker compose` の操作はすべて、**今の bot を起動しているのと同じ clone のディレクトリ**で行ってください(別のディレクトリで行う場合は、毎回同じ `-p <プロジェクト名>` を付けます)。`docker compose ls` で今のプロジェクト名と Compose ファイルの場所を確かめてから、定義を検査します。

```sh
docker compose ls
TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
  docker compose -f compose.yaml -f compose.hub.yaml config --quiet
```

## 6. データの控えと DB の移行

既存の bot を更新して Agent Hub を有効にする場合は、image の作り直しと起動の前に控えを取ります。

- **今の image の退避**: image をビルドし直す前に、動いていた image に別のタグを付けて残します。
  ```sh
  docker tag tsumugi:latest tsumugi:pre-hub
  ```
- **`/data` の控え**: 2 回目以降に入れ子にならないよう、`~/tsumugi-backup/<日時>/data` のように毎回別の場所を作ります(後の節でも変数 `BACKUP` を使います)。控えには会話履歴や本文ログなどの秘密が含まれるため、`0700` のディレクトリを用意し、**bot を止めてから** volume 内の `/data` を `docker compose cp` で取り出します。
  ```sh
  BACKUP=~/tsumugi-backup/$(date +%Y%m%d-%H%M%S)
  mkdir -p "$BACKUP" && chmod 0700 ~/tsumugi-backup "$BACKUP"
  TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal docker compose stop tsumugi-personal
  TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
    docker compose cp tsumugi-personal:/data "$BACKUP/data"
  ```
- **DB の移行**: Agent Hub 対応版では `tsumugi.db` にマイグレーション `0004`〜`0006` が入ります。ダウングレードはないため、**古い版の tsumugi は移行後の DB を開けません**。また、未適用のマイグレーションが当たる直前には、`/data` の中にも自動で控え `tsumugi.db.pre-migrate-v<N>-<日時>.bak`(`0600`)が作られます。

控えを取ったら、ブリッジの app と同じコミットから bot の image をビルドします。

```sh
docker build -t tsumugi:latest .
```

## 7. 起動

1. ユーザーサービスの unit を配置して起動し、ログを確かめます。
   ```sh
   mkdir -p ~/.config/systemd/user
   cp ~/.local/share/tsumugi-hub/app/deploy/systemd/tsumugi-hub-bridge.service \
     ~/.config/systemd/user/tsumugi-hub-bridge.service
   systemctl --user daemon-reload
   systemctl --user enable --now tsumugi-hub-bridge.service
   journalctl --user -u tsumugi-hub-bridge.service -n 50 --no-pager
   ```
2. 切り替えの直前に、足す前の `/etc/tsumugi/personal/config.yaml` を控え、4.4 節の `hub` の節を足します。そのあと新しい image の一時コンテナから `check-config` で設定を確かめます。
   ```sh
   (umask 077 && cp /etc/tsumugi/personal/config.yaml "$BACKUP/config.yaml")
   # /etc/tsumugi/personal/config.yaml に 4.4 節の hub の節を足す
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml -f compose.hub.yaml \
     run --rm --no-deps tsumugi-personal \
     tsumugi check-config --config /config/config.yaml
   ```
   `設定は有効です` と出ることを確認します。
3. bot 本体を起動する前に、一時コンテナから `hub-check` でブリッジのソケットへの接続とトークンを確かめます(DB も `DataDirLock` も Discord も使わないため、動いている bot があっても影響しません。Orca が動いているかは `hub-check` では分からないため、5 節の `orca status` で確認しておきます)。
   ```sh
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml -f compose.hub.yaml \
     run --rm --no-deps tsumugi-personal \
     tsumugi hub-check --config /config/config.yaml
   ```
   `ブリッジへの接続: OK` と出ることを確認します。
4. bot を起動します。**以後の `up` や更新でも、毎回 `-f compose.yaml -f compose.hub.yaml` の 2 つを指定してください。**
   ```sh
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml -f compose.hub.yaml up -d tsumugi-personal
   ```

## 8. Discord での最初の試し方

`auth.admins` に登録した利用者で、許可サーバーのテキストチャンネルから試します(既定のコマンド名は `/tg` です)。最初はファイルを変更しない小さな指示から始めます。

1. **開始の承認で「拒否」を試す**:
   `/tg agent start` で `workspace`(例: `tsumugi`)と `instruction`(例: `直下のファイル構成を見て 3 行で要約してください。ファイルは変更しないでください。`)を送ります。`ツール: hub.start_session`・`レベル: L3` と注意書き(`注意: 開始した後の外部エージェントの操作は、tsumugi の承認の対象外です。`)の付いた承認画面が出るので、**`拒否`** ボタンを押し、`承認されなかったため、実行しませんでした。` と返ってスレッドが作られないことを確かめます。
2. **開始の承認で「承認」を試す**:
   もう一度同じ `/tg agent start` を実行し、内容を確認して **`承認`** ボタンを押します。スレッド `agent: <workspace>` が作られ、スレッド内に `開始しました(セッション ...、作業場所 ...)。` と `このスレッドへの投稿は、外部エージェントへの指示になります。` が投稿されます。応答が終わると、返事と `完了しました。続きの指示は、このスレッドに投稿してください。` が届きます。
3. **追加の指示と確認待ち**:
   指示待ちの間にスレッドへ投稿すると、`👀` のリアクションが付いて指示が送られます。外部で権限の確認や質問が出たときは、`承認待ちです。Orca の画面で内容を確認して答えてください。` または `質問が届いています。Orca の画面で答えてください。` と通知されるので、Orca の画面で確認して答えます(Orca 側で拒否して止めた場合は `承認されなかったので、作業を止めて次の指示を待っています。続きはこのスレッドに投稿してください。` と投稿されます)。
4. **状態確認と停止・終了**:
   `/tg agent status` で状態(`指示待ち`、`実行中` など)を確かめ、スレッド内で `/tg agent stop` を実行して `停止しました。` になることを確認します。最後に `/tg agent close` を実行して `閉じました。` と表示され、同時セッションの枠が空くことを確かめます。

## 9. 止め方

**先に bot を止め(または `config.yaml` で `hub.enabled: false` にして反映し)、次にブリッジを止めます。**

```sh
TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
  docker compose -f compose.yaml -f compose.hub.yaml stop tsumugi-personal
systemctl --user stop tsumugi-hub-bridge.service
```

ブリッジを止めても、**Orca のタブで動いている作業は止まりません**。外部の作業も止める場合は、止める前に `/tg agent close`(または `/tg agent stop`)を実行するか、Orca の画面で端末タブを閉じてください。

## 10. 元に戻す方法

### 10.1 Hub だけを無効にする(同じ版の bot を使い続ける)

1. `/etc/tsumugi/personal/config.yaml` の `hub.enabled` を `false` にします(または `hub` の節を消します)。
2. 上書きファイル(`compose.hub.yaml`)を外し、`compose.yaml` だけで再作成します。
   ```sh
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml up -d tsumugi-personal
   ```
3. ホスト側のブリッジとソケットディレクトリも外す場合は、次を実行します。
   ```sh
   systemctl --user disable --now tsumugi-hub-bridge.service
   rm -f ~/.config/systemd/user/tsumugi-hub-bridge.service
   systemctl --user daemon-reload
   sudo rm -f /etc/tmpfiles.d/tsumugi-hub.conf
   rm -f /run/tsumugi-hub/bridge.sock /run/tsumugi-hub/.bridge.lock
   sudo rmdir /run/tsumugi-hub
   ```
4. 3 節のグループや常駐設定を戻す場合は、**自分でこの手順で足した・作った場合だけ**外します。
   - 3 節の 2 で `usermod -aG` により自分でこの手順で足した場合だけ: `sudo gpasswd -d BRIDGE_USER tsumugi-hub`(または足した先のグループ名)
   - 3 節の 1 で `groupadd` により自分でこの手順で専用グループを作った場合だけ: `sudo groupdel tsumugi-hub`
   - 3 節の 4 で有効にし、ほかに常駐させるユーザーサービスがない場合だけ: `sudo loginctl disable-linger BRIDGE_USER`

   グループから外した場合はホストを再起動します(コンテナ用の `config.yaml` のグループ `10001` は数値の GID で判定されるため影響しません)。

### 10.2 image を古い版(`tsumugi:pre-hub`)に戻す

古い版の tsumugi は `0004`〜`0006` が適用された DB を開けないため、**DB も移行前の控えに戻す必要があります。控えに戻すと、控えを取った後の会話履歴・監査ログ・承認記録は失われます。**

1. bot を止めます。
   ```sh
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml stop tsumugi-personal
   ```
2. `/etc/tsumugi/personal/config.yaml` から `hub` の節を消し(7 節で控えた `"$BACKUP/config.yaml"` の内容に戻す場合は、グループ `10001`・権限 `0640` を保ちます)、退避しておいた image を `tsumugi:latest` に戻します。
   ```sh
   docker tag tsumugi:pre-hub tsumugi:latest
   ```
3. 念のため現在の `/data` を別の場所に控えてから、6 節で控えた移行前の `tsumugi.db`(`BACKUP=~/tsumugi-backup/<6 節の日時>`)を書き戻します(`docker compose cp` でコンテナへ入れると、ファイルの所有者がコンテナの利用者(uid `10001`)にならず(コピー元の uid のままになる)、bot が DB に書けなくなるため、標準入力で渡してコンテナの利用者のファイルとして作ります)。
   ```sh
   ROLLBACK_BACKUP=~/tsumugi-backup/before-rollback-$(date +%Y%m%d-%H%M%S)
   mkdir -p "$ROLLBACK_BACKUP" && chmod 0700 ~/tsumugi-backup "$ROLLBACK_BACKUP"
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml cp tsumugi-personal:/data "$ROLLBACK_BACKUP/data"

   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml run --rm -T --no-deps --entrypoint sh tsumugi-personal -c 'umask 077 && cat > /data/tsumugi.db.restore && rm -f /data/tsumugi.db-wal /data/tsumugi.db-shm && mv /data/tsumugi.db.restore /data/tsumugi.db' < "$BACKUP/data/tsumugi.db"
   ```
   控え(`"$BACKUP/data"`)に `tsumugi.db-wal` がある場合(bot が正常に止まらなかった場合)は、`tsumugi.db` を置いた後に、同じ方法で `tsumugi.db-wal` も書き戻します。
   ```sh
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml run --rm -T --no-deps --entrypoint sh tsumugi-personal -c 'umask 077 && cat > /data/tsumugi.db-wal.restore && mv /data/tsumugi.db-wal.restore /data/tsumugi.db-wal' < "$BACKUP/data/tsumugi.db-wal"
   ```
4. 上書きファイルなしで起動します。
   ```sh
   TSUMUGI_PERSONAL_DIR=/etc/tsumugi/personal \
     docker compose -f compose.yaml up -d tsumugi-personal
   ```

## 11. 更新のしかた

bot の image とブリッジの clone(`~/.local/share/tsumugi-hub/app`)は、**必ず同じコミットに揃えて一緒に更新**します。

1. **止める順(bot → ブリッジ)**:
   - `docker tag tsumugi:latest tsumugi:pre-update` で今の image を退避する
   - bot を止め(`docker compose -f compose.yaml -f compose.hub.yaml stop tsumugi-personal`)、6 節と同様に `BACKUP=~/tsumugi-backup/$(date +%Y%m%d-%H%M%S)` で毎回別の場所を作って `/data` の控えを取る
   - ブリッジを止める(`systemctl --user stop tsumugi-hub-bridge.service`)
2. **コードと image の更新**:
   - ブリッジの clone(`~/.local/share/tsumugi-hub/app`)と image ビルド用の clone を同じコミットに更新する
   - ブリッジ側で `(cd ~/.local/share/tsumugi-hub/app && uv sync --locked --no-dev)` を実行し、5 節の `--check` を通す(`deploy/` のファイルに差分があれば反映する)
   - `docker build -t tsumugi:latest .` で新しい image をビルドする
3. **起動する順(ブリッジ → `hub-check` → bot)**:
   - `systemctl --user start tsumugi-hub-bridge.service` でブリッジを起動する
   - 7 節の `docker compose -f compose.yaml -f compose.hub.yaml run --rm --no-deps tsumugi-personal tsumugi hub-check --config /config/config.yaml` で `ブリッジへの接続: OK` を確かめる
   - `docker compose -f compose.yaml -f compose.hub.yaml up -d tsumugi-personal` で bot を起動する

## 12. 困ったとき

| 症状 | 原因 | 直し方 |
|---|---|---|
| コンテナが起動しない(`bind source path does not exist` など) | ホストに `/run/tsumugi-hub` がない(`create_host_path: false` のため自動作成しない) | `sudo systemd-tmpfiles --create /etc/tmpfiles.d/tsumugi-hub.conf` を実行し、`ls -ld /run/tsumugi-hub` で所有者 `BRIDGE_USER`・グループ `10001`・権限 `2750` を確かめる |
| `--check` で `環境変数 ... のトークンは 32 バイト以上にしてください` | 環境ファイルが読まれていない、変数名が `token_env` と違う、またはトークンが短い | `hub-bridge.env` の変数名と長さを確かめ、`systemd-run` に `-p EnvironmentFile=...` を付けて実行する |
| `--check` で `設定ファイルは、所有者以外が書けない権限にしてください` | `hub-bridge.yaml` にグループまたは他者の書き込み権限がある | `chmod 0600 ~/.config/tsumugi-hub/hub-bridge.yaml` |
| `--check` で `ディレクトリがありません` / `所有者が違います` / `権限が緩すぎます` / `所有グループを 10001 にしてください` | `/run/tsumugi-hub`(`2750`、グループ `10001`)または `state_dir`(`0700`)の所有者・グループ・権限が違う | `/etc/tmpfiles.d/tsumugi-hub.conf` の `BRIDGE_USER` を確認して再適用し、`chmod 0700 ~/.local/state/tsumugi-hub` を行う |
| `--check` で `実行する利用者が socket_gid のグループに属していません` | `BRIDGE_USER` が GID `10001` に入っていない、または追加後に `systemd --user` へ反映されていない | `sudo usermod -aG 10001 BRIDGE_USER` を確認し、ホストを再起動する |
| `--check` で `orca.cli` / `orca.claude` が `実行できるファイルではありません` | パスが違う、ディレクトリを指している、または実行権限がない | `which orca`・`which claude` で絶対パスを確認して `hub-bridge.yaml` を直す |
| `--check` で `workspaces.<キー> は、ブリッジの設定、状態、ソケットと重ならない場所にしてください` | 作業場所とブリッジの設定・状態・ソケット・`protected_paths` が重なっている | ブリッジの clone・設定・状態を作業場所の外に移す |
| `hub-check` で `ブリッジに接続できません(...)` | ブリッジが停止中、`compose.hub.yaml` の付け忘れ、またはソケットのグループ・権限の不一致 | `systemctl --user status tsumugi-hub-bridge.service` を確認し、`-f compose.yaml -f compose.hub.yaml` の両方を指定して実行する |
| `hub-check` で `ブリッジが断りました(unauthorized)` | `hub-bridge.env` と bot の `.env` のトークンが一致していない | 両方のファイルの `PERSONAL_HUB_BRIDGE_TOKEN` を同じ値に揃え、ブリッジの再起動と bot の `up -d --force-recreate` を行う |
| `orca status` が失敗する、またはセッション開始時に `Orca を呼び出せません` | ホストで Orca が動いていない(`hub-check` はソケットの接続とトークンだけを確かめるため、Orca が止まっていても分からない) | ホストで `orca status` を確認して Orca を起動する(ブリッジは再起動不要で回復する) |
| セッション開始時に `信頼の確認が出ている可能性があります` | 作業場所を Claude Code でまだ信頼していない | `BRIDGE_USER` でその作業場所を一度 `claude` で開き、内容を確認して信頼する |
| トークンを変更したい | 定期更新や漏えい疑いでのローテーション | `hub-bridge.env` と bot の `.env` を新しい同じトークンに書き換え、`systemctl --user restart tsumugi-hub-bridge.service` → `hub-check` → `docker compose -f compose.yaml -f compose.hub.yaml up -d --force-recreate tsumugi-personal` の順に反映する(`restart` だけでは `.env` が再読込されない) |
