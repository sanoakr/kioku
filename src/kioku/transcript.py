"""LLM に渡す会話の形（発話の行・分割）と、逐語の引用の照合。要約（§5.6）と評価（§9.5）で共有する。"""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Iterable

from .mask import mask

# LLM に渡す発話の種類（ツールの入出力・サブエージェントは渡さない）
TEXT_ROLES = ("user", "assistant", "text")
# 1 発話の上限（長いコードや貼り付けで部分を占有させない）
TURN_MAX_CHARS = 3000
# 1 回の呼び出しに渡す字数の上限（日本語でおよそ 2 万トークン。num_ctx 32768 に出力の分を残す）
CHUNK_CHARS = 24000


def clip(text: str, limit: int = TURN_MAX_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_turns(rows: Iterable[sqlite3.Row]) -> list[str]:
    """発話を `[seq role] 本文` の行にする。秘密情報は伏せ、長い発話は切る。"""
    out = []
    for r in rows:
        text = mask(r["text"] or "").strip()
        if text:
            out.append(f"[{r['seq']} {r['role']}] {clip(text)}")
    return out


def text_turns(con: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    """会話の本文の発話（ツールの入出力とサブエージェントを除く）を順に。"""
    return con.execute(
        f"SELECT id, seq, role, ts, text FROM turn WHERE session_id = ? AND role IN ({','.join('?' * len(TEXT_ROLES))})"
        " AND sidechain = 0 ORDER BY seq", (session_id, *TEXT_ROLES)).fetchall()


def session_lines(con: sqlite3.Connection, session_id: str) -> list[str]:
    return render_turns(text_turns(con, session_id))


def chunk_lines(lines: list[str], size: int = CHUNK_CHARS) -> list[str]:
    """発話の切れ目で、size 字以内の部分に分ける（1 発話は TURN_MAX_CHARS で切ってあるので必ず収まる）。"""
    chunks: list[str] = []
    buf: list[str] = []
    used = 0
    for line in lines:
        cost = len(line) + 1
        if buf and used + cost > size:
            chunks.append("\n".join(buf))
            buf, used = [], 0
        buf.append(line)
        used += cost
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def normalize(text: str) -> str:
    """引用の照合用。NFKC、空白をつぶし、大文字小文字の差は気にしない。"""
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", "", text).lower()


def quote_found(quote: str | None, source: str) -> bool:
    """引用が、渡した原文にそのまま（空白・全半角の差を除いて）あるか。"""
    q = normalize(quote or "").rstrip("…").strip("「」\"'")
    return bool(q) and q in normalize(source)
