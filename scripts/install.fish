#!/usr/bin/env fish
# kioku のサーバーを動かすマシンのセットアップ。何度実行しても同じ結果になる。
#
#   fish scripts/install.fish                  # 依存を入れ、launchd に登録する
#   fish scripts/install.fish --render DIR     # plist を DIR に書き出すだけ（確認用。何も入れない）
#   fish scripts/install.fish --with-sync      # mempalace からの移行用の取り込み（sync-sources）も登録する（既定では登録しない）
#   fish scripts/install.fish --no-backup      # 毎日のバックアップ（backup）を登録しない
#   fish scripts/install.fish --no-episodes    # 会話ごとの要約・対象・記述（episodes、毎日 3:00）を登録しない
#
# 前提: Homebrew、uv、git。Ollama と埋め込みモデルはこのスクリプトが入れる。
# tailnet への公開（tailscale serve）とトークンの配置は最後に案内する。

set -l repo (path resolve (status dirname)/..)
set -l render ""
set -l with_sync 0
set -l with_backup 1
set -l with_episodes 1
while set -q argv[1]
    switch $argv[1]
        case --render
            set render $argv[2]
            set -e argv[2]
        case --with-sync
            set with_sync 1
        case --no-backup
            set with_backup 0
        case --no-episodes
            set with_episodes 0
        case '*'
            echo "不明な引数: $argv[1]" >&2
            exit 2
    end
    set -e argv[1]
end

set -l jobs server embed
test $with_sync = 1; and set -a jobs sync-sources
test $with_backup = 1; and set -a jobs backup
test $with_episodes = 1; and set -a jobs episodes

function _render --argument-names repo src dst
    string replace -a @REPO@ $repo (string replace -a @HOME@ $HOME (cat $src)) > $dst
    plutil -lint $dst >/dev/null
end

if test -n "$render"
    mkdir -p $render
    for job in $jobs
        _render $repo $repo/launchd/org.kioku.$job.plist.in $render/org.kioku.$job.plist
        and echo "rendered $render/org.kioku.$job.plist"
        or exit 1
    end
    exit 0
end

for cmd in brew uv git
    command -q $cmd; or begin
        echo "$cmd が見つからない" >&2
        exit 1
    end
end

# Ollama（埋め込みと、あとで要約に使う LLM）
if not command -q ollama
    brew install ollama; or exit 1
end
if not pgrep -x ollama >/dev/null
    brew services start ollama; or exit 1
    sleep 3
end
for model in qwen3-embedding:4b qwen3.8:27b
    if not ollama list | string match -q "$model*"
        ollama pull $model; or exit 1
    end
end

cd $repo; and uv sync; or exit 1

mkdir -p $HOME/Library/Logs/kioku $HOME/.kioku $HOME/Library/LaunchAgents
chmod 700 $HOME/.kioku
for job in $jobs
    set -l plist $HOME/Library/LaunchAgents/org.kioku.$job.plist
    _render $repo $repo/launchd/org.kioku.$job.plist.in $plist; or exit 1
    launchctl bootout gui/(id -u)/org.kioku.$job 2>/dev/null
    # 外し終わるのを待ってから登録する（待たないと「入出力エラー」で登録に失敗することがある）
    for i in (seq 10)
        launchctl list | string match -q "*org.kioku.$job"; or break
        sleep 1
    end
    set -l registered 0
    for i in 1 2 3
        if launchctl bootstrap gui/(id -u) $plist 2>/dev/null
            set registered 1
            break
        end
        sleep 2
    end
    if test $registered = 0
        echo "登録に失敗: org.kioku.$job" >&2
        exit 1
    end
    echo "登録: org.kioku.$job"
end

echo
echo "残りの作業:"
echo "  1. トークン: ~/.kioku/token を置く（別のマシンから移すか、kioku serve が最初に作る）。権限は 600"
echo "  2. 公開:     tailscale serve --bg --https=443 http://127.0.0.1:8830"
echo "  3. 確認:     curl -s https://<host>.<tailnet>.ts.net/health"
echo "  4. バックアップ: 毎日 5:00 に ~/kioku-backups へ（docs/design.md §6.4）。別のマシンにも写すなら KIOKU_BACKUP_MIRROR"
