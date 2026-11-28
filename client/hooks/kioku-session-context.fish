#!/usr/bin/env fish
# ============================================================
# セッション開始時の引き継ぎ（Claude Code の SessionStart フック）
#   kioku のサーバーに作業ディレクトリ（cwd）を送り、そのプロジェクトの直近の日誌（決めたこと・未解決）、
#   決定ノート、KG の事実、直近のセッションを受け取って標準出力に出す。SessionStart の標準出力は
#   セッションの文脈に入るので、エージェントがツールを呼ばなくても前回の続きから始められる。
#   届かない・材料が無いときは何も出さずに終わる（セッションの開始を待たせない。最大 3 秒）。
# 環境変数: KIOKU_URL（問い合わせ先。無ければ ~/.config/kioku/url を読む）、KIOKU_CONTEXT_OFF（1 で何もしない）
# トークンは macOS Keychain（service: kioku）か ~/.config/kioku/token から読む（送信のフックと同じ）。
# ============================================================

# 送り先: 環境変数 KIOKU_URL、なければ ~/.config/kioku/url（setup-client.fish が書く）。どちらも無ければ何もしない
set -l url "$KIOKU_URL"
test -z "$url"; and test -s "$HOME/.config/kioku/url"; and set url (string trim < "$HOME/.config/kioku/url")
set -l KIOKU_URL $url
test -n "$KIOKU_URL"; or exit 0
# 応答を待つ上限（秒）。超えたら引き継ぎなしで始める
set -l timeout_seconds 3

test "$KIOKU_CONTEXT_OFF" = 1; and exit 0

set -l token ""
if command -q security
    set token (security find-generic-password -s kioku -w 2>/dev/null)
end
if test -z "$token"; and test -f "$HOME/.config/kioku/token"
    set token (string trim < "$HOME/.config/kioku/token")
end
test -n "$token"; or exit 0

# フックの入力（JSON）の cwd を使う。読めなければ今のディレクトリ
set -l cwd ""
if command -q jq
    set cwd (cat | jq -r '.cwd // empty' 2>/dev/null)
end
test -n "$cwd"; or set cwd $PWD

curl -s -f -m $timeout_seconds -G -H "Authorization: Bearer $token" \
    --data-urlencode "cwd=$cwd" "$KIOKU_URL/v1/context" 2>/dev/null
exit 0
