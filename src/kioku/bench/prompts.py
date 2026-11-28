"""評価の 3 つの作業のプロンプト（要約・記述の抽出・組の判定）。段階 R1・R3・R4 の生成器の叩き台を兼ねる。"""
from __future__ import annotations

import json
from typing import Any

PROMPT_VERSION = "bench-v1"

_COMMON_RULES = """規則:
- 会話に書かれていることだけを書く。推測で補わない
- 一般知識（どこでも通じる説明）や、調べ物の中身（他社製品の機能の紹介など）は書かない
- 秘密情報（トークン・パスワード・鍵）は書かない
- 日本語で書く。固有名詞・コマンド・ファイル名は原文のまま
- 出力は JSON の値 1 つだけ。前後に文やコードフェンスを付けない"""

SUMMARY_SYSTEM = f"""あなたは、オーナー（ユーザー）と AI エージェントの会話ログから、後で読み返すための要約を作る。

出力の形:
{{"title": "会話の題（40 字以内）",
  "one_line": "何の会話で、どうなったかを 1 文で（80 字以内）",
  "done": ["やったこと（1 項目 1 文）"],
  "decisions": ["決めたこと（理由: なぜそうしたか）"],
  "learned": ["分かったこと・次に役立つ環境や道具の知識"],
  "open": ["未解決のこと・次にやること"]}}

{_COMMON_RULES}
- 項目が無ければ空の配列。各配列は多くても 8 項目
- 会話の途中で取り消した・やり直したことは、最後の状態を書く"""

REDUCE_SYSTEM = f"""次は、1 つの長い会話を前から順に分割して要約したものの列である。これを 1 つの要約にまとめる。

- 重複はまとめる
- 後の部分で解決した・取り消した・変えたことは、最後の状態にする（解決した未解決は open から外す）
- 出力の形は分割の要約と同じ:
{{"title": "...", "one_line": "...", "done": [], "decisions": [], "learned": [], "open": []}}

{_COMMON_RULES}
- 各配列は多くても 8 項目"""

CLAIMS_SYSTEM = f"""あなたは、オーナー（ユーザー）と AI エージェントの会話ログから、後で参照する価値のある記述（claim）を取り出す。

記述は 1 件 1 文の自然文。それだけ読んで意味が通るように主語を補う（「これ」「それ」「この設定」を使わない）。
type は次のどれか:
- decision: 決めたこと（理由があれば文に含める）
- state: オーナーの環境・設定・構成・状態の事実
- constraint: 守るべき制約・禁止事項
- preference: オーナーの好み・方針
- open: 未解決のこと・次にやること
- learned: 分かったこと（オーナーの環境や道具について、次に役立つもの）
- event: 起きた出来事（障害・移行・リリースなど）

出力の形:
{{"claims": [{{"type": "decision", "text": "記述", "topics": ["固有名詞 1〜3 個"], "quote": "根拠の発話から一字一句そのまま写した部分（60 字以内）"}}]}}

対象と除外:
- 取り出すのは、オーナーの環境・プロジェクト・決定・好み・制約に関するものだけ
- 一般知識、調べ物の中身、作業の途中経過（試して捨てたコマンド、一時的なブランチ名など）、第三者の個人情報は出さない
- quote は会話の文をそのまま写す（言い換えない、要約しない）。写せない記述は出さない
- 多くても 15 件。無ければ {{"claims": []}}

{_COMMON_RULES}"""

PAIR_SYSTEM = f"""2 つの記述（古い方と新しい方。それぞれ発言の日付つき）の関係を判定する。

relation は次のどれか:
- duplicate: 同じ内容（言い換え）
- update: 新しい方が古い方を置き換える（状態・決定・方針が変わり、古い方はもう正しくない）
- resolve: 古い方の未解決のことが、新しい方で片付いた
- conflict: 食い違うが、どちらが正しいか決められない
- unrelated: 両立する、または関係が無い

出力の形:
{{"relation": "update", "confidence": 0.0〜1.0 の数, "reason": "判定の理由（1 文）"}}

{_COMMON_RULES}"""

# v2: v1 で全モデルが「update」に偏った誤り（同じ日の食い違い・出来事の積み重ね・別の項目）を規則で明示し、型も渡す
PAIR_SYSTEM_V2 = f"""2 つの記述（古い方と新しい方。それぞれ発言の日付と型つき）の関係を判定する。

relation は次のどれか:
- duplicate: 同じ内容（言い換え、詳しさが違うだけ）
- update: 同じ対象の同じ項目について、新しい方が古い方を置き換える（古い方はもう正しくない）
- resolve: 古い方の未解決のこと（open）が、新しい方で片付いた
- conflict: 同じ対象の同じ項目について食い違うが、どちらが正しいか決められない
- unrelated: 両立する、または関係が無い

判定の規則（順に当てはめる）:
1. 主語が同じでも、項目（何についての記述か）が違えば unrelated。例: 「アプリの言語は Go」と「アプリの置き場所はサーバー S」
2. event（出来事）は積み重なるもので、互いを置き換えない。別の出来事なら unrelated
3. 1 つの対象が複数の値を同時に持てる項目（使う道具、所属、置き場所の一覧など）は、新しい値が加わっただけなら unrelated
4. 内容が同じで、新しい方が詳しいだけなら duplicate
5. 日付が同じで食い違うときは、どちらが後か分からないので conflict（update にしない）
6. update は、日付が新しく、同じ項目の値が変わったと言える場合だけ。迷ったら update にしない

出力の形:
{{"relation": "unrelated", "confidence": 0.0〜1.0 の数, "reason": "判定の理由（1 文）"}}

{_COMMON_RULES}"""

RELATIONS = ("duplicate", "update", "resolve", "conflict", "unrelated")
SUMMARY_KEYS = ("title", "one_line", "done", "decisions", "learned", "open")


def summary_user(chunk: str, part: int, parts: int, title: str | None) -> str:
    head = f"会話の題: {title or '（無題）'}\n"
    if parts > 1:
        head += f"これは長い会話の第 {part}/{parts} 部分。この部分の要約を作る。\n"
    return head + "\n会話ログ（[番号 話し手] 本文）:\n" + chunk


def reduce_user(partials: list[dict[str, Any]], title: str | None) -> str:
    return f"会話の題: {title or '（無題）'}\n\n分割の要約（前から順）:\n" + json.dumps(partials, ensure_ascii=False, indent=1)


def claims_user(chunk: str, part: int, parts: int, title: str | None) -> str:
    head = f"会話の題: {title or '（無題）'}\n"
    if parts > 1:
        head += f"これは長い会話の第 {part}/{parts} 部分。\n"
    return head + "\n会話ログ（[番号 話し手] 本文）:\n" + chunk


def pair_user(pair: dict[str, Any]) -> str:
    older, newer = pair["older"], pair["newer"]
    return (f"古い方（{older['date']}）: {older['text']}\n"
            f"新しい方（{newer['date']}）: {newer['text']}")


def pair_user_v2(pair: dict[str, Any]) -> str:
    older, newer = pair["older"], pair["newer"]
    return (f"古い方（{older['date']}、{older.get('type', '?')}）: {older['text']}\n"
            f"新しい方（{newer['date']}、{newer.get('type', '?')}）: {newer['text']}")


# 組の判定のプロンプトの版（名前 → (system, user を作る関数)）
PAIR_PROMPTS = {"v1": (PAIR_SYSTEM, pair_user), "v2": (PAIR_SYSTEM_V2, pair_user_v2)}


def valid_summary(value: Any) -> bool:
    return isinstance(value, dict) and all(k in value for k in SUMMARY_KEYS)


def valid_claims(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("claims"), list) and all(
        isinstance(c, dict) and c.get("text") and c.get("type") for c in value["claims"])


def valid_pair(value: Any) -> bool:
    return isinstance(value, dict) and value.get("relation") in RELATIONS
