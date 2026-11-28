"""ノート（日誌・決定・メモ）の追記と読み出し（docs/design.md §5.5）。追記だけで、書き換えない。

訂正は新しいノートに supersedes=<旧ノートの id> を付けて書く。旧ノートは保管庫にも索引にも残り、一覧では隠れる。
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
from datetime import datetime

from .adapters import note as note_adapter
from .archive import Archive
from .mask import mask
from .store import ingest_session

TITLE_MAX = 200
BODY_MAX = 20000
TAGS_MAX = 20
TAG_MAX = 40
RECENT_DEFAULT = 10
RECENT_MAX = 50
RECENT_BODY_MAX = 1500
# 日誌の本文の見出し（diary_body が書く形。旧い夜間バッチと mempalace の日誌も同じ形）と、取り出したときの名前
DIARY_SECTIONS = {"やったこと": "did", "決めたこと": "decisions", "学んだこと": "learned", "未解決・次にやること": "open"}
_SECTION_RE = re.compile(r"^(\S[^:：]*)[:：]\s*$")
# 本文の「（自動要約。元の会話: <id>）」。source_session を持たない古い日誌からも元の会話をたどる
_SOURCE_RE = re.compile(r"元の会話[:：]\s*([^\s）)]+)")
SUMMARY_ITEMS = 2


def diary_body(entry: dict, session_id: str) -> str:
    """日誌の本文（見出しごとの箇条書き）。旧い夜間バッチが書いていた形。読み出し（diary_sections）と対になる。"""
    parts = [f"（自動要約。元の会話: {session_id}）"]
    for label, key in DIARY_SECTIONS.items():
        items = [str(x).strip() for x in entry.get(key) or [] if str(x).strip()]
        if items:
            parts.append(f"{label}:\n" + "\n".join(f"- {x}" for x in items))
    return "\n\n".join(parts)


def diary_sections(body: str) -> dict[str, list[str]]:
    """日誌の本文から、見出しごとの箇条書きを取り出す（did / decisions / learned / open）。"""
    out: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        m = _SECTION_RE.match(line.strip())
        if m:
            current = DIARY_SECTIONS.get(m.group(1))
            continue
        if current and line.strip().startswith("- "):
            out.setdefault(current, []).append(line.strip()[2:])
    return out


def source_session_of(note: dict) -> str | None:
    """日誌の元になった会話の id。項目に無ければ本文から読む。"""
    if note.get("source_session"):
        return note["source_session"]
    m = _SOURCE_RE.search(note.get("body") or "") if note.get("kind") == "diary" else None
    return m.group(1) if m else None


def new_id(now: datetime) -> str:
    return f"{note_adapter.SESSION_PREFIX}{now:%Y%m%d%H%M%S}-{secrets.token_hex(4)}"


def _index(con: sqlite3.Connection, note: dict, sha: str) -> None:
    session = note_adapter.parse(note_adapter.canonical(note))
    ingest_session(con, session, sha)
    con.execute(
        "INSERT OR REPLACE INTO note(id, kind, tags, supersedes, created_at, source_session) VALUES (?,?,?,?,?,?)",
        (note["id"], note["kind"], ",".join(note.get("tags") or []) or None, note.get("supersedes"), note["created_at"],
         source_session_of(note)),
    )
    if note["kind"] == "correction":
        # 訂正の中身（対象・操作・正しい文）。記述への反映は corrections.apply
        con.execute(
            "INSERT OR REPLACE INTO correction VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (note["id"], note.get("target") or "", note.get("action") or "", note.get("target_type"), note.get("target_text"),
             json.dumps(note.get("target_names") or [], ensure_ascii=False), note.get("correct_text"), note["created_at"]),
        )


def add_note(
    con: sqlite3.Connection, archive: Archive, title: str, body: str, kind: str = "memo", tags: list[str] | None = None,
    project: str | None = None, supersedes: str | None = None, actor: str | None = None, host: str | None = None,
    now: datetime | None = None, source_session: str | None = None, extra: dict | None = None,
) -> dict:
    """ノートを保管庫と索引に追記して、id を返す。入力が不正なら {"error": ...}。

    source_session は、日誌の元になった会話（夜間バッチが付ける）。会話の要約として使う。
    """
    title, body = (title or "").strip(), (body or "").strip()
    if kind not in note_adapter.KINDS:
        return {"error": f"kind は {', '.join(note_adapter.KINDS)} のどれか"}
    if kind == "correction" and not (extra or {}).get("target"):
        # 訂正のノートは、対象と操作を検査する訂正の受け口（corrections.add_correction）からだけ書く
        return {"error": "訂正は訂正の受け口（POST /v1/corrections）から書く"}
    if not title or not body:
        return {"error": "title と body は必須"}
    if len(title) > TITLE_MAX or len(body) > BODY_MAX:
        return {"error": f"title は {TITLE_MAX} 字、body は {BODY_MAX} 字まで"}
    tags = [t.strip() for t in (tags or []) if t and t.strip()]
    if len(tags) > TAGS_MAX or any(len(t) > TAG_MAX or "," in t for t in tags):
        return {"error": f"tags は {TAGS_MAX} 個まで、1 個 {TAG_MAX} 字以内でカンマを含まない"}
    if supersedes and con.execute("SELECT 1 FROM note WHERE id = ?", (supersedes,)).fetchone() is None:
        return {"error": "supersedes のノートが無い", "supersedes": supersedes}
    now = now or datetime.now().astimezone()
    note = {
        "id": new_id(now), "kind": kind, "title": title, "body": body, "tags": tags, "project": project or None,
        "supersedes": supersedes or None, "actor": actor or None, "host": host or None,
        "created_at": now.replace(tzinfo=None).isoformat(timespec="seconds"),
    }
    if source_session:
        # 無いときは項目ごと書かない（これまでのノートと同じ形のまま）
        note["source_session"] = source_session
    for k, v in (extra or {}).items():
        # 訂正の対象など、種類ごとの項目（corrections.py）。共通の項目は上書きしない
        if k not in note:
            note[k] = v
    sha = archive.put(note_adapter.canonical(note), note_adapter.NOTE_KIND, f"note:{note['id']}")
    _index(con, note, sha)
    con.commit()
    return {"id": note["id"], "kind": kind, "created_at": note["created_at"], "supersedes": note["supersedes"]}


def recent_notes(
    con: sqlite3.Connection, kind: str | None = None, project: str | None = None, since: str | None = None,
    limit: int = RECENT_DEFAULT, include_superseded: bool = False,
) -> dict:
    limit = max(1, min(limit, RECENT_MAX))
    where, params = ["1=1"], []
    if kind:
        where.append("n.kind = ?"); params.append(kind)
    if project:
        where.append("s.project = ?"); params.append(project)
    if since:
        where.append("n.created_at >= ?"); params.append(since)
    if not include_superseded:
        where.append("NOT EXISTS (SELECT 1 FROM note x WHERE x.supersedes = n.id)")
    rows = con.execute(
        "SELECT n.id, n.kind, n.tags, n.supersedes, n.created_at, s.title, s.project, s.host,"
        " (SELECT text FROM turn WHERE session_id = n.id ORDER BY seq LIMIT 1) AS text"
        f" FROM note n JOIN session s ON s.id = n.id WHERE {' AND '.join(where)}"
        " ORDER BY n.created_at DESC, n.id DESC LIMIT ?", (*params, limit)).fetchall()
    return {"count": len(rows), "notes": [
        {"id": r["id"], "kind": r["kind"], "title": mask(r["title"]), "project": r["project"], "tags": (r["tags"] or "").split(",") if r["tags"] else [],
         "created_at": r["created_at"], "supersedes": r["supersedes"], "host": r["host"],
         "body": mask((r["text"] or "").split("\n", 1)[-1][:RECENT_BODY_MAX])}
        for r in rows]}


def session_summaries(con: sqlite3.Connection, session_ids: list[str], items: int | None = SUMMARY_ITEMS) -> dict[str, dict]:
    """会話ごとの要約。検索結果やセッションの画面に添える。

    自動の要約（episode、§5.6）があればそれを、無ければその会話から作った最新の日誌（訂正済みは除く）を使う。
    返す形: {session_id: {kind, note_id, title, one_line, created_at, did, decisions, learned, open}}
    （kind は episode か diary。episode の note_id は None。各項目は先頭 items 件、None なら全部。本文は伏せ字済み）。
    """
    if not session_ids:
        return {}
    from . import episodes

    out: dict[str, dict] = {}
    for sid, e in episodes.for_sessions(con, session_ids).items():
        out[sid] = {"kind": "episode", "note_id": None, "title": e["title"], "one_line": e["one_line"], "created_at": e["created_at"],
                    "generator": e["generator"], "did": e["done"][:items], "decisions": e["decisions"][:items],
                    "learned": e["learned"][:items], "open": e["open"][:items]}
    session_ids = [s for s in session_ids if s not in out]
    if not session_ids:
        return out
    marks = ",".join("?" * len(session_ids))
    rows = con.execute(
        "SELECT n.id, n.source_session, n.created_at, s.title,"
        " (SELECT text FROM turn WHERE session_id = n.id ORDER BY seq LIMIT 1) AS text"
        f" FROM note n JOIN session s ON s.id = n.id WHERE n.kind = 'diary' AND n.source_session IN ({marks})"
        " AND NOT EXISTS (SELECT 1 FROM note x WHERE x.supersedes = n.id) ORDER BY n.created_at", session_ids).fetchall()
    for r in rows:  # 古い順に入れるので、最後に残るのが最新
        sections = diary_sections(mask(r["text"] or ""))
        title = mask(r["title"] or "")
        out[r["source_session"]] = {
            "kind": "diary", "note_id": r["id"], "title": title.split(": ", 1)[-1], "one_line": "", "created_at": r["created_at"],
            **{k: sections.get(k, [])[:items] for k in ("did", "decisions", "learned", "open")},
        }
    return out


NOTES_PAGE_SIZE = 30


def list_notes(con: sqlite3.Connection, kind: str | None = None, project: str | None = None, page: int = 1,
               include_superseded: bool = False) -> tuple[list[dict], int]:
    """ノートを新しい順に、ページ単位で返す（UI のノート画面）。日誌は見出しごとの箇条書きも付ける。"""
    where, params = ["1=1"], []
    if kind:
        where.append("n.kind = ?"); params.append(kind)
    if project:
        where.append("s.project = ?"); params.append(project)
    if not include_superseded:
        where.append("NOT EXISTS (SELECT 1 FROM note x WHERE x.supersedes = n.id)")
    cond = " AND ".join(where)
    total = con.execute(f"SELECT count(*) FROM note n JOIN session s ON s.id = n.id WHERE {cond}", params).fetchone()[0]
    rows = con.execute(
        "SELECT n.id, n.kind, n.tags, n.supersedes, n.created_at, n.source_session, s.title, s.project,"
        " (SELECT text FROM turn WHERE session_id = n.id ORDER BY seq LIMIT 1) AS text"
        f" FROM note n JOIN session s ON s.id = n.id WHERE {cond} ORDER BY n.created_at DESC, n.id DESC LIMIT ? OFFSET ?",
        (*params, NOTES_PAGE_SIZE, (max(page, 1) - 1) * NOTES_PAGE_SIZE)).fetchall()
    out = []
    for r in rows:
        body = mask((r["text"] or "").split("\n", 1)[-1])
        out.append({"id": r["id"], "kind": r["kind"], "title": mask(r["title"] or ""), "project": r["project"],
                    "tags": (r["tags"] or "").split(",") if r["tags"] else [], "created_at": r["created_at"],
                    "supersedes": r["supersedes"], "source_session": r["source_session"], "body": body,
                    "sections": diary_sections(body) if r["kind"] == "diary" else {}})
    return out, total
