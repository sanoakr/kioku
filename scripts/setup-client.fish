#!/usr/bin/env fish
# このマシンの Claude Code の会話ログを kioku に送れるようにする。何度実行しても同じ結果になる。
#
#   fish setup-client.fish            # 設定を取得し、トークンを置き、既存のログをすべて送る
#   fish setup-client.fish --check    # 状態を見るだけ（何も変更しない）
#
# 環境変数:
#   KIOKU_URL          kioku のサーバー（必須。例 https://kioku.example.ts.net）
#   KIOKU_TOKEN_HOST   トークンを取る SSH 先（必須。~/.kioku/token を読む）
#
# 流れ: ① hook の配置と登録（client/hooks を ~/.claude/hooks に置き、settings.json に足す。取りこぼしの回収のジョブも登録する）
#       ② トークンを ~/.config/kioku/token に置く（Keychain は SSH 越しだと使えないので、ファイルにする）
#       ③ サーバーに届くか、トークンが通るかを副作用なしで確かめる
#       ④ Claude Code に kioku の MCP を登録する（未登録のときだけ。トークンを入れた ~/.claude.json は他人に読まれない権限にする）
#       ⑤ 既存のログを送る（hook の --backfill。変わっていないものは飛ばす）。以後は、取りこぼしを launchd のジョブが 15 分ごとに回収する
#       ⑥ 結果を表示する

set -l check 0
contains -- --check $argv; and set check 1
set -q KIOKU_URL; or begin
    echo "KIOKU_URL is not set (e.g. https://kioku.example.ts.net)" >&2
    exit 1
end
set -q KIOKU_TOKEN_HOST; or begin
    echo "KIOKU_TOKEN_HOST is not set (SSH host that holds ~/.kioku/token)" >&2
    exit 1
end

set -l hook "$HOME/.claude/hooks/kioku-upload-transcript.fish"
set -l token_file "$HOME/.config/kioku/token"
set -l state_dir "$HOME/.local/state/kioku"
set -l problems 0
set -l auth_ok 0

function _ok;    echo "  ✓ $argv"; end
function _ng;    echo "  ✗ $argv"; end
function _info;  echo "  · $argv"; end

echo "kioku クライアントの設定（このマシン: "(hostname -s)"、送り先: $KIOKU_URL）"
test $check = 1; and echo "（--check: 状態を見るだけ）"

# ① hook の配置と登録
echo; echo "① hook の配置と登録"
set -l repo (path resolve (status dirname)/..)
set -l hook_src "$repo/client/hooks"
set -l hook_dir "$HOME/.claude/hooks"
set -l settings "$HOME/.claude/settings.json"
set -l url_file "$HOME/.config/kioku/url"

for name in kioku-upload-transcript.fish kioku-session-context.fish
    if test -f $hook_dir/$name; and cmp -s $hook_src/$name $hook_dir/$name
        _ok "$name は最新"
    else if test $check = 1
        _ng "$name が無いか古い（--check なしで実行すると置く）"
        set problems (math $problems + 1)
    else
        mkdir -p $hook_dir; and install -m 755 $hook_src/$name $hook_dir/$name
        and _ok "$name を置いた"
        or begin
            _ng "$name を置けなかった"
            exit 1
        end
    end
end

# 送り先の URL。hook は Claude Code から呼ばれて環境変数を引き継がないので、ファイルに置く
if test -f $url_file; and test (string trim < $url_file) = "$KIOKU_URL"
    _ok "送り先の URL を $url_file に置いてある"
else if test $check = 1
    _ng "$url_file が無いか、$KIOKU_URL と違う"
    set problems (math $problems + 1)
else
    mkdir -p (dirname $url_file); and chmod 700 (dirname $url_file)
    printf '%s\n' $KIOKU_URL > $url_file; and _ok "$url_file に送り先の URL を書いた"
end

# Claude Code の settings.json への登録（足りないものだけを足す。足す前に .kioku-bak へ控えを取る）
# 形式: イベント名 スクリプト 制限時間（秒） 非同期（1 か 0）
set -l wanted "SessionEnd kioku-upload-transcript 300 1" "PreCompact kioku-upload-transcript 300 1" "SessionStart kioku-session-context 5 0"
for w in $wanted
    set -l f (string split " " $w)
    set -l present (jq -r --arg ev $f[1] --arg s $f[2] '[.hooks[$ev][]?.hooks[]?.command] | any(contains($s))' $settings 2>/dev/null)
    if test "$present" = true
        _ok "$f[1] に $f[2] が登録済み"
    else if test $check = 1
        _ng "settings.json の $f[1] に $f[2] が無い（--check なしで実行すると足す）"
        set problems (math $problems + 1)
    else
        test -f $settings; or begin
            mkdir -p (dirname $settings); and echo '{}' > $settings
        end
        test -f $settings.kioku-bak; or cp $settings $settings.kioku-bak
        jq --arg ev $f[1] --arg cmd "fish ~/.claude/hooks/$f[2].fish" --argjson to $f[3] --argjson async $f[4] \
            '.hooks //= {} | .hooks[$ev] = ((.hooks[$ev] // []) + [{hooks: [({type: "command", command: $cmd, timeout: $to} + (if $async == 1 then {async: true, statusMessage: "Sending the transcript to kioku..."} else {} end))]}])' \
            $settings > $settings.tmp; and mv $settings.tmp $settings
        and _ok "settings.json の $f[1] に $f[2] を足した（最初の控え: $settings.kioku-bak）"
        or begin
            _ng "settings.json を書き換えられなかった"
            exit 1
        end
    end
end

# 取りこぼしの回収（macOS の launchd。15 分ごとに、更新が止まった会話ログのうち未送信のものを送る）
if test (uname) = Darwin
    set -l job org.kioku.upload-catchup
    set -l plist "$HOME/Library/LaunchAgents/$job.plist"
    if launchctl list 2>/dev/null | string match -q "*$job"
        _ok "取りこぼしの回収のジョブ（$job）が動いている"
    else if test $check = 1
        _ng "取りこぼしの回収のジョブが無い（--check なしで実行すると登録する）"
        set problems (math $problems + 1)
    else
        mkdir -p $HOME/Library/LaunchAgents $HOME/.local/state/kioku
        string replace -a @HOME@ $HOME (cat $repo/client/launchd/$job.plist.in) > $plist; and plutil -lint $plist >/dev/null
        and begin
            set -l registered 0
            for n in 1 2 3
                if launchctl bootstrap gui/(id -u) $plist 2>/dev/null
                    set registered 1
                    break
                end
                sleep 2
            end
            if test $registered = 1
                _ok "取りこぼしの回収のジョブ（$job）を登録した"
            else
                _info "今は登録できなかった（SSH だけのマシンは、次に GUI でログインしたときに有効になる）"
            end
        end
        or begin
            _ng "plist を作れなかった"
            set problems (math $problems + 1)
        end
    end
else
    _info "取りこぼしの回収のジョブは macOS 専用（このマシンは hook の送信だけ）"
end

# ② トークン
echo; echo "② トークン"
set -l token ""
set -l token_new 0
if command -q security
    set token (security find-generic-password -s kioku -w 2>/dev/null)
end
if test -z "$token"; and test -s $token_file
    set token (string trim < $token_file)
end
if test -n "$token"
    _ok "トークンがある（値は表示しない）"
else if test $check = 1
    _ng "トークンが無い（Keychain service=kioku にも $token_file にも無い）"
    set problems (math $problems + 1)
else
    _info "$KIOKU_TOKEN_HOST から取得する"
    mkdir -p (dirname $token_file); and chmod 700 (dirname $token_file)
    set -l fetched (ssh -o BatchMode=yes -o ConnectTimeout=10 $KIOKU_TOKEN_HOST 'cat ~/.kioku/token' 2>/dev/null | string trim)
    if test -z "$fetched"
        _info "SSH で取れなかった。トークンを貼り付ける（入力は表示されない）"
        read -s -P "  token: " fetched
        echo
    end
    if test -n "$fetched"
        install -m 600 /dev/null $token_file
        printf '%s' $fetched > $token_file
        set token $fetched
        set token_new 1
        _ok "$token_file に置いた（権限 600）"
    else
        _ng "トークンが得られなかった"
        exit 1
    end
end
if test -f $token_file
    # BSD（macOS）と GNU（Linux）で stat の書き方が違う。GNU の -f はファイルシステムの情報を出すので、OS で分ける
    set -l mode
    if test (uname) = Darwin
        set mode (stat -f '%Lp' $token_file 2>/dev/null)
    else
        set mode (stat -c '%a' $token_file 2>/dev/null)
    end
    test "$mode" = 600; and _ok "$token_file の権限は 600"; or _ng "$token_file の権限が $mode（600 にする: chmod 600 $token_file）"
end

# ③ 疎通と認証（副作用なし）
echo; echo "③ サーバーへの疎通と認証"
set -l health (curl -s -m 15 $KIOKU_URL/health)
if string match -q '*"ok":true*' -- $health
    _ok "サーバーに届く"
else
    _ng "サーバーに届かない（$KIOKU_URL。ネットワークや VPN につながっているか）"
    set problems (math $problems + 1)
end
if test -n "$token"
    # 空の要求を送る。トークンが正しければ 400（形式が不正）、誤りなら 401。何も保存されない
    set -l code (curl -s -o /dev/null -w '%{http_code}' -m 15 -X POST -H "Authorization: Bearer $token" $KIOKU_URL/v1/claude-code/transcripts)
    switch $code
        case 400
            _ok "トークンが通る"
            set auth_ok 1
        case 401
            _ng "トークンが違う（401）"
            set problems (math $problems + 1)
            if test $token_new = 1
                # 通らない値を残すと、次の実行がそれを使って同じ失敗をする
                command rm -f $token_file
                _info "今置いた $token_file は消した。正しい値でもう一度実行する"
            end
        case '*'
            _ng "認証の確認で想定外の応答（$code）"
            set problems (math $problems + 1)
    end
end

# ④ Claude Code の MCP 登録（kioku_search などを使えるようにする）
echo; echo "④ Claude Code の MCP 登録"
if not command -q claude
    _info "claude コマンドが無いので、登録は飛ばす（Claude Code を入れたあとに、もう一度実行する）"
else if jq -e '.mcpServers.kioku' ~/.claude.json >/dev/null 2>&1
    _ok "kioku は登録済み"
else if test $check = 1
    _ng "kioku の MCP が未登録（setup-client.fish を --check なしで実行すると登録する）"
    set problems (math $problems + 1)
else if test $auth_ok = 0
    _ng "トークンが通っていないので登録しない（直してから、もう一度実行する）"
    set problems (math $problems + 1)
else
    # --header の値は、実行中の短い間だけ ps に見える（claude mcp add の仕様）
    if claude mcp add --scope user --transport http kioku $KIOKU_URL/mcp --header "Authorization: Bearer $token" >/dev/null 2>&1
        chmod 600 ~/.claude.json
        _ok "kioku の MCP を登録した（Claude Code を起動し直すと使える）"
    else
        _ng "claude mcp add に失敗した"
        set problems (math $problems + 1)
    end
end

# ⑤ 既存のログを送る
echo; echo "⑤ 既存のログ（~/.claude/projects と Claude.app の Cowork）"
set -l code ~/.claude/projects/*/*.jsonl
set -l cowork "$HOME/Library/Application Support/Claude/local-agent-mode-sessions"/*/*/local_*/.claude/projects/*/*.jsonl
set -l files (math (count $code) + (count $cowork))
_info "会話ログ $files 件（Claude Code "(count $code)"、Cowork "(count $cowork)"）"
if test $check = 0; and test $problems = 0
    fish $hook --backfill
else if test $check = 0
    _ng "上の問題があるので送らない。直してから、もう一度実行する"
end

# ⑥ 結果
echo; echo "⑥ 結果"
if test -f $state_dir/upload.log
    _info "送信の記録（直近）:"
    tail -3 $state_dir/upload.log | string replace -r '^' '      '
end
set -l pending 0
test -f $state_dir/pending; and set pending (wc -l < $state_dir/pending | string trim)
test "$pending" = 0; and _ok "再送待ちは無い"; or _ng "再送待ち $pending 件（次に hook が動くときに再送される）"
echo
if test $problems = 0
    echo "問題なし。Claude Code を起動し直してください（起動時の hook 設定を使うため、動いているセッションには反映されません）。"
else
    echo "問題が $problems 件あります。上の ✗ を直してから、もう一度実行してください。"
    exit 1
end
