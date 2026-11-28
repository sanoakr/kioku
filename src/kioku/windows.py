"""意味検索の単位（窓）を作る（docs/design.md §7.2）。

user / assistant / text の発話をつなげて約 WINDOW_CHARS 字の窓にする。ツールの入出力は索引しない
（語彙検索には入っている）。長い発話は段落や文の切れ目で分け、1 発話あたりの窓数に上限を設ける。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

EMBED_ROLES = ("user", "assistant", "text")
WINDOW_CHARS = 1000
MAX_PART_CHARS = 1200
# 1 発話から取る窓の上限。貼り付けられた長大な文書で埋め込みの時間を使い切らないため
MAX_PARTS_PER_TURN = 5
ROLE_LABELS = {"user": "USER", "assistant": "ASSISTANT"}
SPLIT_RE = re.compile(r"(?<=[\n。．.!?！？])")


@dataclass(frozen=True)
class Window:
    first_turn: int
    last_turn: int
    text: str

    @property
    def text_hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def _pieces(text: str) -> list[str]:
    """MAX_PART_CHARS 以下の断片に分ける。切れ目（改行・句点）を優先し、無ければ字数で切る。"""
    out: list[str] = []
    buf = ""
    for part in SPLIT_RE.split(text):
        while len(part) > MAX_PART_CHARS:
            if buf:
                out.append(buf)
                buf = ""
            out.append(part[:MAX_PART_CHARS])
            part = part[MAX_PART_CHARS:]
        if len(buf) + len(part) > MAX_PART_CHARS:
            out.append(buf)
            buf = ""
        buf += part
    if buf.strip():
        out.append(buf)
    return [p for p in out if p.strip()]


def build_windows(title: str | None, turns: list[tuple[int, str, str]]) -> list[Window]:
    """turns は (turn.id, role, text) の列（seq 順）。"""
    header = f"[{title}]\n" if title else ""
    windows: list[Window] = []
    buf = ""
    first = last = None

    def flush() -> None:
        nonlocal buf, first, last
        if buf.strip():
            windows.append(Window(first, last, header + buf.strip()))
        buf, first, last = "", None, None

    for tid, role, text in turns:
        if role not in EMBED_ROLES or not text.strip():
            continue
        label = ROLE_LABELS.get(role)
        for i, piece in enumerate(_pieces(text)[:MAX_PARTS_PER_TURN]):
            piece = f"{label}: {piece}" if label and i == 0 else piece
            if buf and len(buf) + len(piece) > WINDOW_CHARS:
                flush()
            buf += piece.rstrip() + "\n"
            first = tid if first is None else first
            last = tid
    flush()
    return windows
