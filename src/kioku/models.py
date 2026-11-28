"""アダプタが返す共通の形。アダプタは入口ごとの元データをこの形に変える。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Role(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    META = "meta"
    TEXT = "text"


class Source(StrEnum):
    """入口。数値が小さいほど優先する（同じセッションに複数の入口があるとき）。"""

    CLAUDE_CODE = "claude_code"
    CLAUDE_AI = "claude_ai"
    MEMPALACE = "mempalace"
    NOTE = "note"  # kioku_note で書かれた日誌・決定・メモ


SOURCE_PRIORITY = {Source.CLAUDE_CODE: 0, Source.CLAUDE_AI: 0, Source.MEMPALACE: 9, Source.NOTE: 0}


@dataclass
class Turn:
    role: Role
    text: str
    ts: str | None = None  # ローカル時刻 'YYYY-MM-DDTHH:MM:SS'
    ref: str | None = None  # 保管庫の blob の中の位置（jsonl の行番号、drawer ID など）
    sidechain: bool = False  # サブエージェントの発話


@dataclass
class Session:
    id: str
    source: Source
    project: str | None = None
    cwd: str | None = None
    host: str | None = None
    title: str | None = None
    turns: list[Turn] = field(default_factory=list)
    # 時刻の無い発話の重複判定に使う「保存」の区切り（mempalace の親 drawer ごとなど）
    segments: list[int] = field(default_factory=list)
    # 発話の ref → 保管庫に入れる元データ。空ならファイル全体を 1 つの blob にする（claude_code）
    raw_parts: dict[str, bytes] = field(default_factory=dict)
