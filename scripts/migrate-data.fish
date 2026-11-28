#!/usr/bin/env fish
# 別のマシンの保管庫とトークンをこのマシンの ~/.kioku に写し、索引を保管庫から作る。
# 保管庫は正本なので、索引（kioku.db）はコピーせず `kioku rebuild` で作る。何度流しても結果は同じ。
#   - 初回: 索引が無ければ新しく作る
#   - 2 回目以降（切り替え直前の差分）: 既にある索引（埋め込みつき）に、保管庫の差分だけを足す（--update）
# 移した後は、元のマシンの kioku のサービスを止めること（2 つの書き込み口を作らない）。
#
#   fish scripts/migrate-data.fish <元のホスト>

set -q argv[1]; or begin
    echo "usage: fish scripts/migrate-data.fish <source-host>" >&2
    exit 1
end
set -l src $argv[1]
set -l dest "$HOME/.kioku"
set -l repo (path resolve (status dirname)/..)
set -l kioku "$repo/.venv/bin/kioku"
set -l ssh_opts "ssh -o BatchMode=yes -o ConnectTimeout=10"

mkdir -p $dest; chmod 700 $dest

# 追記ログ（台帳と KG の事件）は、このマシンのほうが新しいときに上書きしない。
# このマシンで書かれた事件が、元のマシンの古いログで消えるのを防ぐ
for f in sources.jsonl kg-events.jsonl
    set -l here 0
    test -f $dest/archive/$f; and set here (wc -l < $dest/archive/$f | string trim)
    set -l there (ssh -o BatchMode=yes $src "wc -l < ~/.kioku/archive/$f 2>/dev/null || echo 0" | string trim)
    if test $here -gt $there
        echo "中止: $f はこのマシン（$here 行）のほうが $src（$there 行）より新しい。上書きしない" >&2
        exit 1
    end
end

rsync -a -e "$ssh_opts" --partial $src:.kioku/archive/ $dest/archive/; or exit 1
test -e $dest/token; or begin
    rsync -a -e "$ssh_opts" $src:.kioku/token $dest/token; or exit 1
end
chmod 600 $dest/token

if test -e $dest/kioku.db
    $kioku rebuild --update
else
    $kioku rebuild --into $dest/kioku.db
end
