#!/usr/bin/env fish
# 会話ごとの要約・対象・記述（launchd から毎日 3:00、docs/design.md §5.6・§6.8）。
# 要約と記述は Claude（kioku digest、サブスクのトークンで claude -p）が会話を丸ごと読んで作り、対象はローカルの LLM（Ollama）が要約に付け、
# 記述の表を作り直し、最後に置き換え（R4）を判定する。
#
#   fish scripts/episodes.fish
#
# 環境変数: KIOKU_HOME（~/.kioku）、KIOKU_DIGEST_MAX_MINUTES（要約に使う時間の上限、既定 120 分。過ぎたら新しい会話に入らずに止め、続きは次の晩）、
#           KIOKU_TOPICS_MAX_MINUTES（対象に使う時間の上限、既定 60 分）、KIOKU_LINKS_MAX_MINUTES（置き換えの判定の上限、既定 60 分）、
#           KIOKU_DAILY_MAX_MINUTES（日ごとのまとめの上限、既定 20 分）、KIOKU_CLAUDE_TOKEN_FILE（既定 ~/.config/kioku/claude-token。同じフォルダの claude-token-* は上限のときの予備）、
#           KIOKU_REVIEW_MAX_MINUTES（対象ごとの整理の上限、既定 30 分）
# LLM の出力は derived/ のキャッシュ（digest-steps.jsonl・topic-steps.jsonl）と索引の表にだけ書き、保管庫（正本）には書かない。

set -q KIOKU_DIGEST_MAX_MINUTES; or set -l KIOKU_DIGEST_MAX_MINUTES 120
set -q KIOKU_TOPICS_MAX_MINUTES; or set -l KIOKU_TOPICS_MAX_MINUTES 60
set -q KIOKU_LINKS_MAX_MINUTES; or set -l KIOKU_LINKS_MAX_MINUTES 60
set -q KIOKU_DAILY_MAX_MINUTES; or set -l KIOKU_DAILY_MAX_MINUTES 20
set -q KIOKU_REVIEW_MAX_MINUTES; or set -l KIOKU_REVIEW_MAX_MINUTES 30
set -l repo (path resolve (status dirname)/..)
set -l kioku "$repo/.venv/bin/kioku"
# launchd の PATH には Homebrew が無い（claude は Homebrew の cask）
fish_add_path -g /opt/homebrew/bin

function _log
    echo (date '+%F %T')" $argv"
end

_log "digest（上限 $KIOKU_DIGEST_MAX_MINUTES 分）"
$kioku digest --backend cli --max-minutes $KIOKU_DIGEST_MAX_MINUTES
set -l rc $status

# mempalace から移した会話の要約（段階 R4.5）は 2026-11-28 に全部済んだので、夜の処理から外した。残りが出たら手で
# `kioku digest --backend cli --mempalace` を回す（§5.9）

# 対象はローカルの LLM。Ollama が起きていなければ飛ばす（次の晩にやり直す）
if curl -s -m 5 http://127.0.0.1:11434/api/tags >/dev/null
    _log "topics"
    $kioku topics --max-minutes $KIOKU_TOPICS_MAX_MINUTES
    set -l rc_topics $status
    test $rc -eq 0; and set rc $rc_topics
else
    _log "skip topics: Ollama に届かない"
end

# 記述の表は要約（digest のキャッシュ）と対象から作り直す（LLM は使わない。数秒）
_log "claims"
$kioku claims
set -l rc_claims $status
test $rc -eq 0; and set rc $rc_claims

# 置き換え（新しい記述が古い記述を閉じる）。新しい組だけを Claude（サブスクのトークンで claude -p）で判定する。
# 候補を作る埋め込みに Ollama を使う
if curl -s -m 5 http://127.0.0.1:11434/api/tags >/dev/null
    _log "links（上限 $KIOKU_LINKS_MAX_MINUTES 分）"
    $kioku links --backend cli --max-minutes $KIOKU_LINKS_MAX_MINUTES
    set -l rc_links $status
    test $rc -eq 0; and set rc $rc_links
else
    _log "skip links: Ollama に届かない"
end

# 対象ごとの整理（§5.9 の R7）。入力が変わった対象だけを Claude（claude -p）で読み、古くなった記述を閉じる。
# 閉じは置き換えの反映（links --apply）で当てるので、そのあとに当て直す
_log "review（上限 $KIOKU_REVIEW_MAX_MINUTES 分）"
$kioku review --backend cli --max-minutes $KIOKU_REVIEW_MAX_MINUTES
set -l rc_review $status
test $rc -eq 0; and set rc $rc_review
$kioku links --apply >/dev/null

# 日ごとのまとめ（昨日から 3 日分。入力が変わらない日はキャッシュから戻す）。置き換えの結果を見るので最後に回す
_log "daily（上限 $KIOKU_DAILY_MAX_MINUTES 分）"
$kioku daily --backend cli --max-minutes $KIOKU_DAILY_MAX_MINUTES
set -l rc_daily $status
test $rc -eq 0; and set rc $rc_daily
_log "done"
exit $rc
