#!/usr/bin/env fish
# kioku のバックアップ。正本だけを世代管理でコピーする（docs/design.md §6.4）。
#
#   fish scripts/backup.fish
#
# 取るもの:  archive/（元データ blobs、台帳 sources.jsonl、KG の追記ログ kg-events.jsonl、取り除きの記録 purges.jsonl、
#            claude.ai の取り込みの記録 claude-ai-imports.jsonl、MCP の使われ方の記録 mcp-usage.jsonl）と token。
#            保管庫の外にある、人が作ったもの・作り直せないもの（評価の問い eval/、事実の候補の判定 batch/review.jsonl）と、
#            設定（account・ui-users・backup-mirror）も同じ相対パスで取る
# 取らないもの: kioku.db（索引）。保管庫から `kioku rebuild` で作り直せる。意味検索の索引（埋め込み）は
#             作り直しに時間がかかるので、KIOKU_BACKUP_INDEX=1 のときだけ SQLite のバックアップ API でコピーする
#
# 世代: <KIOKU_BACKUP_DIR>/YYYYmmdd_HHMMSS/。変わっていない blob は前の世代とハードリンクで共有するので、
#       増えるのは新しい分だけ。完了するまでは .partial の名前で、検証に通ってから正式な名前にする
# 環境変数: KIOKU_HOME（~/.kioku）、KIOKU_BACKUP_DIR（~/kioku-backups）、KIOKU_BACKUP_KEEP（14 世代）、
#          KIOKU_BACKUP_INDEX（1 で索引も取る）、KIOKU_BACKUP_MIRROR（user@host:/path。最新の世代を rsync でも写す。未設定なら $KIOKU_HOME/backup-mirror の 1 行目）

set -q KIOKU_HOME; or set -l KIOKU_HOME "$HOME/.kioku"
set -q KIOKU_BACKUP_DIR; or set -l KIOKU_BACKUP_DIR "$HOME/kioku-backups"
set -q KIOKU_BACKUP_KEEP; or set -l KIOKU_BACKUP_KEEP 14
set -q KIOKU_BACKUP_INDEX; or set -l KIOKU_BACKUP_INDEX 0
# ミラー先は環境変数が無ければ $KIOKU_HOME/backup-mirror（1 行目）から読む。launchd は環境変数を渡さないので、ファイルで決める
set -l mirror "$KIOKU_BACKUP_MIRROR"
if test -z "$mirror"; and test -f $KIOKU_HOME/backup-mirror
    set mirror (string trim -- (head -n 1 $KIOKU_HOME/backup-mirror))
end
set -l ledgers sources.jsonl kg-events.jsonl purges.jsonl claude-ai-imports.jsonl mcp-usage.jsonl
# 保管庫の外で取るもの（$KIOKU_HOME からの相対パス。無ければ飛ばす）
set -l extra_files account ui-users backup-mirror batch/review.jsonl
set -l extra_dirs eval derived
set -l gen_pattern '^[0-9]{8}_[0-9]{6}$'

function _log
    echo (date '+%F %T')" $argv"
end

test -d $KIOKU_HOME/archive; or begin
    _log "error: $KIOKU_HOME/archive が無い" >&2
    exit 1
end
mkdir -p $KIOKU_BACKUP_DIR; and chmod 700 $KIOKU_BACKUP_DIR; or exit 1

set -l stamp (date +%Y%m%d_%H%M%S)
set -l dest $KIOKU_BACKUP_DIR/$stamp.partial
set -l prev ""
for d in $KIOKU_BACKUP_DIR/*
    string match -qr $gen_pattern (path basename $d); and set prev $d
end
mkdir -p $dest/archive/blobs; or exit 1

set -l link
test -n "$prev"; and set link --link-dest=$prev/archive/blobs

# blob は書き換わらない（内容のハッシュが名前）。台帳は追記されるので、blob → 台帳 → blob の順に 2 回写し、
# 台帳が指す blob が必ず入っているようにする
rsync -a $link $KIOKU_HOME/archive/blobs/ $dest/archive/blobs/; or begin
    _log "error: blobs のコピーに失敗" >&2
    exit 1
end
for f in $ledgers
    test -f $KIOKU_HOME/archive/$f; and cp -p $KIOKU_HOME/archive/$f $dest/archive/$f
end
rsync -a $link $KIOKU_HOME/archive/blobs/ $dest/archive/blobs/; or exit 1
test -f $KIOKU_HOME/token; and install -m 600 $KIOKU_HOME/token $dest/token
set -l extras_copied
for f in $extra_files
    test -f $KIOKU_HOME/$f; or continue
    mkdir -p (path dirname $dest/$f); and cp -p $KIOKU_HOME/$f $dest/$f; or begin
        _log "error: $f のコピーに失敗" >&2
        exit 1
    end
    set -a extras_copied $f
end
for d in $extra_dirs
    test -d $KIOKU_HOME/$d; or continue
    rsync -a $KIOKU_HOME/$d/ $dest/$d/; or begin
        _log "error: $d/ のコピーに失敗" >&2
        exit 1
    end
    set -a extras_copied $d/
end
if test "$KIOKU_BACKUP_INDEX" = 1; and test -f $KIOKU_HOME/kioku.db
    sqlite3 $KIOKU_HOME/kioku.db ".backup $dest/kioku.db"; or begin
        _log "error: 索引のバックアップに失敗" >&2
        exit 1
    end
end

# 検証: 台帳が指す blob がすべて入っているか、台帳の末尾が読めるか
set -l tmp (mktemp -d)
jq -r '.sha256' $dest/archive/sources.jsonl 2>/dev/null | sort -u > $tmp/want
find $dest/archive/blobs -name '*.gz' | string replace -r '.*/' '' | string replace -r '\.gz$' '' | sort -u > $tmp/have
set -l missing (comm -23 $tmp/want $tmp/have | count)
set -l blobs (count (cat $tmp/have))
set -l ledger_lines (wc -l < $dest/archive/sources.jsonl | string trim)
set -l kg_lines 0
test -f $dest/archive/kg-events.jsonl; and set kg_lines (wc -l < $dest/archive/kg-events.jsonl | string trim)
command rm -rf $tmp
if test $missing -gt 0; or test $blobs -eq 0
    _log "error: 検証に失敗（台帳が指す blob のうち $missing 件がコピーされていない）。$dest を残す" >&2
    exit 1
end

begin
    echo "kioku backup $stamp"
    echo "blobs: $blobs"
    echo "sources.jsonl: $ledger_lines lines, sha256 "(shasum -a 256 < $dest/archive/sources.jsonl | string split ' ')[1]
    echo "kg-events.jsonl: $kg_lines lines"
    for f in claude-ai-imports.jsonl mcp-usage.jsonl
        test -f $dest/archive/$f; and echo "$f: "(wc -l < $dest/archive/$f | string trim)" lines"
    end
    echo "outside archive: $extras_copied"
    echo "index: "(test -f $dest/kioku.db; and echo included; or echo "not included (kioku rebuild で作り直す)")
end > $dest/MANIFEST.txt
chmod -R go-rwx $dest
mv $dest $KIOKU_BACKUP_DIR/$stamp; or exit 1
_log "ok: $KIOKU_BACKUP_DIR/$stamp（blobs $blobs、台帳 $ledger_lines 行、KG $kg_lines 件、"(du -sh $KIOKU_BACKUP_DIR/$stamp | string split \t)[1]"）"

# ミラーに失敗しても、ローカルの世代と古い世代の整理は続ける。最後に終了コード 2 で知らせる（/ui/health に「失敗」と出る）
set -l mirror_failed 0
if test -n "$mirror"
    if rsync -a $KIOKU_BACKUP_DIR/$stamp/ $mirror/latest/
        _log "mirror: $mirror/latest"
    else
        _log "warning: ミラーに失敗（ローカルの世代は取れている）" >&2
        set mirror_failed 1
    end
end

# 古い世代を消す。名前が世代の形のものだけが対象で、blob は他の世代とハードリンクで共有しているので、
# 消しても新しい世代の中身は変わらない
set -l gens
for d in $KIOKU_BACKUP_DIR/*
    string match -qr $gen_pattern (path basename $d); and set -a gens $d
end
set -l extra (math (count $gens) - $KIOKU_BACKUP_KEEP)
if test $extra -gt 0
    for d in $gens[1..$extra]
        _log "prune: $d"
        command rm -rf -- $d
    end
end

# ログを回す（毎朝 1 回ここで。失敗してもバックアップの結果は変えない）
/opt/homebrew/bin/fish (status dirname)/rotate-logs.fish
or _log "warning: ログを回せなかった" >&2

test $mirror_failed -eq 0; or exit 2
