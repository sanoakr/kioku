"""本文を安全な HTML にする。伏せ字 → エスケープ → ハイライトの順で、秘密情報の値が出力に残らないようにする。"""
from __future__ import annotations

import re

from markupsafe import Markup, escape

from ..mask import mask

MAX_HIGHLIGHT_TERMS = 8
LABELS = {
    "claude_code": "Claude Code", "claude_ai": "claude.ai", "mempalace": "mempalace", "note": "ノート",
    "user": "User", "assistant": "Assistant", "tool_call": "ツール呼び出し", "tool_result": "ツール結果", "meta": "Meta", "text": "",
    # 対象の種類（kioku.topics.KINDS）
    "project": "プロジェクト", "machine": "マシン", "software": "ソフトウェア", "service": "サービス", "product": "製品",
    "organization": "組織", "person": "人物", "event": "行事", "concept": "主題",
    # 記述の元（kioku.claims）
    "explicit": "明示", "extracted": "抽出", "imported": "取り込み",
}


def render_text(text: str | None, terms: list[str] | None = None) -> Markup:
    """本文を HTML 断片にする（改行は CSS の white-space: pre-wrap で表示する）。"""
    if not text:
        return Markup("")
    safe = str(escape(mask(text)))
    terms = sorted({t for t in (terms or []) if t}, key=len, reverse=True)[:MAX_HIGHLIGHT_TERMS]
    if terms:
        pattern = re.compile("|".join(re.escape(str(escape(t))) for t in terms), re.IGNORECASE)
        safe = pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", safe)
    return Markup(safe)


def plain(text: str | None) -> str:
    """HTML を介さない場所（JSON など）向けに、秘密情報を伏せた文字列にする。"""
    return mask(text)


def fmt_dt(value: str | None) -> str:
    if not value:
        return "—"
    return value.replace("T", " ")[:16]


# 記述の種類（kioku.claims.TYPES）。event は対象の種類（行事）と語が違うので分ける
CLAIM_LABELS = {"decision": "決定", "state": "状態", "constraint": "制約", "preference": "好み", "open": "未解決",
                "learned": "分かったこと", "event": "出来事"}


def claim_label(value: str | None) -> str:
    return CLAIM_LABELS.get(value or "", value or "—")


def label(value: str | None) -> str:
    return LABELS.get(value or "", value or "—")


def first_line(text: str, limit: int = 120) -> str:
    line = text.split("\n", 1)[0]
    return line[:limit] + ("…" if len(line) > limit else "")
