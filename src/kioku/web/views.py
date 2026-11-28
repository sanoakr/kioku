"""画面ごとのデータ取得。読み取り専用（取り込みを除く）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from .. import episodes, jobs, notes
from ..config import Settings
from .. import claims, topics
from ..store import empty_session_sql

SESSIONS_PAGE_SIZE = 30
TURNS_PAGE_SIZE = 300
FACET_PROJECTS = 80
IMPORT_LOG = "claude-ai-imports.jsonl"
# 取り込みの記録に残す件数（内容は含めない）。会話・プロジェクト・メモリのそれぞれ
LOGGED_RESULT_KEYS = (
    "conversations_in_export", "own", "skipped_other_account", "sessions_added", "turns_added",
    "projects_in_export", "projects_own", "project_sessions_added", "project_turns_added",
    "memories_in_export", "memories_own", "memory_sessions_added", "memory_turns_added",
)
RECENT_IMPORTS = 10


def _facets(con: sqlite3.Connection) -> dict:
    return {
        "source": [tuple(r) for r in con.execute("SELECT source, count(*) FROM session GROUP BY 1 ORDER BY 2 DESC")],
        "project": [tuple(r) for r in con.execute(
            "SELECT project, count(*) FROM session WHERE project IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT ?", (FACET_PROJECTS,))],
        "host": [tuple(r) for r in con.execute(
            "SELECT host, count(*) FROM session WHERE host IS NOT NULL GROUP BY 1 ORDER BY 2 DESC")],
    }


def facets(con: sqlite3.Connection) -> dict:
    return _facets(con)


def _glob(pattern: str) -> str:
    """fnmatch のパターンを SQLite の GLOB に直す（否定の文字クラスの書き方だけが違う）。"""
    return pattern.replace("[!", "[^")


def list_sessions(con: sqlite3.Connection, source=None, project=None, host=None, since=None, until=None,
                  page: int = 1, hide_projects: list[str] | None = None,
                  hide_empty: bool = False) -> tuple[list[sqlite3.Row], int]:
    """セッションの一覧（新しい順）と総数。

    訂正のノート（kind=correction）は出さない（中身は記述の画面の「閉じた理由」で見る）。
    hide_projects は隠す project の fnmatch のパターン（定時巡回などの自動実行。daily-exclude と同じもの）。
    hide_empty は中身の無い会話（store.empty_session_sql）を隠す。
    題の無いセッションには、自動の要約の題を auto_title として添える。
    """
    where = ["id NOT IN (SELECT id FROM note WHERE kind = 'correction')"]
    params: list = []
    for pattern in hide_projects or []:
        where.append("NOT (coalesce(project, '') GLOB ?)")
        params.append(_glob(pattern))
    if hide_empty:
        where.append(f"NOT {empty_session_sql()}")
    for col, value in (("source", source), ("project", project), ("host", host)):
        if value:
            where.append(f"{col} = ?")
            params.append(value)
    if since:
        where.append("started_at >= ?")
        params.append(since)
    if until:
        where.append("started_at < date(?, '+1 day')")
        params.append(until)
    clause = f"WHERE {' AND '.join(where)}"
    total = con.execute(f"SELECT count(*) FROM session {clause}", params).fetchone()[0]
    rows = con.execute(
        "SELECT s.*, CASE WHEN coalesce(s.title, '') = '' THEN e.title END AS auto_title"
        f" FROM (SELECT * FROM session {clause} ORDER BY started_at IS NULL, started_at DESC LIMIT ? OFFSET ?) s"
        " LEFT JOIN episode e ON e.session_id = s.id ORDER BY s.started_at IS NULL, s.started_at DESC",
        (*params, SESSIONS_PAGE_SIZE, (page - 1) * SESSIONS_PAGE_SIZE)).fetchall()
    return rows, total


def get_session(con: sqlite3.Connection, session_id: str, start: int = 0) -> dict | None:
    s = con.execute("SELECT * FROM session WHERE id = ?", (session_id,)).fetchone()
    if s is None:
        return None
    turns = con.execute(
        "SELECT seq, role, ts, text, sidechain FROM turn WHERE session_id = ? AND seq >= ? ORDER BY seq LIMIT ?",
        (session_id, start, TURNS_PAGE_SIZE + 1)).fetchall()
    more = len(turns) > TURNS_PAGE_SIZE
    return {"session": s, "turns": turns[:TURNS_PAGE_SIZE], "next_start": turns[TURNS_PAGE_SIZE]["seq"] if more else None,
            "start": start, "summary": notes.session_summaries(con, [session_id], items=None).get(session_id),
            "topics": topics.for_sessions(con, [session_id]).get(session_id, []),
            "claims": claims.for_session(con, session_id)}


def _q(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def health(settings: Settings, con: sqlite3.Connection) -> dict:
    """保管庫・索引・バックアップの状態。"""
    archive = settings.archive_dir
    blobs = sum(1 for _ in (archive / "blobs").rglob("*.gz")) if (archive / "blobs").exists() else 0

    def lines(name: str) -> int:
        p = archive / name
        return sum(1 for _ in p.open("rb")) if p.exists() else 0

    backups = Path.home() / "kioku-backups"
    latest = sorted(d.name for d in backups.iterdir() if d.is_dir() and d.name[:8].isdigit())[-1:] if backups.exists() else []
    return {
        "blobs": blobs, "ledger_rows": lines("sources.jsonl"), "kg_events": lines("kg-events.jsonl"), "purges": lines("purges.jsonl"),
        "db_mb": round(settings.db_path.stat().st_size / 1e6, 1) if settings.db_path.exists() else 0,
        "sessions": con.execute("SELECT count(*) FROM session").fetchone()[0],
        "turns": con.execute("SELECT count(*) FROM turn").fetchone()[0],
        "windows": con.execute("SELECT count(*) FROM chunk").fetchone()[0],
        "embed_model": (con.execute("SELECT value FROM meta WHERE key = 'embed_model'").fetchone() or [None])[0],
        "tokenizer": (con.execute("SELECT value FROM meta WHERE key = 'tokenizer'").fetchone() or [None])[0],
        "latest_backup": latest[0] if latest else None,
        "jobs": jobs.job_status(settings.log_dir),
    }


def recent_imports(settings: Settings) -> list[dict]:
    path = settings.archive_dir / IMPORT_LOG
    if not path.exists():
        return []
    rows = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return rows[-RECENT_IMPORTS:][::-1]


def log_import(settings: Settings, filename: str | None, result: dict, via: str = "ui") -> None:
    """取り込みの記録（件数だけ。会話の内容は含まない）を追記する。"""
    record = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "via": via, "file": (filename or "")[:120],
              **{k: result.get(k) for k in LOGGED_RESULT_KEYS}}
    with (settings.archive_dir / IMPORT_LOG).open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def mask_account(value: str | None) -> str | None:
    """メールアドレスの表示用の伏せ字（先頭 2 文字とドメインだけ）。"""
    if not value or "@" not in value:
        return value[:8] + "…" if value else None
    local, domain = value.split("@", 1)
    return f"{local[:2]}…@{domain}"


__all__ = [n for n in dir() if not n.startswith("_")]


# 未解決を探すときに見る、直近の要約の数
OPEN_SCAN_LIMIT = 200


def open_items_by_project(con: sqlite3.Connection, days: int, max_projects: int, max_items: int) -> list[dict]:
    """プロジェクトごとに、直近 days 日の最新の要約の「未解決・次にやること」（ホームに出す）。"""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    out: list[dict] = []
    seen: set[str] = set()
    for e in episodes.recent(con, limit=OPEN_SCAN_LIMIT, since=since):
        if not e["project"] or e["project"] in seen:
            continue
        seen.add(e["project"])
        if e["open"]:
            out.append({"project": e["project"], "created_at": e["last_ts"], "session_id": e["session_id"],
                        "title": e["title"], "open": e["open"][:max_items]})
        if len(out) >= max_projects:
            break
    return out


# カレンダーの色の濃さ（その日のセッション数がこの値以上なら次の段）
CALENDAR_LEVELS = (1, 3, 6, 10)


def month_calendar(con: sqlite3.Connection, first: date) -> dict:
    """月のカレンダー。週（月曜はじまり）ごとに、日ごとのセッション数・ノート数と色の段を返す。"""
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    start, end = first.isoformat(), nxt.isoformat()
    sessions = dict(con.execute(
        "SELECT substr(started_at, 1, 10), count(*) FROM session WHERE started_at >= ? AND started_at < ? AND source != 'note'"
        " GROUP BY 1", (start, end)).fetchall())
    note_counts = dict(con.execute(
        "SELECT substr(created_at, 1, 10), count(*) FROM note WHERE created_at >= ? AND created_at < ? GROUP BY 1",
        (start, end)).fetchall())
    weeks: list[list[dict | None]] = [[None] * first.weekday()]
    day = first
    while day < nxt:
        key = day.isoformat()
        n = sessions.get(key, 0)
        weeks[-1].append({"date": key, "day": day.day, "sessions": n, "notes": note_counts.get(key, 0),
                          "level": sum(1 for t in CALENDAR_LEVELS if n >= t), "today": day == date.today()})
        if len(weeks[-1]) == 7:
            weeks.append([])
        day += timedelta(days=1)
    if weeks[-1]:
        weeks[-1] += [None] * (7 - len(weeks[-1]))
    else:
        weeks.pop()
    prev = (first - timedelta(days=1)).replace(day=1)
    return {"month": first.strftime("%Y-%m"), "label": f"{first.year} 年 {first.month} 月", "weeks": weeks,
            "prev": prev.strftime("%Y-%m"), "next": nxt.strftime("%Y-%m"),
            "total_sessions": sum(sessions.values()), "total_notes": sum(note_counts.values())}
