"""日本語を含む本文を FTS5（unicode61）で引けるようにする変換（docs/design.md §7.1）。

漢字・かな・カナの連続は重なりのある 2 文字の列に、英数字はそのままにする。
問い合わせにも同じ変換をかけ、日本語の部分はフレーズ検索にする。
変換規則を変えたら TOKENIZER_VERSION を上げ、索引を作り直す。
"""
from __future__ import annotations

import re
import unicodedata

TOKENIZER_VERSION = "cjk-bigram-1"
# この長さ以上の日本語の連続は、キーワードではなく文とみなす（2 文字単位の OR で探す）
SENTENCE_RUN = 5

# 漢字（拡張 A を含む）・ひらがな・カタカナ・半角カナ・々〆ヶ・長音
CJK_RUN_RE = re.compile(r"[ぁ-ゟ゠-ヿ㐀-䶿一-鿿豈-﫿ｦ-ﾟ々〆ヵヶ]+")
# unicode61 が単語とみなす文字の並び（英数字など）
WORD_RE = re.compile(r"\w+")


def normalize(text: str) -> str:
    """全角英数字を半角にそろえる（NFKC）。"""
    return unicodedata.normalize("NFKC", text)


def bigrams(run: str) -> list[str]:
    if len(run) < 2:
        return [run]
    return [run[i:i + 2] for i in range(len(run) - 1)]


def index_text(text: str) -> str:
    """索引に入れる本文。日本語の連続を 2 文字単位に分けて空白で区切る。"""
    return CJK_RUN_RE.sub(lambda m: " " + " ".join(bigrams(m.group(0))) + " ", normalize(text))


def _quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def query_terms(query: str) -> list[str]:
    """問い合わせを照合の単位（日本語の連続と英数字の単語）に分ける。スニペットの位置探しにも使う。"""
    terms: list[str] = []
    for part in normalize(query).split():
        pos = 0
        for m in CJK_RUN_RE.finditer(part):
            terms.extend(WORD_RE.findall(part[pos:m.start()]))
            terms.append(m.group(0))
            pos = m.end()
        terms.extend(WORD_RE.findall(part[pos:]))
    return [t for t in terms if t]


def build_match(query: str) -> str | None:
    """FTS5 の MATCH 式を作る。空白で分けた語はすべて AND。

    日本語は 4 文字までなら全体が連続する句として探す（精度を優先）。1 文字は前方一致。
    5 文字以上は文とみなし、連続する句か、2 文字単位のどれかに当たれば候補にする。
    当たった数が多いほど bm25 が上がるので、文で問い合わせても関連する発話が上位に来る。
    """
    clauses = []
    for term in query_terms(query):
        if CJK_RUN_RE.fullmatch(term):
            grams = bigrams(term)
            if len(term) == 1:
                clauses.append(_quote(grams[0]) + "*")
            elif len(term) < SENTENCE_RUN:
                clauses.append(_quote(" ".join(grams)))
            else:
                alternatives = [_quote(" ".join(grams)), *map(_quote, dict.fromkeys(grams))]
                clauses.append("(" + " OR ".join(alternatives) + ")")
        else:
            clauses.append(_quote(term.lower()))
    return " AND ".join(clauses) if clauses else None
