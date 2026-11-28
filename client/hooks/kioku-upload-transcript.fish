#!/usr/bin/env fish
# ============================================================
# Claude Code の会話ログ（jsonl）を kioku のサーバーへ原文のまま送るフック
#   - SessionEnd / PreCompact: その会話の jsonl を送る（hook として呼ばれたとき）
#   - --backfill: 会話ログ（下の「対象」）のうち、未送信か変わったものをすべて送る（更新中のものも含む）
#   - --catchup:  取りこぼしの回収。更新が止まって QUIET 秒たち、前回の送信から変わっている jsonl だけを送る
#                 （launchd の org.kioku.upload-catchup が 15 分ごとに呼ぶ）。--dry-run で対象を表示するだけ
# 対象: Claude Code の ~/.claude/projects/*/*.jsonl と、Claude.app の Cowork（ローカルのエージェントモード）の
#       ~/Library/Application Support/Claude/local-agent-mode-sessions/*/*/local_*/.claude/projects/*/*.jsonl
#       （Cowork は終了時の hook が無いので、--catchup が拾う。サブエージェントと audit.jsonl は送らない）
# 送れなかったファイルは pending に残し、次回の実行で送り直す。
# --catchup が更新中のセッションを待つのは、長い会話を何度も丸ごと送って、保管庫に版が溜まるのを避けるため。
# 環境変数: KIOKU_URL（送り先。無ければ ~/.config/kioku/url を読む）、KIOKU_QUIET_SECONDS（更新が止まったとみなす秒数。既定 600）
# トークンは macOS Keychain（service: kioku）か ~/.config/kioku/token から読む。
#   seed: security add-generic-password -U -s kioku -a "$USER" -w '<token>'
# ============================================================

# 送り先: 環境変数 KIOKU_URL、なければ ~/.config/kioku/url（setup-client.fish が書く）。どちらも無ければ何もしない
set -l url "$KIOKU_URL"
test -z "$url"; and test -s "$HOME/.config/kioku/url"; and set url (string trim < "$HOME/.config/kioku/url")
set -l KIOKU_URL $url
test -n "$KIOKU_URL"; or exit 0
set -q KIOKU_QUIET_SECONDS; or set -l KIOKU_QUIET_SECONDS 600
set -l state_dir "$HOME/.local/state/kioku"
set -l pending "$state_dir/pending"
set -l sent "$state_dir/sent.tsv"
set -l log "$state_dir/upload.log"
mkdir -p $state_dir
touch $pending $sent

function _log --inherit-variable log
    echo (date '+%Y-%m-%d %H:%M:%S')" $argv" >> $log
end

set -l token ""
if command -q security
    set token (security find-generic-password -s kioku -w 2>/dev/null)
end
if test -z "$token"; and test -f "$HOME/.config/kioku/token"
    set token (string trim < "$HOME/.config/kioku/token")
end
if test -z "$token"
    # 定期の回収は黙って終わる（15 分ごとに記録を埋めない）。設定の不備は setup-client.fish --check で分かる
    contains -- --catchup $argv; and exit 0
    _log "skip: kioku のトークンがない（Keychain service=kioku または ~/.config/kioku/token）"
    exit 0
end

set -l host (hostname -s)

# 送る対象の会話ログを 1 行に 1 つ出す。一致しない glob は set なら空になる（printf の引数だとエラー）
function _transcript_files
    set -l code $HOME/.claude/projects/*/*.jsonl
    set -l cowork "$HOME/Library/Application Support/Claude/local-agent-mode-sessions"/*/*/local_*/.claude/projects/*/*.jsonl
    string join \n -- $code $cowork
end

# ファイルの指紋（大きさと更新時刻）。sent.tsv に記録し、変わっていなければ送らない
function _fingerprint
    if test (uname) = Darwin
        stat -f '%z:%m' $argv[1]
    else
        stat -c '%s:%Y' $argv[1]
    end
end

# ファイルの最終更新時刻（秒）
function _mtime
    if test (uname) = Darwin
        stat -f '%m' $argv[1]
    else
        stat -c '%Y' $argv[1]
    end
end

function _upload --inherit-variable KIOKU_URL --inherit-variable token --inherit-variable host --inherit-variable sent
    set -l path $argv[1]
    test -f "$path"; or return 0
    set -l fp (_fingerprint $path)
    if grep -qxF "$path	$fp" $sent
        return 0
    end
    set -l code (gzip -c "$path" | curl -s -o /dev/null -w '%{http_code}' -m 300 \
        -H "Authorization: Bearer $token" \
        -H 'Content-Encoding: gzip' \
        -H "X-Kioku-Host: $host" \
        -H "X-Kioku-Path: "(string escape --style=url -- $path) \
        --data-binary @- "$KIOKU_URL/v1/claude-code/transcripts")
    if test "$code" = 200
        # 同じパスの古い行を消してから記録する
        grep -vF "$path	" $sent > $sent.tmp
        mv $sent.tmp $sent
        printf '%s\t%s\n' $path $fp >> $sent
        return 0
    end
    _log "error: $code $path"
    return 1
end

function _retry_pending --inherit-variable pending
    set -l left
    for p in (cat $pending)
        _upload $p; or set -a left $p
    end
    printf '%s\n' $left | string match -rv '^$' > $pending
end

if contains -- --catchup $argv
    set -l dry 0
    contains -- --dry-run $argv; and set dry 1
    # 多重起動を避ける（mkdir は一つだけが成功する。30 分より古いロックは、落ちた実行の残りとして無効にする）
    set -l lock "$state_dir/catchup.lock"
    if test -d $lock
        test (math (date +%s) - (_mtime $lock)) -lt 1800; and exit 0
        rmdir $lock 2>/dev/null
    end
    test $dry = 0; and begin
        mkdir $lock 2>/dev/null; or exit 0
    end
    function _release --on-event fish_exit --inherit-variable lock
        rmdir $lock 2>/dev/null
    end
    # サーバーに届かないとき（オフライン、VPN から外れている、など）は、何も記録せずに終わる
    string match -q '*"ok":true*' -- (curl -s -m 8 $KIOKU_URL/health); or exit 0
    test $dry = 0; and _retry_pending
    set -l now (date +%s)
    set -l uploaded 0
    set -l failed 0
    set -l waiting 0
    for f in (_transcript_files)
        # 更新中のセッションは、止まるまで待つ
        if test (math $now - (_mtime $f)) -lt $KIOKU_QUIET_SECONDS
            set waiting (math $waiting + 1)
            continue
        end
        grep -qxF "$f	"(_fingerprint $f) $sent; and continue
        if test $dry = 1
            echo "送る対象: $f"
            set uploaded (math $uploaded + 1)
            continue
        end
        if _upload $f
            set uploaded (math $uploaded + 1)
        else
            set failed (math $failed + 1)
            echo $f >> $pending
        end
    end
    test $dry = 0; and sort -u $pending -o $pending
    test $dry = 1; and echo "kioku catchup（dry-run）: 対象 $uploaded 件、更新中で待つもの $waiting 件"
    if test $dry = 0; and begin; test $uploaded -gt 0; or test $failed -gt 0; end
        _log "catchup: uploaded=$uploaded error=$failed waiting=$waiting"
    end
    exit 0
end

if contains -- --backfill $argv
    set -l ok 0
    set -l ng 0
    for f in (_transcript_files)
        if _upload $f
            set ok (math $ok + 1)
        else
            set ng (math $ng + 1)
            echo $f >> $pending
        end
    end
    sort -u $pending -o $pending
    _log "backfill: ok=$ok error=$ng"
    echo "kioku backfill: ok=$ok error=$ng"
    exit 0
end

# hook として呼ばれたとき：stdin の JSON から会話ログのパスを取る
read -lz hook_input
set -l transcript_path (echo $hook_input | jq -r '.transcript_path // empty')
set -l event (echo $hook_input | jq -r '.hook_event_name // "unknown"')
_retry_pending
if test -n "$transcript_path"
    if _upload $transcript_path
        _log "ok[$event]: $transcript_path"
    else
        echo $transcript_path >> $pending
    end
end
exit 0
