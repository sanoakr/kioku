"""語彙検索（docs/design.md §7.1, §7.3）。結果はセッション単位にまとめる。"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from . import embed
from .textindex import build_match, normalize, query_terms

# セッションにまとめる前に取る発話の上限（bm25 の上位から）
CANDIDATE_LIMIT = 3000
SNIPPET_WIDTH = 60
SENTENCE_FRAGMENT_MIN = 5
# 役割ごとの重み（bm25 に掛ける）。ツールの入出力は語が多く当たりやすいので下げる
ROLE_WEIGHT = {"user": 1.0, "assistant": 1.0, "text": 0.9, "tool_call": 0.5, "tool_result": 0.4}
DEFAULT_ROLE_WEIGHT = 0.8
# 順位の統合（RRF）の定数。大きいほど上位への偏りが弱まる
RRF_K = 60
# 統合の前に各検索から取るセッション数
FUSION_DEPTH = 50
SEMANTIC_SNIPPET_CHARS = 160


@dataclass(frozen=True)
class Filters:
    project: str | None = None
    source: str | None = None
    role: str | None = None
    since: str | None = None  # 'YYYY-MM-DD'
    until: str | None = None


@dataclass
class Hit:
    turn_id: int
    seq: int
    role: str
    ts: str | None
    snippet: str
    via: str = "lex"  # lex: 語彙検索、sem: 意味検索


@dataclass
class SessionHit:
    session_id: str
    title: str | None
    project: str | None
    source: str
    started_at: str | None
    score: float  # 小さいほど良い（語彙は bm25、意味はコサイン距離、統合は -RRF）
    hits: list[Hit] = field(default_factory=list)
    total_hits: int = 0


def _locate(folded: str, term: str) -> int:
    """語の位置。文のように長い語は全体では見つからないので、3 文字、2 文字の断片の最初の出現で代える。"""
    pos = folded.find(term)
    if pos >= 0 or len(term) < SENTENCE_FRAGMENT_MIN:
        return pos
    for size in (3, 2):
        hits = [p for i in range(len(term) - size + 1) if (p := folded.find(term[i:i + size])) >= 0]
        if hits:
            return min(hits)
    return -1


def snippet(text: str, terms: list[str], width: int = SNIPPET_WIDTH) -> str:
    """最初に当たった語の前後を切り出す。大文字小文字と全角半角は無視して探す。"""
    folded = normalize(text).lower()
    positions = [p for t in terms if (p := _locate(folded, t.lower())) >= 0]
    if not positions:
        return text[: width * 2].replace("\n", " ")
    start = max(0, min(positions) - width)
    end = min(len(text), min(positions) + width)
    return ("…" if start else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")


def search(
    con: sqlite3.Connection, query: str, filters: Filters = Filters(), limit: int = 20, per_session: int = 3
) -> list[SessionHit]:
    match = build_match(query)
    if match is None:
        return []
    where = ["turn_fts MATCH ?"]
    params: list = [match]
    for col, value in (("s.project", filters.project), ("s.source", filters.source), ("t.role", filters.role)):
        if value:
            where.append(f"{col} = ?")
            params.append(value)
    if filters.since:
        where.append("t.ts >= ?")
        params.append(filters.since)
    if filters.until:
        where.append("t.ts < date(?, '+1 day')")
        params.append(filters.until)
    rows = con.execute(
        "SELECT t.id, t.session_id, t.seq, t.role, t.ts, t.text, bm25(turn_fts) AS score,"
        " s.title, s.project, s.source, s.started_at"
        " FROM turn_fts JOIN turn t ON t.id = turn_fts.rowid JOIN session s ON s.id = t.session_id"
        f" WHERE {' AND '.join(where)} ORDER BY score LIMIT ?",
        (*params, CANDIDATE_LIMIT),
    ).fetchall()
    terms = query_terms(query)
    # bm25 は負で、小さいほど良い。重みを掛けてから並べ直す
    scored = sorted(rows, key=lambda r: r["score"] * ROLE_WEIGHT.get(r["role"], DEFAULT_ROLE_WEIGHT))
    sessions: dict[str, SessionHit] = {}
    for r in scored:
        sh = sessions.get(r["session_id"])
        if sh is None:
            # セッションの点は最良の発話の点
            sh = sessions[r["session_id"]] = SessionHit(
                r["session_id"], r["title"], r["project"], r["source"], r["started_at"],
                r["score"] * ROLE_WEIGHT.get(r["role"], DEFAULT_ROLE_WEIGHT),
            )
        sh.total_hits += 1
        if len(sh.hits) < per_session:
            sh.hits.append(Hit(r["id"], r["seq"], r["role"], r["ts"], snippet(r["text"], terms)))
    return sorted(sessions.values(), key=lambda s: s.score)[:limit]


def semantic_search(
    con: sqlite3.Connection, embedder: embed.Embedder, query: str, filters: Filters = Filters(),
    limit: int = 20, per_session: int = 3,
) -> list[SessionHit]:
    """問い合わせに意味の近い窓を探し、セッション単位にまとめる。

    近傍を KNN_CANDIDATES 件取ってから絞り込むので、絞り込みが厳しいと結果が減ることがある。
    """
    if not query.strip():
        return []
    near = embed.nearest(con, embedder.embed_query(query))
    if not near:
        return []
    distance = dict(near)
    marks = ",".join("?" * len(distance))
    where = [f"c.id IN ({marks})"]
    params: list = list(distance)
    for col, value in (("s.project", filters.project), ("s.source", filters.source)):
        if value:
            where.append(f"{col} = ?")
            params.append(value)
    if filters.since:
        where.append("t.ts >= ?")
        params.append(filters.since)
    if filters.until:
        where.append("t.ts < date(?, '+1 day')")
        params.append(filters.until)
    rows = con.execute(
        "SELECT c.id, c.session_id, c.first_turn, c.text, t.seq, t.ts, s.title, s.project, s.source, s.started_at"
        " FROM chunk c JOIN turn t ON t.id = c.first_turn JOIN session s ON s.id = c.session_id"
        f" WHERE {' AND '.join(where)}", params).fetchall()
    sessions: dict[str, SessionHit] = {}
    for r in sorted(rows, key=lambda r: distance[r["id"]]):
        sh = sessions.get(r["session_id"])
        if sh is None:
            sh = sessions[r["session_id"]] = SessionHit(
                r["session_id"], r["title"], r["project"], r["source"], r["started_at"], distance[r["id"]])
        sh.total_hits += 1
        if len(sh.hits) < per_session:
            body = r["text"].split("\n", 1)[-1] if r["text"].startswith("[") else r["text"]
            sh.hits.append(Hit(r["first_turn"], r["seq"], "window", r["ts"],
                               body[:SEMANTIC_SNIPPET_CHARS].replace("\n", " "), "sem"))
    return sorted(sessions.values(), key=lambda s: s.score)[:limit]


def hybrid_search(
    con: sqlite3.Connection, embedder: embed.Embedder, query: str, filters: Filters = Filters(),
    limit: int = 20, per_session: int = 3,
) -> list[SessionHit]:
    """語彙検索と意味検索の結果を、セッション単位の順位で統合する（RRF）。"""
    lex = search(con, query, filters, FUSION_DEPTH, per_session)
    sem = semantic_search(con, embedder, query, filters, FUSION_DEPTH, per_session)
    fused: dict[str, SessionHit] = {}
    rrf: dict[str, float] = {}
    for results in (lex, sem):
        for rank, sh in enumerate(results, start=1):
            rrf[sh.session_id] = rrf.get(sh.session_id, 0.0) + 1.0 / (RRF_K + rank)
            cur = fused.get(sh.session_id)
            if cur is None:
                fused[sh.session_id] = SessionHit(sh.session_id, sh.title, sh.project, sh.source, sh.started_at,
                                                  0.0, list(sh.hits), sh.total_hits)
            else:
                cur.hits.extend(sh.hits)
                cur.total_hits += sh.total_hits
    for sid, sh in fused.items():
        sh.score = -rrf[sid]
        sh.hits = sh.hits[: per_session + 1]
    return sorted(fused.values(), key=lambda s: s.score)[:limit]
