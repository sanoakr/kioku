#!/usr/bin/env fish
# claude.ai のエクスポート（zip）を kioku に送る。サーバーが、自分のアカウントの会話だけを取り込む。
#
#   fish send-claude-export.fish <export.zip> [--delete]
#
# 組織のエクスポートには、他のメンバーの会話が全部入っている。サーバーは zip をメモリ上で読み、自分の会話だけを
# 保管庫に入れ、それ以外は捨てる（zip も保存しない）。--delete を付けると、取り込みに成功し、自分の会話が 1 件以上
# あったときだけ、このマシンの zip を削除する（他のメンバーの会話を手元に残さないため）。
# 環境変数: KIOKU_URL（必須。例 https://kioku.example.ts.net）。トークンは hook と同じ（Keychain か ~/.config/kioku/token）

set -q KIOKU_URL; or begin
    echo "KIOKU_URL is not set (e.g. https://kioku.example.ts.net)" >&2
    exit 1
end
set -l zip ""
set -l delete 0
for a in $argv
    switch $a
        case --delete
            set delete 1
        case '*'
            set zip $a
    end
end
test -f "$zip"; or begin
    echo "使い方: fish send-claude-export.fish <export.zip> [--delete]" >&2
    exit 2
end

# claude.ai のエクスポートか（conversations.json を含む zip か）を先に確かめる
unzip -Z1 "$zip" 2>/dev/null | string match -q '*conversations.json'; or begin
    echo "claude.ai のエクスポートではない（conversations.json が無い）: $zip" >&2
    exit 2
end

set -l token ""
command -q security; and set token (security find-generic-password -s kioku -w 2>/dev/null)
if test -z "$token"; and test -s "$HOME/.config/kioku/token"
    set token (string trim < "$HOME/.config/kioku/token")
end
test -n "$token"; or begin
    echo "kioku のトークンが無い（Keychain service=kioku か ~/.config/kioku/token）" >&2
    exit 1
end

set -l out (mktemp)
set -l code (curl -s -o $out -w '%{http_code}' -m 1800 -X POST \
    -H "Authorization: Bearer $token" -H 'Content-Type: application/zip' \
    --data-binary @"$zip" "$KIOKU_URL/v1/claude-ai/export")
cat $out | jq . 2>/dev/null; or cat $out
echo
if test "$code" != 200
    echo "送信に失敗した（HTTP $code）。zip は削除しない" >&2
    command rm -f $out
    exit 1
end

set -l own (jq -r '.own // 0' $out)
set -l warn (jq -r '.warning // ""' $out)
command rm -f $out
echo "取り込んだ: 自分の会話 $own 件"
if test $delete = 1
    if test "$own" -gt 0; and test -z "$warn"
        command rm -f -- "$zip"; and echo "zip を削除した: $zip"
    else
        echo "自分の会話が確認できなかったので、zip は削除しない" >&2
        exit 1
    end
end
