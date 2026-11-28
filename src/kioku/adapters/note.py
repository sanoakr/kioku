"""kioku_note で書かれたノート（日誌・決定・メモ）。1 件が 1 セッションで、保管庫には JSON を 1 つの blob として残す。"""
from __future__ import annotations

import json

from ..models import Role, Session, Source, Turn
from .common import local_ts

KINDS = ("diary", "decision", "memo", "correction")  # correction は訂正の受け口（corrections.py）だけが書く
NOTE_KIND = "note"
SESSION_PREFIX = "note-"


def canonical(note: dict) -> bytes:
    return json.dumps(note, ensure_ascii=False, sort_keys=True).encode("utf-8")


def parse(data: bytes) -> Session:
    note = json.loads(data)
    header = f"[{note['kind']}]" + (f" tags: {', '.join(note['tags'])}" if note.get("tags") else "")
    if note.get("supersedes"):
        header += f" （{note['supersedes']} の訂正）"
    turn = Turn(Role.TEXT, f"{header}\n{note['body']}", local_ts(note.get("created_at")), ref="note")
    return Session(
        id=note["id"], source=Source.NOTE, project=note.get("project"), host=note.get("host"),
        title=note["title"], turns=[turn],
    )
