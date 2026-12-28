#!/usr/bin/env bash
# ビルド済みのイメージを、compose.yaml と同じ制限 + ネットワークなしのコンテナで検査する。
#   scripts/check_docker.sh <イメージ>
# 設定はダミー値の例だけを使う。作ったコンテナとボリュームは、終了時に消す。
set -euo pipefail

export TSUMUGI_CHECK_IMAGE=${1:?usage: check_docker.sh <image>}
cd "$(dirname "$0")/.."

work=$(mktemp -d)
project="tsumugi-check-$$"
export TSUMUGI_PERSONAL_DIR=$work
compose=(docker compose -p "$project" -f compose.yaml -f scripts/compose.check.yaml)
cleanup() {
  "${compose[@]}" down --volumes >/dev/null 2>&1 || true
  rm -f "$work/config.yaml" "$work/.env"
  rmdir "$work"
}
trap cleanup EXIT

cp configs/personal.example.yaml "$work/config.yaml"
chmod 644 "$work/config.yaml" # コンテナの uid 10001 が読めるように(ダミー値だけ)
for name in PERSONAL RESEARCH LAB; do
  for key in DISCORD_TOKEN GEMINI_API_KEY AUDIT_HMAC_KEY; do
    echo "${name}_${key}=dummy-value-for-image-check"
  done
done >"$work/.env"

run() {
  "${compose[@]}" run --rm --no-deps --pull never -T tsumugi-personal "$@"
}

echo "== 制限の確認"
run sh -eu -c '
  test "$(id -u)" = 10001 || { echo "uid が 10001 ではありません" >&2; exit 1; }
  test "$(id -g)" = 10001 || { echo "gid が 10001 ではありません" >&2; exit 1; }
  grep -Eq "^[^ ]+ / [^ ]+ ro[, ]" /proc/mounts || { echo "/ が読み取り専用ではありません" >&2; exit 1; }
  grep -Eq "^[^ ]+ /tmp tmpfs [^ ]*noexec" /proc/mounts || { echo "/tmp に noexec がありません" >&2; exit 1; }
  grep -Eq "^CapEff:[[:space:]]+0+$" /proc/self/status || { echo "CapEff が 0 ではありません" >&2; exit 1; }
  grep -Eq "^CapBnd:[[:space:]]+0+$" /proc/self/status || { echo "CapBnd が 0 ではありません" >&2; exit 1; }
  grep -Eq "^Seccomp:[[:space:]]+2$" /proc/self/status || { echo "Seccomp が 2 ではありません" >&2; exit 1; }
  grep -Eq "^NoNewPrivs:[[:space:]]+1$" /proc/self/status || { echo "NoNewPrivs が 1 ではありません" >&2; exit 1; }
  awk "(\",\" \$4 \",\") ~ /,rw,/ && \$2 != \"/data\" && \$2 != \"/tmp\" && \
    \$2 != \"/proc\" && index(\$2, \"/proc/\") != 1 && \
    \$2 != \"/dev\" && index(\$2, \"/dev/\") != 1 { exit 1 }" /proc/mounts \
    || { echo "許可されていない書き込み可能なマウントがあります" >&2; exit 1; }
  for c in npm npx uv uvx pip; do
    if command -v "$c"; then echo "$c がイメージに残っています" >&2; exit 1; fi
  done
'

for name in personal research lab; do
  echo "== $name: check-config, migrate"
  config=/check/configs/$name.example.yaml
  # 例ごとに別の /data にする
  "${compose[@]}" down --volumes >/dev/null 2>&1
  out=$(run tsumugi check-config --config "$config" 2>&1) || { echo "$out" >&2; exit 1; }
  echo "$out"
  if grep -q "固定されていません\|実行時にダウンロード" <<<"$out"; then
    echo "版の固定の警告が出ています" >&2
    exit 1
  fi
  run tsumugi migrate --config "$config"
  run tsumugi audit verify --config "$config"
done

echo "== MCP サーバーの起動と、ツール一覧の突き合わせ"
run python /check/check_mcp_tools.py --config /check/configs/lab.example.yaml --record /check/tools.json
