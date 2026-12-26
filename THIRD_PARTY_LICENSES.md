# 第三者のソフトウェアとライセンス

tsumugi 自体は [MIT](LICENSE) です。Docker イメージには、次の第三者のソフトウェアが含まれます。
イメージを配布する場合は、それぞれのライセンス本文と著作権表示を残したまま配布してください
(下の場所から削除しないこと)。版は `uv.lock`、`mcp-servers/`、`Dockerfile` を参照してください。
確認日: 2026-12-25。

| 対象 | ライセンス | イメージ内の本文の場所 |
|---|---|---|
| `@modelcontextprotocol/server-filesystem`、`server-memory` | Apache-2.0 への移行中で、一部は MIT(各パッケージの `LICENSE` に両方の説明) | `/opt/mcp/node/node_modules/<パッケージ>/LICENSE` |
| その依存の npm パッケージ | MIT、Apache-2.0、BSD-3-Clause、BlueOak-1.0.0 | 同上 |
| `wikipedia-mcp`、`duckduckgo-mcp-server` | MIT | `/opt/mcp/python/.venv/lib/python3.12/site-packages/*.dist-info/` |
| その依存の Python パッケージ | MIT、BSD、Apache-2.0、ISC、PSF-2.0、Unlicense など。`certifi` は MPL-2.0 | 同上 |
| tsumugi 本体の依存の Python パッケージ | MIT、BSD、Apache-2.0、PSF-2.0 など。`certifi` は MPL-2.0 | `/app/.venv/lib/python3.12/site-packages/*.dist-info/` |
| Node.js(実行ファイルのみ。同梱ライブラリを含む) | MIT ほか(本文に記載) | `/usr/local/share/licenses/node/LICENSE` |
| Python | PSF-2.0 | `/usr/local/lib/python3.12/LICENSE.txt` |
| Debian のパッケージ(ベースイメージ) | パッケージごと(GPL などを含む) | `/usr/share/doc/<パッケージ>/copyright` |

補足:

- `certifi`(MPL-2.0)は、変更せずにソースの形のまま含めています。
- `requests` の `NOTICE` は、その `dist-info` に含まれます。
- `fastmcp-slim`(Apache-2.0、`wikipedia-mcp` の依存)の wheel にはライセンス本文がありません。
  同じプロジェクトの `fastmcp` の `dist-info` にある Apache-2.0 の本文が適用されます。
- Debian のパッケージには GPL などのものがあります。イメージそのものを第三者に配布する場合は、
  対応するソースの入手方法(Debian のソースパッケージ)の案内も必要になります。
