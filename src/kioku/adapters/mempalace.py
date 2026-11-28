"""mempalace からの移行（docs/design.md §10）。mempalace_ui の ui.db を読み取り専用で読む。

ui.db は palace のスナップショットから作った派生 DB で、drawer の本文とセッションへの
対応付けを持つ。chunk は保存（親 drawer）ごとに連結してから発話に分ける。
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from ..models import Role, Session, Source, Turn
from .common import local_ts, project_from_encoded

HOOK_SEPARATOR = "\n---\n"
HOOK_PREFIXES = {"USER: ": Role.USER, "ASSISTANT: ": Role.ASSISTANT}
HOOK_HEADER_RE = re.compile(r"^(SessionEnd|PreCompact)\b.*\(session=")
TOOL_CALL_RE = re.compile(r"^\[[\w.:-]+\] ")
TOOL_OUTPUT_PREFIX = "→"
USER_QUOTE_PREFIX = "> "
PROJECTS_DIR_RE = re.compile(r"/(?:\.claude/projects|claude-projects)/(?P<enc>[^/]+)/")
CLAUDE_AI_PROJECT = "claude.ai"
DIARY_PROJECT_PREFIX = "diary:"
# セッション単位のメタデータを保管庫に入れるときの raw_parts のキー（drawer の親 ID とは重ならない）
SESSION_PART = "@session"
SESSION_META_KEYS = ("key", "kind", "title", "wing", "source_path", "started_at")


def parse_hook(text: str) -> list[tuple[Role, str]]:
    """hook（SessionEnd / PreCompact）形式。'---' 区切りで USER: / ASSISTANT: が並ぶ。"""
    turns: list[tuple[Role, str]] = []
    for i, seg in enumerate(text.split(HOOK_SEPARATOR)):
        if i == 0 and HOOK_HEADER_RE.match(seg):
            turns.append((Role.META, seg.strip()))
            continue
        for prefix, role in HOOK_PREFIXES.items():
            if seg.startswith(prefix):
                turns.append((role, seg[len(prefix):]))
                break
        else:
            # 接頭辞の無い区切りは直前の発話の続き（本文中の '---'）
            if turns and turns[-1][0] in (Role.USER, Role.ASSISTANT):
                turns[-1] = (turns[-1][0], turns[-1][1] + HOOK_SEPARATOR + seg)
            elif seg.strip():
                turns.append((Role.TEXT, seg))
    return [(r, t) for r, t in turns if t.strip()]


def parse_exchange(text: str) -> list[tuple[Role, str]]:
    """mempalace の exchange 形式。'> ' がユーザー、[tool] / → がツール、残りがアシスタント。"""
    turns: list[tuple[Role, str]] = []

    def append(role: Role, line: str) -> None:
        if turns and turns[-1][0] is role:
            turns[-1] = (role, turns[-1][1] + "\n" + line)
        else:
            turns.append((role, line))

    for line in text.split("\n"):
        if line.startswith(USER_QUOTE_PREFIX):
            append(Role.USER, line[len(USER_QUOTE_PREFIX):])
        elif TOOL_CALL_RE.match(line) or line.startswith(TOOL_OUTPUT_PREFIX):
            append(Role.TOOL_CALL, line)
        elif turns:
            append(Role.ASSISTANT, line)
        elif line.strip():
            append(Role.TEXT, line)
    return [(r, t.strip("\n")) for r, t in turns if t.strip()]


def _project(kind: str, source_path: str | None, wing: str | None) -> str | None:
    if kind == "claude_ai_export":
        return CLAUDE_AI_PROJECT
    m = PROJECTS_DIR_RE.search(source_path or "")
    if m:
        return project_from_encoded(m.group("enc"))
    return wing


def _drawer_key(d: dict) -> tuple:
    return (d["filed_at"] or "", d["parent_id"] or d["id"], d["chunk_index"] or 0)


def sort_drawers(drawers: list[dict]) -> list[dict]:
    """保存の順（取り込み時刻、親、chunk の順）に並べる。"""
    return sorted(drawers, key=_drawer_key)


def read_sessions(ui_db: Path) -> Iterator[Session]:
    """セッションを返す。元データ（raw_parts）は保存（親 drawer）ごとの chunk の JSON 配列と、セッション単位のメタデータ。

    drawer は書かれたら変わらないので、hook が同じ会話を保存し直しても保管庫には差分だけが増える。
    """
    con = sqlite3.connect(f"file:{ui_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        for s in con.execute("SELECT * FROM session ORDER BY started_at"):
            meta = {k: s[k] for k in SESSION_META_KEYS if k in s.keys()}
            rows = con.execute(
                "SELECT * FROM drawer WHERE session_key = ? AND collection = 'mempalace_drawers'", (s["key"],)
            ).fetchall()
            if rows:
                yield session_from_records(meta, sort_drawers([dict(r) for r in rows]))
        # diary はセッションに属さないので、エントリ（親）ごとに 1 セッションにする
        diaries = con.execute(
            "SELECT * FROM drawer WHERE source_kind = 'diary' AND collection = 'mempalace_drawers'"
        ).fetchall()
        for pid, ds in _group(sort_drawers([dict(r) for r in diaries])):
            yield diary_session(pid, ds)
    finally:
        con.close()


def _group(drawers: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: list[tuple[str, list[dict]]] = []
    for d in drawers:
        pid = d["parent_id"] or d["id"]
        if groups and groups[-1][0] == pid:
            groups[-1][1].append(d)
        else:
            groups.append((pid, [d]))
    return groups


def session_from_records(meta: dict, drawers: list[dict]) -> Session:
    """meta（key / kind / title / wing / source_path / started_at）と、並べ済みの drawer からセッションを作る。"""
    turns: list[Turn] = []
    segments: list[int] = []
    raw_parts: dict[str, bytes] = {SESSION_PART: _json(meta)}
    for pid, ds in _group(drawers):
        raw_parts[pid] = _json(ds)
        body = "".join(d["body"] for d in ds)
        parsed = parse_hook(body) if meta["kind"] == "hook" else parse_exchange(body)
        # filed_at は取り込み時刻なので、ui.db が元ファイルから推定した開始日時を先に使う
        ts = local_ts(ds[0]["event_at"] or meta.get("started_at") or ds[0]["filed_at"])
        segments.append(len(turns))
        turns.extend(Turn(role, text, ts, pid) for role, text in parsed)
    return Session(
        id=meta["key"], source=Source.MEMPALACE, project=_project(meta["kind"], meta.get("source_path"), meta.get("wing")),
        title=meta.get("title"), turns=turns, segments=segments, raw_parts=raw_parts,
    )


def diary_session(pid: str, ds: list[dict]) -> Session:
    agent = ds[0]["agent"] or ds[0]["wing"]
    ts = local_ts(ds[0]["event_at"] or ds[0]["filed_at"])
    return Session(
        id=f"diary-{pid}", source=Source.MEMPALACE, project=f"{DIARY_PROJECT_PREFIX}{agent}",
        title=f"{agent} diary {(ds[0]['event_at'] or ds[0]['filed_at'] or '')[:10]}",
        turns=[Turn(Role.TEXT, "".join(d["body"] for d in ds), ts, pid)],
        segments=[0], raw_parts={pid: _json(ds)},
    )


def _json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
