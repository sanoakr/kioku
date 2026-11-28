#!/usr/bin/env fish
# 別のマシンにある取り込み元を kioku に取り込む（launchd から 15 分ごと）。
#   - mempalace_ui の ui.db（会話と KG。mempalace からの移行で、並行運用の間だけ）と、entity 辞書（別名）
# 取り込み元は kioku を動かすマシンには無いので、rsync で取り込み元のマシンから取ってくる。
# 環境変数: KIOKU_SOURCE_HOST（必須）、KIOKU_SOURCE_DICT_DIR（取り込み元のマシンで entity 辞書を置いたディレクトリ。無ければ辞書は取らない）、KIOKU_HOME（既定 ~/.kioku）

set -q KIOKU_SOURCE_HOST; or begin
    echo "KIOKU_SOURCE_HOST is not set (host to rsync the import sources from)" >&2
    exit 1
end
set -q KIOKU_HOME; or set -l KIOKU_HOME "$HOME/.kioku"
set -l repo (path resolve (status dirname)/..)
set -l kioku "$repo/.venv/bin/kioku"
set -l import "$KIOKU_HOME/import"
mkdir -p "$import/conversations-export"

# entity 辞書（別名）。KIOKU_SOURCE_DICT_DIR があるときだけ取る。local は無いことがあるので、1 つずつ取り、無くても続ける
set -l dict_args
if set -q KIOKU_SOURCE_DICT_DIR
    mkdir -p "$import/dicts"
    for name in entity_dict.yaml entity_dict.local.yaml
        rsync -a -e "ssh -o BatchMode=yes -o ConnectTimeout=10" \
            $KIOKU_SOURCE_HOST:$KIOKU_SOURCE_DICT_DIR/$name "$import/dicts/$name" 2>/dev/null
        test -f "$import/dicts/$name"; and set -a dict_args --entity-dict "$import/dicts/$name"
    end
end

# ui.db は mempalace_ui が一時ファイルに書いて置き換えるので、途中の状態は読まれない。
# 取り込みは会話（セッション）と KG の両方
rsync -a -e "ssh -o BatchMode=yes -o ConnectTimeout=10" \
    $KIOKU_SOURCE_HOST:.mempalace-ui/ui.db "$import/ui.db"
and $kioku ingest mempalace --ui-db "$import/ui.db" $dict_args
or echo (date '+%F %T')" mempalace の取り込みに失敗" >&2

# claude.ai のエクスポートは、今は取り込まない。
# 組織のエクスポート（conversations.json や archive/）には他のメンバーの会話が含まれる。自分の会話だけに絞る処理
# （アカウントの指定）を入れるまで、生のエクスポートを kioku に入れてはいけない（docs/design.md §6.5）。
