"""応答に含める本文の秘密情報を伏せる。保管庫と索引には原文のまま残し、外に出すときだけ伏せる。

パターンは mempalace_ui（render.py）と同じ。値を伏せ、接頭辞（sk-ant- など）だけを残す。
"""
from __future__ import annotations

import re

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?P<keep>sk-ant-)[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?P<keep>sk-)[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?P<keep>gh[pousr]_)[A-Za-z0-9]{20,}"),
    re.compile(r"(?P<keep>github_pat_)[A-Za-z0-9_]{20,}"),
    re.compile(r"(?P<keep>xox[abposr]-)[A-Za-z0-9-]{10,}"),
    re.compile(r"(?P<keep>AKIA)[0-9A-Z]{16}"),
    re.compile(r"(?P<keep>Bearer\s+)[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(
        # JSON の形（"NAME": "値"）と、fish の set の形（NAME "値"、値を引用符で囲んだときだけ）も当てる。セッションの cookie（SID・COOKIE・SESSION）も秘密として扱う
        r"(?P<keep>\b[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|(?<![A-Z])SID(?![A-Z])|COOKIE|SESSION_?(?:ID|KEY)(?![A-Z]))[A-Z0-9_]*['\"]?(?:\s*[=:]\s*|\s+(?=['\"]))['\"]?)"
        r"[^\s'\"]{8,}"
    ),
    # 見出しの無い長い鍵（Azure の 84 文字の鍵など）。大文字・小文字・数字をすべて含む 32 文字以上の英数字の並び。
    # 16 進だけのハッシュ（git の SHA、sha256）は大文字を含まないので当たらない
    re.compile(r"(?P<keep>)(?<![A-Za-z0-9_\-/+=])(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{32,}(?![A-Za-z0-9_\-/+=])"),
    # 見出しつきの値（「HTTP トークン: `…`」「token: …」）。英字の見出しは大文字小文字を問わない
    re.compile(
        r"(?P<keep>(?:トークン|パスワード|シークレット|API ?キー|(?i:\b(?:token|secret|password|api[_-]?key)\b))"
        r"[^\n:：=]{0,12}?[:：=]\s*[`'\"]?)[A-Za-z0-9._~+/=-]{16,}"
    ),
)
MASK = "••••••"


def mask(text: str | None) -> str:
    if not text:
        return ""
    for pat in SECRET_PATTERNS:
        text = pat.sub(lambda m: m.group("keep") + MASK, text)
    return text
