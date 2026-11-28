#!/usr/bin/env fish
# kioku のログを回す。launchd の StandardOutPath / StandardErrorPath は増え続けるだけなので、
# 大きくなったものを gzip で世代に移してから、元のファイルを空にする（newsyslog は sudo が要るので使わない）。
#
#   fish scripts/rotate-logs.fish
#
# launchd はログを追記モードで開いているので、空にしたあとも書き込みは先頭から続く（プロセスの再起動は要らない）。
# 環境変数: KIOKU_LOG_DIR（~/Library/Logs/kioku）、KIOKU_LOG_MAX_BYTES（1 MiB）、KIOKU_LOG_KEEP（3 世代）

set -q KIOKU_LOG_DIR; or set -l KIOKU_LOG_DIR "$HOME/Library/Logs/kioku"
set -q KIOKU_LOG_MAX_BYTES; or set -l KIOKU_LOG_MAX_BYTES 1048576
set -q KIOKU_LOG_KEEP; or set -l KIOKU_LOG_KEEP 3

function _log
    echo (date '+%F %T')" $argv"
end

test -d $KIOKU_LOG_DIR; or exit 0

for f in $KIOKU_LOG_DIR/*.log
    test -f $f; or continue
    set -l size (wc -c < $f | string trim)
    test $size -gt $KIOKU_LOG_MAX_BYTES; or continue
    # 古い世代から順にずらす（.KEEP.gz は捨てる）
    command rm -f -- $f.$KIOKU_LOG_KEEP.gz
    if test $KIOKU_LOG_KEEP -gt 1
        for i in (seq (math $KIOKU_LOG_KEEP - 1) -1 1)
            test -f $f.$i.gz; and mv -- $f.$i.gz $f.(math $i + 1).gz
        end
    end
    gzip -c -- $f > $f.1.gz; or begin
        _log "warning: $f を圧縮できない。空にしない" >&2
        continue
    end
    chmod 600 $f.1.gz
    printf '' > $f
    _log "rotate: $f（$size バイト）"
end
