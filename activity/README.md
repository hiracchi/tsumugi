# キャラクター映像の試作ページ

試作(`docs/AGENT_HUB.md` 8 節)。tsumugi には接続しない。Activity 版は Discord の中で開かれたときだけ Discord のクライアントと通信(postMessage)し、外部のサーバーへの送信はしない。

映像はリポジトリに入れない。`jarvis-{idle,working,speaking,approval,done,troubled}.mp4`
(720x1280、H.264、音声なし)を用意して、1 ファイル版を作る。

```sh
python3 activity/build.py --videos <映像のフォルダ>
```

できた `activity/dist/jarvis-preview.html` をブラウザで開く。`activity/media/` に映像を置けば
`--videos` は省け、`activity/index.html` を直接開いて確かめることもできる。

- `?controls=0`: 下の確認用ボタンと確認表示を隠す(高さ 300px 以下か幅 320px 以下の小窓や PiP / Grid 表示でも隠れる)
- `?state=approval`: 最初の状態を指定する
- 状態と映像の対応は `app.js` の `STATES`

## Discord Activity 用の静的配信 zip を作る

Cloudflare Pages などの静的ホスティングに置く `activity/dist/jarvis-activity.zip` を作る。
OAuth や外部へのログ送信は行わない。映像は公開の場所に置かないため、zip には映像ファイルを入れない
(手元に映像が無くてもビルドできる)。

```sh
cd activity && npm ci --ignore-scripts
python3 activity/build_activity.py
```

HTML / CSS / JS / `_headers` / `THIRD_PARTY_LICENSES.txt` を `ZIP_DEFLATED` で格納し、
アセットには内容の SHA-256 先頭 12 文字を付けたファイル名を使う。

映像の取得元は `video-source.js` (`window.resolveClipUrl`) の 1 か所にまとめている。
1 ファイル版(`window.ACTIVITY_CLIPS` がある)以外では、開いた人が自分のパソコンから選んだ動画をブラウザ内で再生でき、映像が無い場合でも状態の表示・切り替えや完了から待機への戻りはそのまま動く。

`package.json` の `overrides` は GHSA-mrhx-c7xc-m3w5 のためのものです。SDK 2.5.0 は zod `^3.9.8` を要求しますが、実行時に使われるのは SDK 同梱の zod のコピー(`output/lib/zod`)で、npm の zod は bundle に入りません。同梱のコピーは overrides では直らないため、SDK を上げるときは overrides が要らなくなったかを確認してください。

## 手元の動画を選んで映す

選んだ動画はブラウザの中だけで使い、外部へは送信しない。

1. 映像が無いときは画面に「映像がありません」と表示されるので、「動画を選ぶ」ボタンを押す。
2. `jarvis-*.mp4`(6本: `idle`, `working`, `speaking`, `approval`, `done`, `troubled`)か `jarvis-videos.zip`(無圧縮または deflate、200MB まで、1 本 50MB まで)を選ぶ。選ぶ画面が開かないときは、画面にファイルをドラッグして落とすこともできる。
3. 一部だけ選んだ場合は、無い状態は待機の映像(`jarvis-idle.mp4`)で代えて再生する。下の確認用ボタン列にある「動画を選ぶ」から追加や上書きができる。

### ブラウザへの保存と消去

- 選んだ動画はブラウザ内の IndexedDB (`tsumugi-activity`) に保存され、次回開いたときは選び直さずに使える。
- 壊れているものやブラウザで再生できない形式(H.264 に未対応など)は保存せず、通知で知らせる。
- IndexedDB が使えない環境(「この環境では保存できないため、次回も選ぶ必要があります。」が表示される場合など)でも、そのタブを開いている間はメモリ上で再生できる。
- 保存した動画を消したいときは、下の確認用ボタン列にある「保存した動画を消す」を押す。メモリと IndexedDB の両方から削除され、映像が無い状態の案内表示に戻る。

## 状態の確認表示

`diag.js` が小さな確認表示を出す(横長では右上、縦長では確認用ボタンの下)。記録は画面内だけで扱い、外部送信や保存はしない。

- 接続: Discord SDK の接続状態(1 ファイル版や Discord の外では「Discord の外」)
- 表示の形: 現在のレイアウト(`focused` / `pip` / `grid`)と変化回数・直近 5 件の履歴
- 映像の停止: 500ms 以上 `currentTime` が進まなかった回数、合計秒数、最長秒数
- 自動再生の停止: `NotAllowedError` になった回数(`なし` / `あり(回数)`)
