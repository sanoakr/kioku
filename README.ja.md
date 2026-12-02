# kioku

[English](README.md)

kioku は AI エージェント（Claude Code、claude.ai、ローカル LLM など）のための長期記憶です。1 台の macOS で動き、どのエージェントからも MCP で読めます。
会話は原文のまま追記専用の保管庫に残します。検索の索引や要約、対象、記述はすべて保管庫から作るので、消しても作り直せます。
日本語を前提にしていて、「認証」のような 2 文字の語も語彙検索と意味検索の両方で引けます。
作者（大学教員）1 人の利用を想定して作っていて、日ごとのまとめなど一部のプロンプトはその前提で書いています。

## 考え方

| 方針 | やり方 |
|---|---|
| 原文を失わない | 元データ（jsonl やエクスポート）を内容のハッシュで保管庫に追記する。元のファイルが消えても残る |
| 正本と派生を分ける | 正本は保管庫だけ（会話の原文、ノート、mempalace からの移行で残した KG の追記ログ）。索引・要約・記述などは派生で、`kioku rebuild` で作り直せる |
| LLM の出力を正本に書かない | 要約・記述・置き換えの判定は、バージョンつきのキャッシュ（`derived/*.jsonl`）に置き、表はそこから作る。モデルやプロンプトを替えたら作り直す |
| 出典をたどれる | 記述は根拠の発話の引用を持ち、引用が原文に無い記述は捨てる |
| 時間を扱える | 新しい記述が古い記述を置き換える。古い方は消さずに履歴として残す |
| 日本語で引ける | SQLite FTS5 を 2 文字単位で引く語彙検索と、Ollama の埋め込み（`qwen3-embedding:4b`）と sqlite-vec の意味検索を合わせる |
| 取り込みの経路を 1 つにする | どこから届いたデータも同じ取り込みの処理を通り、同じメタデータが付く |

詳しい設計と理由は [docs/design.md](docs/design.md) にあります。

## 全体の流れ

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/architecture.ja-dark.svg">
  <img src="docs/img/architecture.ja.svg" alt="取り込み元から保管庫、索引、出力までのデータの流れ">
</picture>
</p>

届いたデータはまず保管庫に入ります。取り込みの処理が保管庫の受け取りの記録を読み、索引（`kioku.db`）に発話を入れます。
要約や記述のように LLM が作るものは、LLM の出力をいったん `derived/` のキャッシュに書き、表はそのキャッシュから作ります。
`kioku rebuild` は同じ処理を保管庫とキャッシュに当て直すので、LLM を呼ばずに索引を作り直せます（埋め込みは `kioku embed` で作り直します）。

## データの構造

### 置き場所

データは `~/.kioku`（`KIOKU_HOME` で変えられます）に置きます。

| 場所 | 種類 | 中身 |
|---|---|---|
| `archive/blobs/` | 正本 | 元データ。内容の sha256 を名前にした gzip。消さない |
| `archive/sources.jsonl` | 正本 | 受け取りの記録。どの元データをいつ受け取ったか。追記だけ |
| `archive/kg-events.jsonl` | 正本 | 移行の記録：mempalace から移した知識グラフ（KG）。2026-11-28 から読むだけ（下を参照） |
| `archive/purges.jsonl` ほか | 正本 | 取り除きの記録、claude.ai の取り込みの記録、MCP の使われ方 |
| `derived/digest-steps.jsonl` | 派生（キャッシュ） | Claude が作った会話ごとの要約と記述 |
| `derived/topic-steps.jsonl` | 派生（キャッシュ） | ローカルの LLM が要約に付けた対象と、名前をまとめた判定 |
| `derived/link-steps.jsonl` | 派生（キャッシュ） | 記述の組の判定（重複・更新・解決・食い違い・無関係） |
| `derived/episode-steps.jsonl` | 派生（キャッシュ） | ローカルの LLM による要約（切り替え用に残している） |
| `kioku.db` | 派生 | 索引。下の表 |

キャッシュの各行はモデルとプロンプトのバージョンと入力のハッシュを鍵に持ちます。同じ入力なら LLM を呼び直さず、バージョンを上げると作り直します。

### 索引の表

```mermaid
erDiagram
    session ||--o{ turn : "発話"
    session ||--o{ chunk : "意味検索の窓"
    session ||--o| episode : "要約"
    session ||--o| note : "ノートなら"
    episode }o--o{ topic : "episode_topic"
    session ||--o{ claim : "記述"
    claim }o--o{ topic : "claim_topic"
    claim ||--o{ claim_link : "古い方"
    claim ||--o{ claim_link : "新しい方"
    turn ||--o{ claim : "引用の出どころ"
    entity ||--o{ fact : "主語・目的語"

    session {
        text id PK
        text source
        text project
        text started_at
    }
    turn {
        int id PK
        text session_id FK
        int seq
        text role
        text text
    }
    episode {
        text session_id PK
        text generator
        text title
        text one_line
        text sections
    }
    topic {
        int id PK
        text name
        text kind
    }
    claim {
        int id PK
        text key
        text type
        text text
        text quote
        text origin
        text observed_at
        text valid_to
        text flags
    }
    claim_link {
        text older
        text newer
        text relation
        real confidence
    }
    fact {
        text subject
        text predicate
        text object
        text valid_from
        text valid_to
    }
```

| 表 | 中身 |
|---|---|
| `session`、`turn` | 会話と、その発話。発話は `turn_fts`（FTS5）で語彙検索する |
| `chunk`、`chunk_vec` | 意味検索の窓（続いた発話のまとまり）と、その埋め込み |
| `note` | 決定やメモのノート。ノートも 1 件のセッションとして入る。訂正は `supersedes` を付けた新しいノートで、古いノートは一覧から隠す |
| `episode` | 会話ごとの要約。題、一行の要約、やったこと、決めたこと、分かったこと、未解決 |
| `topic`、`topic_name`、`episode_topic` | 対象（プロジェクト・道具・機材など）と、その表記の揺れ、対象と会話の対応 |
| `claim`、`claim_topic` | 記述。決定、状態、制約、好み、未解決、分かったこと、出来事の 7 種類。根拠の発話の引用と発言の時刻を持つ |
| `claim_link` | 記述の組の判定。古い記述を閉じたかどうか（`applied`）も持つ |
| `fact`、`entity` | mempalace の KG（事実と名前の別名）。`kg-events.jsonl` を再生して作る。引き継ぎ・MCP・画面・記述は読まない |

mempalace から移した KG（事実 848 件）は、移行の記録として残すだけです。KG の役は、対象（entity の代わり）、記述（事実の代わり）、置き換えと対象ごとの整理（事実を手で閉じる代わり）が受け持ちます。事実の 47% は記述に入っていて、残りの多くは細かい事実か誤った抽出でした（[docs/design.md](docs/design.md) の §5.4・§5.9）。サーバーの PC の `kioku kg` で読め、`kioku rebuild` でも作り直されます。

記述には出どころ（`origin`）があり、権限の高い順に、明示（ノート）、抽出（会話から Claude が取り出したもの）、取り込み（claude.ai のメモリなど）です。

## 処理の内容

### 取り込み

Claude Code の SessionEnd と PreCompact の hook が、会話の jsonl を原文のままサーバーに送ります。サーバーが止まっていれば hook は手元に残して次に再送し、
送り損ねは、各マシンで 15 分ごとに動く回収のジョブ（`org.kioku.upload-catchup`）が回収します。このジョブは、Claude デスクトップアプリの Cowork（ローカルのエージェントモード）の会話ログも送ります。終了時の hook が無いためです。Cowork の会話は Claude Code のセッションとして、プロジェクト `claude-app/cowork` に入ります。
Claude アプリ（ブラウザ・デスクトップ・スマホ）のチャットは Anthropic 側にだけあるので、入れ方は 2 つです。エクスポートの zip を渡す（下の「claude.ai のエクスポートの取り込み」）か、チャットの終わりにエージェントが `kioku_note` で要点を書く（プロジェクト指示に書いておく）。

取り込みは冪等です。同じ元データを何度流しても結果は変わりません（発話ごとの重複キーと、ファイルごとの `(size, mtime, sha256)`）。

### 検索

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/search.ja-dark.svg">
  <img src="docs/img/search.ja.svg" alt="語彙検索と意味検索の結果を合わせて、セッション単位で返す">
</picture>
</p>

検索はセッション単位で結果を返し、当たった発話の抜粋に、要約と対象を添えます。応答では秘密らしい値を伏せます（保管庫には原文のまま残ります）。

### 要約・対象・記述・置き換え

毎日 3:00 のジョブ（`scripts/episodes.fish`）が、次の段を順に実行します（図は最初の 4 段です）。どの段も、キャッシュにある分は LLM を呼びません。

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/pipeline.ja-dark.svg">
  <img src="docs/img/pipeline.ja.svg" alt="毎日 3:00 に動く 4 段の処理と、各段の出力先">
</picture>
</p>

1. `kioku digest` は、静かになった会話（最後の発話から 2 時間）を 1 件ずつ丸ごと Claude Sonnet 5.5 に読ませ、要約と記述の候補を 1 回で受け取ります。送る本文は秘密らしい値を伏せたものです。mempalace から移した会話（mempalace-batch の日誌を除く）は、`kioku digest --mempalace` で毎晩少しずつ要約し、2026-11-28 に終えました（いまは夜の処理に入っていません）。そのうちエージェントが書いた日誌は別の生成器で読み、記述の権限は最低（取り込み）にします。
2. `kioku topics` は、要約から対象を取り出し、同じ対象の別の書き方をまとめます（ローカルの LLM、Ollama の `qwen3.8:27b`）。
3. `kioku claims` は、記述の表を作ります。引用が原文の発話に無い記述と、オーナーが受け入れていない決定は捨てます。ノートも明示の記述として入れます（mempalace の KG の事実は入れません）。
4. `kioku links` は、記述どうしの関係を判定し、置き換えられた古い記述を閉じます（次の節）。
5. `kioku review` は、対象ごとに、生きている記述と直近の会話を Claude Opus 5.5 に読ませ、もう現在のことではない記述（あとで片付いた未解決、値が変わったもの、前提が無くなったもの）を閉じ、出典つきの短いまとめを作ります。閉じるには、あとの時刻の根拠が要ります。出来事とオーナーが確かめた記述は閉じず、根拠よりあとにオーナーが確かめた記述も閉じません。そのあと、キャッシュの判定を当て直します（`kioku links --apply`）。

このあとに、`kioku daily` が直近 3 日分の日ごとのまとめを作ります。材料は、その日の要約と、まだ閉じていない決定と未解決です。中身は、やったこと（テーマごとに 1 行）、オーナーの返事待ち（最大 5 件）、確認したい決定（最大 3 件。食い違いの可能性があるものを優先）です。どの項目も `claim_key` で元の記述を指します。入力が変わった日だけ作り直します。`~/.kioku/daily-exclude`（1 行 1 つの `fnmatch` のパターン）に project が合う会話は、件数だけ数えて中身は送りません。UI のセッションの一覧でも、既定では隠します。ほかのサービスは `GET /v1/daily` で読みます。

毎日の Claude の呼び出しは Claude Code のサブスクリプションのトークン（`claude setup-token`）で `claude -p` を通します。トークンは `~/.config/kioku/claude-token` に置きます。同じフォルダに `claude-token-<名前>` を置くと予備になり、上限（5 時間・週・使用量のクレジット）か認証で止まったとき、名前の順に次のトークンでやり直します。全件の作り直しは LiteLLM などのゲートウェイ経由の Messages API で行います（`--backend gateway`。ゲートウェイの URL は `KIOKU_LLM_GATEWAY_URL` に書きます）。

### 置き換え

新しい記述が古い記述を置き換えるときは、古い方を消さずに閉じます（`valid_to` に新しい方の発言の時刻を入れます）。

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/supersede.ja-dark.svg">
  <img src="docs/img/supersede.ja.svg" alt="新しい記述が古い記述を置き換えるかを判定し、結果で扱いを分ける">
</picture>
</p>

人の見直しは挟みません。確信の足りない判定は閉じずに残し、読むときに注記として出します。対象の全体を見ないと決められないものは、`kioku review` が閉じます（片付いた・置き換わった・前提が無くなった。どれも根拠つき）。対象のページは記述を「現在の状態」と、折りたたんだ「履歴（置き換えられた記述）」に分けて表示します。
判定役のサブエージェントに 227 組を確かめさせた評価では、Opus 5.5 が閉じた判定の 96% が正しく、ローカルの LLM は 38% でした（[docs/design.md](docs/design.md) の §5.6）。対象ごとの整理は、同じ種類の確認で、閉じた判定の 96.9% が正しく、まとめの誤りは 3.3% でした（§5.9）。

### 定期ジョブ

`scripts/install.fish` が launchd に登録します。

| ジョブ | 間隔 | 内容 |
|---|---|---|
| `server` | 常駐 | 会話ログを受け取る HTTP の API、MCP、Web UI（127.0.0.1:8830） |
| `embed` | 30 分ごと | 新しい発話の埋め込み |
| `sync-sources` | 15 分ごと | 別のマシンにある取り込み元の同期（mempalace からの移行用。`--with-sync` を付けたときだけ登録する）。作者は 2026-11-28 に外した |
| `episodes` | 毎日 3:00 | 要約・対象・記述・置き換え（上の 4 段）、古くなった記述を閉じる対象ごとの整理、日ごとのまとめ |
| `backup` | 毎日 5:00 | 保管庫のバックアップとログの整理 |

## 使い方

### MCP

サーバーは `/mcp`（Streamable HTTP、ステートレス、Bearer トークン）で MCP のツールを出します。

| ツール | 内容 |
|---|---|
| `kioku_search` | 語彙検索と意味検索を合わせた検索。`project`、`source`、`since`、`until` で絞る |
| `kioku_get_session` | セッションの発話を順に読む。`from_seq` と `next_seq` で続きを読み、`roles` で話し手を絞る |
| `kioku_topic` | 対象（プロジェクト・機材・ツールなど）のいま。生きている制約・決定・状態・未解決、直近の会話、一緒に出る対象。30 日より古く直近 3 会話にも無い記述は、`include_old` を付けない限り数だけ |
| `kioku_note` | 決定やメモのノートを追記する。訂正は `supersedes` を付ける |
| `kioku_recent_notes` | 最近のノートを読む |
| `kioku_status` | 件数、プロジェクト別の件数、最新の時刻、マシン別の最終受信 |

リモートから書けるのは、ノートの追記だけです。既存のノートを書き換える手段はなく、訂正は新しいノートで書きます。KG のツール（`kioku_kg_query`・`kioku_kg_add`）は 2026-11-28 に外しました。

### 引き継ぎ

Claude Code の `SessionStart` の hook がセッションの始めに `GET /v1/context?cwd=…` を呼び、そのプロジェクトの引き継ぎを文脈に入れます。
中身は直近の会話の要約の決めたことと未解決、決定のノート、プロジェクトの対象の生きている記述（制約を先に）、直近のセッションで、1,500 字までです（[docs/design.md](docs/design.md) の §8.1）。

### Web UI

サーバーは `/ui` でブラウザ用の画面を出します。ホーム（最近の会話の要約と未解決）、セッション、検索、対象（記述がどう変わったかを、有効だった期間の横棒で並べた時系列と、まわりの対象の関係図つき）、全体（全体の関係図と、プロジェクトと機材の状態）、ノート、カレンダー、claude.ai のエクスポートのアップロード、定期ジョブの状態があります。
入れるのは、許可した Tailscale のユーザー（`~/.kioku/ui-users`）か、トークンでログインした人だけです（[docs/design.md](docs/design.md) の §6.7）。
`~/.kioku/portal-links` に 1 行 1 件で `名前 URL 説明` を書くと、`/` は同じホストのほかの UI（hibi など）へのリンクを並べたページになります。

## デモデータで試す

**公開デモ（読むだけ）:** <https://sanoakr.github.io/kioku/> — 下の架空のデータから作った、同じ画面です。検索・絞り込み・書き込みは動きません。使うには `kioku demo` を自分で動かします。

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-overview-dark.png">
  <img src="docs/img/demo-overview-light.png" alt="全体の画面：プロジェクトと機材の状態と、対象の関係図" width="720">
</picture>
</p>
<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-topic-dark.png">
  <img src="docs/img/demo-topic-light.png" alt="対象のページ：会話の時系列と現在の状態" width="720">
</picture>
</p>


`kioku demo` は、架空のデータを新しいディレクトリに作ります。自分の会話が無くても、全部の画面を見られます。LLM も Ollama も使いません。`~/.kioku` や、既にある索引には書きません。

```fish
uv sync
uv run kioku demo --home ./kioku-demo
KIOKU_HOME=./kioku-demo KIOKU_PORT=8831 uv run kioku serve      # http://127.0.0.1:8831/ui を開く
cat ./kioku-demo/token                                          # このトークンでログインする
```

筋書きは、3 つのプロジェクトと 2 台の機材を持つ趣味の開発者です（名前はすべて架空）。画像の上限が 5MB から 10MB に変わる `kotatsu`（レシピ共有の Web アプリ。置き換えられた記述）、何週間も止まって未解決が残る `starlog`（観測記録の CLI。「止まっている」と出る）、ディスクを交換したあとで、故障の未解決が対象ごとの整理で閉じられる `nas-mini`（自宅のサーバー）です。15 件の会話、ノート、対象と関係図、閉じた記述と生きている記述、日ごとのまとめが見られます。意味検索は Ollama の埋め込みが要るので、デモで動くのは語彙検索だけです。

読むだけのサイトは、同じデータから `scripts/export-demo-site.py` で作り、バージョンタグを push したときに GitHub Actions の `demo-site` が公開します（最初に一度、Settings → Pages → Source を GitHub Actions にします）。

## セットアップ

必要なものは Python 3.12 以上、[uv](https://docs.astral.sh/uv/)、Ollama（埋め込みとローカルの LLM）です。サーバーのジョブは launchd に登録するので、サーバーは macOS を前提にしています。
要約と記述を Claude で作るには、Claude Code のサブスクリプションのトークンか、Messages API を受けるゲートウェイ（LiteLLM など）が要ります。

```fish
uv sync
uv run pytest

# 取り込み（1 回だけ実行する場合）
uv run kioku ingest claude-code        # ~/.claude/projects/*/*.jsonl
uv run kioku ingest claude-ai conversations.json --account <uuid かメールアドレス>
uv run kioku embed                     # 意味検索の索引（Ollama）。途中から再開できる

# 使う
uv run kioku search 認証 --limit 5     # 埋め込みがあれば語彙と意味の両方で引く
uv run kioku stats
uv run kioku serve                     # HTTP の受け口と MCP（127.0.0.1:8830）
```

サーバーを動かす macOS では、`fish scripts/install.fish` が依存、Ollama、埋め込みのモデルを入れ、launchd にジョブを登録します。`--render DIR` は plist を書き出すだけです。
サーバーは 127.0.0.1 で待ち受けるので、tailnet には `tailscale serve` で出します。

先に環境変数 `KIOKU_URL`（サーバーの URL）と `KIOKU_TOKEN_HOST`（トークンを持つマシンの SSH 先）を設定します。各クライアントでは `fish scripts/setup-client.fish` を実行します（`--check` は確かめるだけ）。hook（`client/hooks/`）を `~/.claude/hooks/` に置いて Claude Code の `settings.json` に足し、取りこぼしの回収のジョブ（macOS の launchd）を登録し、トークンを受け取り、サーバーにつながるかを確かめ、Claude Code に MCP を登録し（まだ無いとき）、手元にある会話ログを送ります。

ほかの設定は環境変数で変えます（`KIOKU_BIND`、`KIOKU_PORT`、`KIOKU_OLLAMA_URL`、`KIOKU_EMBED_MODEL`、`KIOKU_CLAUDE_ACCOUNT` など。一覧は `src/kioku/config.py`）。

### claude.ai のエクスポートの取り込み

組織（Team）のエクスポートにはほかのメンバーの会話も入っています。そのため `kioku ingest claude-ai` には
`--account <uuid かメールアドレス>`（または `KIOKU_CLAUDE_ACCOUNT`）が要ります。メールアドレスはエクスポートの `users.json` から uuid に引きます。
別のアカウントや持ち主の分からない会話は、保管庫に入れずに読み飛ばします。生のエクスポートは同期ジョブに渡さないでください（同期ジョブは claude.ai のエクスポートを取り込みません）。

いちばん簡単なのは、エクスポートの zip をそのまま渡す方法です。`/ui/import` にドラッグするか、`scripts/send-claude-export.fish export.zip [--delete]` を実行するか、
`kioku ingest claude-ai-zip export.zip` を実行します。サーバーは zip をメモリ上で読み、`~/.kioku/account` のアカウントの分だけを残して、ほかは捨てます。
zip は保存しません。`--delete` を付けると、取り込みに成功したあと手元の zip を削除します。

新しい形式のエクスポートは複数の zip に分かれて届きます。次の zip を 1 つずつ受け付けます。

| zip | 取り込むもの | 持ち主の確かめ方 |
|---|---|---|
| `conversations-*.zip` | 会話 | 会話ごとの `account.uuid` |
| `projects-*.zip` | プロジェクト（説明・指示・知識ドキュメント） | プロジェクトごとの `creator.uuid` |
| `memories-*.zip` | メモリ（要約・プロジェクトごとのメモリ・メモリファイル） | ファイル名と `account_uuid` の両方が一致すること |

`users.json` は別の zip（`light_metadata-*.zip`）に入るので、`~/.kioku/account` にはメールアドレスではなく uuid を書きます。
`design_chats`、`artifact_data`、`frames` は取り込みません（持ち主の項目が無いか、記憶ではないため）。

### 管理の操作（サーバーの PC だけ）

```fish
uv run kioku rebuild                   # 保管庫とキャッシュから索引を kioku.db.rebuilt に作り直す（LLM は呼ばない）
uv run kioku reindex                   # 語彙索引をその場で作り直す
uv run kioku digest --backend gateway --workers 4   # 要約と記述を API で作る（全件の作り直し）
uv run kioku topics --status           # 対象の件数（--build は LLM を呼ばずにキャッシュから表を作る）
uv run kioku claims                    # 記述の表を作り直し、置き換えの判定を当て直す
uv run kioku links --status            # 置き換えの件数（--apply はキャッシュの判定を当て直すだけ）
uv run kioku review --backend cli      # 対象ごとの整理（--topic・--limit・--max-minutes で絞る。--show は検査を通った閉じの案を、LLM を呼ばずに出す）
uv run kioku kg coverage --list        # KG の事実のうち、記述に出てこないものの一覧（KG を外したときの 1 回きりの照合）
uv run kioku daily --show 2026-11-25   # 1 日分のまとめを出す（--date・--days で作る、--restore でキャッシュから戻す）
uv run kioku token create hibi --scope read,correct --out ~/.hibi/secrets/kioku-token   # ほかのサービス用の、用途を絞ったトークン
uv run kioku token list|revoke <名前>
uv run kioku kg query|pending|events   # mempalace の KG（移行の記録）を読む。書き込みの操作は無い
uv run kioku purge                     # 既定は件数だけ。--apply で実行（サーバーを止めておく）
uv run kioku eval cases.jsonl --modes lex,sem,hybrid -v   # 検索の方式ごとの recall@k と MRR
uv run kioku usage --days 7            # MCP の使われ方（回数、応答時間、0 件の問い、結果を開いた割合）
```

用途を絞ったトークン（`kioku token`）は、発行したときの権限だけを持ちます。`read` は `GET /v1/daily` と `GET /v1/search`、`correct` は `POST /v1/corrections` です。MCP と受け口には使えません。`GET /v1/search?q=...&limit=N` は、語彙検索だけで関連する会話（題・1 行の要約・抜粋）を返し、`~/.kioku/daily-exclude` の project と、ツールの入出力だけに当たった会話は除きます。hibi がタスクに関連する会話を添えるのに使います。使われ方の記録には問いを残さず、件数と時間だけを残します。`~/.kioku/tokens/` にはトークンの SHA-256 だけを置き、トークンそのものは `--out` のファイルに書くだけで、画面には出しません。

`POST /v1/corrections` は、記述へのオーナーの訂正を受け付けます。操作は `resolved`（未解決が片付いた）、`wrong`（違う）、`proposal`（オーナーの決定ではなく提案だった）、`changed`（正しい文つきで、もう変わった）、`confirmed`（合っている。閉じずに確認済みの印を付ける）、`done`（正しい決定で、もう実行し終えた。確認済みの印を付けて閉じる）です。訂正は `correction` の種類のノートとして保管庫に追記され、すぐに当たります。記述は閉じ（`confirmed` だけは閉じない）、確認済みの記述は日ごとのまとめに出なくなります。`changed` なら正しい文が明示の記述になります。置き換えを当て直すたびに当て直すので、作り直しても消えません。hibi の今日の画面から送ります。

### バックアップと復元

`scripts/backup.fish`（launchd で毎日）が `~/kioku-backups/` に世代を作ります。中身は `archive/` とトークンです。
変わっていない blob はハードリンクで共有し、受け取りの記録と blob が合っているかを確かめ、既定で 14 世代を残します。
保管庫の外にある作り直せない記録（`eval/`、`batch/review.jsonl`）と小さな設定ファイル（`account`、`ui-users`、`backup-mirror`）も、同じ相対パスで取ります。
索引と `derived/` のキャッシュは取りません。
`KIOKU_BACKUP_MIRROR=user@host:/path`（または `~/.kioku/backup-mirror` の 1 行目。launchd のジョブはこちらを読みます）を設定すると、最新の世代を別のマシンにも rsync します。
バックアップのあと、`scripts/rotate-logs.fish` が `~/Library/Logs/kioku/` の 1 MiB を超えたログを gzip にして移し、3 世代残します。

復元の手順です。

```fish
cp -R ~/kioku-backups/<世代>/archive ~/.kioku/archive
install -m 600 ~/kioku-backups/<世代>/token ~/.kioku/token
# あれば eval/、batch/review.jsonl、設定ファイルも ~/.kioku/ の同じ場所に戻す
uv run kioku rebuild --into ~/.kioku/kioku.db
uv run kioku embed
```

`derived/` のキャッシュが無いと、要約・記述・置き換えは LLM で作り直すことになります（`kioku digest`、`kioku topics`、`kioku links`）。

## 安全のための決まり

- 保管庫は追記だけです。例外は `kioku purge` だけで、取り込むべきでなかったデータ（ほかの人の会話）に限ります。取り除いた件数を `archive/purges.jsonl` に記録します
- リモートの MCP で書けるのは、ノートの追記だけです
- サーバーは 127.0.0.1 で待ち受け、`/mcp` と会話ログを受け取る API には Bearer トークンが要ります（`/health` だけは要りません）
- claude.ai のエクスポートは、保管庫に入れる前に自分のアカウントの分だけに絞ります
- 応答と、Claude に送る本文では、秘密らしい値を伏せます

## 状況

作者が長期記憶の主として使っています。
設計では正本を保管庫だけにして、要約・記述・対象・置き換えを作り直せる派生の層にしていて、要約と記述は Claude Sonnet 5.5（`kioku digest`）、置き換えの判定は Claude Opus 5.5（`kioku links`）で作ります。
まだ作っていないもの、経緯、評価の結果は [docs/design.md](docs/design.md) の §9 と §12 にあります。

## ライセンス

[MIT](LICENSE)
