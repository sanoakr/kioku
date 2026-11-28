"""MCP から呼ぶ読み取り専用の操作（docs/design.md §8）。応答の本文は秘密情報を伏せる。"""
from __future__ import annotations

from . import embed, notes, topics
from .archive import Archive
from .config import Settings
from .mask import mask
from .search import Filters, SessionHit, hybrid_search, search, semantic_search
from .store import connect

MAX_LIMIT = 50
MAX_TURNS = 200
# 1 発話の本文の上限（超えたら truncated を立てる）
TURN_TEXT_MAX = 4000
MODES = ("auto", "lex", "sem", "hybrid")
# 関連する会話（GET /v1/search、hibi のタスクに添える）。除外する会話を除いてから切るので、多めに取る
RELATED_LIMIT_MAX = 10
RELATED_CANDIDATES = 30
RELATED_TEXT_MAX = 200
TOOL_ROLES = frozenset({"tool_call", "tool_result"})


def _session_dict(sh: SessionHit, summary: dict | None = None, topic_names: list[str] | None = None) -> dict:
    out = {
        "session_id": sh.session_id, "title": mask(sh.title), "project": sh.project, "source": sh.source,
        "started_at": sh.started_at, "matches": sh.total_hits,
        "hits": [{"seq": h.seq, "role": h.role, "ts": h.ts, "via": h.via, "text": mask(h.snippet)} for h in sh.hits],
    }
    if summary:
        # その会話の要約（自動の要約か日誌）。原文を読む前に、当たりかどうかを判断する材料
        out["summary"] = {k: summary[k] for k in ("title", "one_line", "did", "decisions", "open", "note_id") if summary.get(k)}
    if topic_names:
        out["topics"] = topic_names  # 要約から自動で付けた対象（§5.6）
    return out


def related_sessions(settings: Settings, query: str, limit: int, excludes: list[str]) -> dict:
    """語彙検索だけで関連する会話を返す（GET /v1/search、§8.2）。意味検索は使わない（Ollama を呼ばない）。

    excludes（日ごとのまとめと同じ project のパターン）に当たる会話は除く。返すのは題・1 行の要約・当たった箇所の抜粋だけ。
    """
    from fnmatch import fnmatchcase

    limit = max(1, min(limit, RELATED_LIMIT_MAX))
    con = connect(settings.db_path)
    try:
        # ツールの入出力だけに当たった会話は除く（hibi のタスクの一覧を MCP で出しただけの会話など）
        hits = [h for h in search(con, query, Filters(), RELATED_CANDIDATES)
                if not any(fnmatchcase(h.project or "", p) for p in excludes)
                and not {x.role for x in h.hits} <= TOOL_ROLES][:limit]
        summaries = notes.session_summaries(con, [h.session_id for h in hits])
    finally:
        con.close()

    def clip(text: str | None) -> str:
        s = mask(text or "").strip()
        return s if len(s) <= RELATED_TEXT_MAX else s[: RELATED_TEXT_MAX - 1] + "…"

    out = []
    for h in hits:
        summary = summaries.get(h.session_id) or {}
        out.append({"session_id": h.session_id, "title": clip(summary.get("title") or h.title), "one_line": clip(summary.get("one_line")),
                    "project": h.project, "started_at": h.started_at, "snippet": clip(h.hits[0].snippet if h.hits else "")})
    return {"sessions": out}


def search_sessions(
    settings: Settings, query: str, mode: str = "auto", project: str | None = None, source: str | None = None,
    since: str | None = None, until: str | None = None, limit: int = 10,
) -> dict:
    if mode not in MODES:
        return {"error": f"mode は {', '.join(MODES)} のどれか"}
    limit = max(1, min(limit, MAX_LIMIT))
    filters = Filters(project, source, None, since, until)
    con = connect(settings.db_path)
    try:
        used = mode
        if mode == "auto":
            used = "hybrid" if embed.has_vectors(con) else "lex"
        note = None
        try:
            if used == "lex":
                results = search(con, query, filters, limit)
            else:
                embedder = embed.OllamaEmbedder(settings.ollama_url, settings.embed_model)
                results = (semantic_search if used == "sem" else hybrid_search)(con, embedder, query, filters, limit)
        except embed.EmbedError as exc:
            if mode != "auto":
                return {"error": str(exc)}
            used, note = "lex", "意味検索に届かないので語彙検索だけで返した"
            results = search(con, query, filters, limit)
        ids = [r.session_id for r in results]
        summaries = notes.session_summaries(con, ids)
        tagged = topics.for_sessions(con, ids)
        out = {"mode": used, "count": len(results), "sessions": [
            _session_dict(r, summaries.get(r.session_id), [t["name"] for t in tagged.get(r.session_id, [])]) for r in results]}
        if note:
            out["note"] = note
        return out
    finally:
        con.close()


def get_session(settings: Settings, session_id: str, from_seq: int = 0, limit: int = 40, roles: list[str] | None = None) -> dict:
    limit = max(1, min(limit, MAX_TURNS))
    con = connect(settings.db_path)
    try:
        s = con.execute("SELECT * FROM session WHERE id = ?", (session_id,)).fetchone()
        if s is None:
            return {"error": "session-not-found"}
        where, params = "session_id = ? AND seq >= ?", [session_id, from_seq]
        if roles:
            where += f" AND role IN ({','.join('?' * len(roles))})"
            params += roles
        rows = con.execute(f"SELECT seq, role, ts, text FROM turn WHERE {where} ORDER BY seq LIMIT ?", (*params, limit + 1)).fetchall()
        more = len(rows) > limit
        turns = [
            {"seq": r["seq"], "role": r["role"], "ts": r["ts"], "text": mask(r["text"][:TURN_TEXT_MAX]),
             "truncated": len(r["text"]) > TURN_TEXT_MAX}
            for r in rows[:limit]
        ]
        return {
            "session_id": s["id"], "title": mask(s["title"]), "project": s["project"], "source": s["source"],
            "host": s["host"], "started_at": s["started_at"], "ended_at": s["ended_at"], "turn_count": s["turn_count"],
            "turns": turns, "next_seq": rows[limit]["seq"] if more else None,
        }
    finally:
        con.close()


def _hosts(con) -> list[dict]:
    """会話ログを送ってきたマシンごとの、セッション数・最新の会話・最後に受信した時刻。"""
    last = {r[0].removeprefix("last_upload:"): r[1] for r in con.execute("SELECT key, value FROM meta WHERE key LIKE 'last_upload:%'")}
    rows = {r["host"]: r for r in con.execute(
        "SELECT host, count(*) AS sessions, max(ended_at) AS latest FROM session WHERE source = 'claude_code' AND host IS NOT NULL"
        " GROUP BY host")}
    return [
        {"host": h, "sessions": rows[h]["sessions"] if h in rows else 0, "latest_session": rows[h]["latest"] if h in rows else None,
         "last_received": last.get(h)}
        for h in sorted(set(rows) | set(last))
    ]


def status(settings: Settings) -> dict:
    con = connect(settings.db_path)
    try:
        def counts(sql: str) -> dict:
            return {r[0]: r[1] for r in con.execute(sql)}

        return {
            "sessions": counts("SELECT source, count(*) FROM session GROUP BY 1"),
            "turns": con.execute("SELECT count(*) FROM turn").fetchone()[0],
            "projects": counts("SELECT project, count(*) FROM session GROUP BY 1 ORDER BY 2 DESC LIMIT 30"),
            "hosts": _hosts(con),
            "last_claude_ai_export": (con.execute("SELECT value FROM meta WHERE key = 'last_claude_ai_export'").fetchone() or [None])[0],
            "embedded_windows": con.execute("SELECT count(*) FROM chunk").fetchone()[0],
            "latest": con.execute("SELECT max(ended_at) FROM session").fetchone()[0],
        }
    finally:
        con.close()


def topic_view(settings: Settings, name: str, include_old: bool = False) -> dict:
    """対象のいま（current.view、§5.9）。"""
    from . import current

    con = connect(settings.db_path)
    try:
        return current.view(con, name, include_old)
    finally:
        con.close()


def note_add(
    settings: Settings, title: str, body: str, kind: str = "memo", tags: list[str] | None = None,
    project: str | None = None, supersedes: str | None = None, actor: str | None = None,
) -> dict:
    """ノートを追記する。リモートから使えるのは追記だけ（訂正は supersedes を付けた新しいノート）。"""
    con = connect(settings.db_path)
    try:
        return notes.add_note(con, Archive(settings.archive_dir), title, body, kind, tags, project, supersedes, actor)
    finally:
        con.close()


def recent_notes(settings: Settings, kind: str | None = None, project: str | None = None, since: str | None = None,
                 limit: int = notes.RECENT_DEFAULT, include_superseded: bool = False) -> dict:
    con = connect(settings.db_path)
    try:
        return notes.recent_notes(con, kind, project, since, limit, include_superseded)
    finally:
        con.close()
