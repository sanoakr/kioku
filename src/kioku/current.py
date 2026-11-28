"""対象の「いま」（docs/design.md §5.9、段階 R5）。MCP の kioku_topic・引き継ぎ・全体の画面が使う。LLM は使わない。

- 対象の解決：名前・別名（topic_name）の完全一致か、表記の差を除いた鍵の一致。無ければ部分一致の候補を返す（勝手に選ばない）
- 生きている記述：現役（valid_to が無い）の記述のうち、発言から LIVE_DAYS 日以内か、その対象の直近 LIVE_RECENT_SESSIONS 会話から出たもの。
  制約と好みは古くても出す。置き換えの判定（§5.6）が古い記述を閉じきれていないための、仮の絞り込み（R7 の整理が動くまで）
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from . import claims, topics
from .mask import mask

LIVE_DAYS = 30
LIVE_RECENT_SESSIONS = 3
ALWAYS_LIVE_TYPES = ("constraint", "preference")  # 古くても出す（時間が経っても価値が減らない）
CURRENT_TYPES = ("constraint", "decision", "state", "preference")  # 出す順
CANDIDATE_LIMIT = 5
RECENT_SESSIONS = 5
RELATED_LIMIT = 8
ITEM_LIMIT = 20  # 1 つの欄に出す記述の上限（種類の順、同じ種類は新しい順）。超えた分は件数だけ（MCP の応答を軽くする）


def resolve(con: sqlite3.Connection, name: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """名前から対象を引く。(対象, 候補)。完全一致が無く部分一致があれば候補だけを返す。"""
    topics.ensure_schema(con)
    name = (name or "").strip()
    if not name:
        return None, []
    found = topics.find(con, name)
    if found:
        return found, []
    key = topics.name_key(name)
    rows = con.execute(
        "SELECT DISTINCT t.name, t.kind, t.sessions FROM topic_name n JOIN topic t ON t.id = n.topic_id"
        " WHERE n.surface LIKE ? OR t.key LIKE ? ORDER BY t.sessions DESC LIMIT ?",
        (f"%{name}%", f"%{key}%", CANDIDATE_LIMIT)).fetchall() if key else []
    return None, [dict(r) for r in rows]


def recent_sessions(con: sqlite3.Connection, topic_id: int, limit: int) -> list[str]:
    """対象が付いた会話の id（新しい順）。"""
    return [r[0] for r in con.execute(
        "SELECT e.session_id FROM episode_topic et JOIN episode e ON e.session_id = et.session_id"
        " WHERE et.topic_id = ? ORDER BY e.last_ts DESC LIMIT ?", (topic_id, limit))]


def is_live(c: dict[str, Any], cutoff: str, recent: set[str]) -> bool:
    return c["type"] in ALWAYS_LIVE_TYPES or (c.get("observed_at") or "") >= cutoff or c["session_id"] in recent


def live_claims(con: sqlite3.Connection, topic_id: int, now: datetime | None = None,
                include_old: bool = False) -> tuple[list[dict[str, Any]], int]:
    """対象の現役の記述のうち生きているもの（新しい順）と、外した古い記述の数。include_old なら全部を返す。"""
    now = now or datetime.now()
    cutoff = (now - timedelta(days=LIVE_DAYS)).strftime("%Y-%m-%d")
    recent = set(recent_sessions(con, topic_id, LIVE_RECENT_SESSIONS))
    active = [c for c in claims.for_topic(con, topic_id, limit=10_000) if not c.get("valid_to")]
    live = [c for c in active if include_old or is_live(c, cutoff, recent)]
    return live, len(active) - len(live)


def _item(c: dict[str, Any]) -> dict[str, Any]:
    out = {"key": c["key"], "type": c["type"], "text": mask(c["text"]), "date": (c.get("observed_at") or "")[:10],
           "session_id": c["session_id"], "origin": c["origin"]}
    if c.get("notes"):
        out["notes"] = c["notes"]  # 食い違いの可能性など（§5.6）
    return out


def view(con: sqlite3.Connection, name: str, include_old: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """対象のいま：名前・種類・別名・会話の数と期間、現在の記述、生きている未解決、直近の会話、一緒に出る対象。"""
    t, candidates = resolve(con, name)
    if t is None:
        if candidates:
            return {"error": "完全に一致する対象が無い。候補から選んで引き直す", "candidates": candidates}
        return {"error": f"対象が見つからない: {name}。kioku_search で探す"}
    page = topics.page(con, t["name"], related_limit=RELATED_LIMIT) or {}
    live, hidden = live_claims(con, t["id"], now, include_old)
    current = sorted((c for c in live if c["type"] in CURRENT_TYPES), key=lambda c: CURRENT_TYPES.index(c["type"]))
    opens = [c for c in live if c["type"] == "open"]
    sessions = [{"session_id": e["session_id"], "date": (e.get("last_ts") or "")[:10], "title": mask(e.get("title") or ""),
                 "one_line": mask(e.get("one_line") or "")} for e in (page.get("timeline") or [])[:RECENT_SESSIONS]]
    from . import review

    out_summary = review.summary_for(con, t["key"])  # 対象ごとの整理のまとめ（R7 を有効にしてから）
    return {
        "topic": {"name": t["name"], "kind": t["kind"], "aliases": page.get("aliases", []), "sessions": t["sessions"],
                  "first": (t.get("first_ts") or "")[:10], "last": (t.get("last_ts") or "")[:10]},
        **({"summary": out_summary} if out_summary else {}),
        "current": [_item(c) for c in current[:ITEM_LIMIT]],
        "open": [_item(c) for c in opens[:ITEM_LIMIT]],
        "more": {"current": max(0, len(current) - ITEM_LIMIT), "open": max(0, len(opens) - ITEM_LIMIT)},
        "hidden_old": hidden,
        "recent_sessions": sessions,
        "related": page.get("related", []),
        "note": f"記述は会話から自動で作ったもの（出典は session_id、kioku_get_session で原文を読める）。各欄は {ITEM_LIMIT} 件まで（残りは more に数）。"
                + ("" if include_old else f"{LIVE_DAYS} 日より古く直近の会話にも無い記述は hidden_old に数だけ。include_old=true で出す"),
    }


# ---- 全体の画面（§5.9 の R6）

ACTIVE_DAYS = 14  # これより最近に会話があれば「動いている」
STALLED_DAYS = 60  # 最後の会話が ACTIVE_DAYS〜これの間で、生きている未解決が残れば「止まっている」
STATUS_KINDS = ("project", "machine")
STATUS_MIN_SESSIONS = 2  # 一覧に出す対象の会話の数の下限（1 回だけの対象は数だけ）
GRAPH_MIN_SESSIONS = 3  # 関係図に出す対象の会話の数の下限
GRAPH_MIN_TOGETHER = 3  # 関係図の線にする、一緒に出た会話の数の下限
EDGE_CLAIMS = 5  # 線に添える、両方の対象が付いた記述の数


def status_of(last: str, live_open: int, now: datetime) -> str:
    """動いている / 止まっている / 休んでいる。"""
    if last >= (now - timedelta(days=ACTIVE_DAYS)).strftime("%Y-%m-%d"):
        return "active"
    if last >= (now - timedelta(days=STALLED_DAYS)).strftime("%Y-%m-%d") and live_open:
        return "stalled"
    return "resting"


def status_rows(con: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    """プロジェクトと機材の一覧：最後の会話の日付、直近 30 日の会話の数、生きている未解決の数、状態。最後の会話の新しい順。"""
    now = now or datetime.now()
    since = (now - timedelta(days=LIVE_DAYS)).strftime("%Y-%m-%d")
    out: dict[str, Any] = {k: [] for k in STATUS_KINDS} | {"hidden": 0}
    for t in con.execute(f"SELECT * FROM topic WHERE kind IN ({','.join('?' * len(STATUS_KINDS))}) ORDER BY last_ts DESC",
                         STATUS_KINDS).fetchall():
        if t["sessions"] < STATUS_MIN_SESSIONS:
            out["hidden"] += 1
            continue
        live, _ = live_claims(con, t["id"], now)
        live_open = sum(1 for c in live if c["type"] == "open")
        recent = con.execute("SELECT COUNT(*) FROM episode_topic et JOIN episode e ON e.session_id = et.session_id"
                             " WHERE et.topic_id = ? AND e.last_ts >= ?", (t["id"], since)).fetchone()[0]
        last = (t["last_ts"] or "")[:10]
        out[t["kind"]].append({"name": t["name"], "sessions": t["sessions"], "last": last, "recent": recent,
                               "open": live_open, "status": status_of(last, live_open, now)})
    return out


def graph_elements(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """対象の関係図（Cytoscape.js の elements）。会話が GRAPH_MIN_SESSIONS 以上の対象を、一緒に出た会話の数でつなぐ。

    線には、両方の対象が付いた現役の記述を新しい順に EDGE_CLAIMS 件まで添える。
    """
    pairs = con.execute(
        "SELECT a.topic_id AS x, b.topic_id AS y, COUNT(*) AS n FROM episode_topic a JOIN episode_topic b"
        " ON a.session_id = b.session_id AND a.topic_id < b.topic_id GROUP BY a.topic_id, b.topic_id HAVING n >= ?",
        (GRAPH_MIN_TOGETHER,)).fetchall()
    topics_by_id = {r["id"]: r for r in con.execute("SELECT * FROM topic WHERE sessions >= ?", (GRAPH_MIN_SESSIONS,))}
    pairs = [p for p in pairs if p["x"] in topics_by_id and p["y"] in topics_by_id]
    used = {p["x"] for p in pairs} | {p["y"] for p in pairs}
    shared: dict[tuple[int, int], list[sqlite3.Row]] = {}
    if pairs:
        for r in con.execute(
                "SELECT a.topic_id AS x, b.topic_id AS y, c.text, c.observed_at FROM claim_topic a JOIN claim_topic b"
                " ON a.claim_id = b.claim_id AND a.topic_id < b.topic_id JOIN claim c ON c.id = a.claim_id"
                " WHERE c.valid_to IS NULL ORDER BY c.observed_at DESC"):
            items = shared.setdefault((r["x"], r["y"]), [])
            if len(items) < EDGE_CLAIMS:
                items.append(r)
    elements: list[dict[str, Any]] = []
    for tid in sorted(used):
        t = topics_by_id[tid]
        elements.append({"data": {
            "id": f"t{tid}", "label": t["name"], "kind": "topic", "tkind": t["kind"] or "", "count": t["sessions"],
            "href": f"/ui/topics/{quote(t['name'], safe='')}",
            "detail": [["種類", t["kind"] or "-"], ["会話", t["sessions"]], ["最後", (t["last_ts"] or "")[:10]]]}})
    for p in pairs:
        claims_here = shared.get((p["x"], p["y"]), [])
        detail = [["一緒に出た会話", p["n"]]] + [[(c["observed_at"] or "")[:10], mask(c["text"])] for c in claims_here]
        elements.append({"data": {
            "id": f"e{p['x']}-{p['y']}", "source": f"t{p['x']}", "target": f"t{p['y']}", "kind": "together", "count": p["n"],
            "label": "", "detail": detail,
            "detail_label": f"{topics_by_id[p['x']]['name']} — {topics_by_id[p['y']]['name']}"}})
    return elements


# --- 対象のページの図（2026-11-28）。どちらも LLM は使わない ---------------------------------------------------

EGO_NEIGHBORS = 12  # 対象の関係図に出す、一緒に出る対象の数
EGO_PAIR_MIN = 2  # まわりの対象どうしを線でつなぐ、一緒に出た会話の数の下限（中心との線は 1 から）
LANE_LABELS = {"decision": "決定", "constraint": "制約", "state": "状態", "open": "未解決", "event": "出来事",
               "preference": "好み", "learned": "分かったこと"}
CLOSE_LABELS = {"update": "置き換わった", "resolve": "片付いた", "review_resolved": "片付いた（整理）",
                "review_superseded": "置き換わった（整理）", "review_obsolete": "前提が無くなった（整理）"}
CHAINS_MAX = 15  # 変化の時系列に出す変化（閉じた記述から新しい記述への並び）の数（新しい順）
BAR_MIN_PCT = 0.8  # 短すぎる期間の棒も見えるようにする幅（%）
TICKS_DAY_MAX = 21  # 期間がこれ以下なら日ごと、TICKS_WEEK_MAX 以下なら週ごと、それより長ければ月ごとに目盛り
TICKS_WEEK_MAX = 120


def _topic_node(t: sqlite3.Row | dict[str, Any], depth: int) -> dict[str, Any]:
    return {"data": {
        "id": f"t{t['id']}", "label": t["name"], "kind": "topic", "tkind": t["kind"] or "", "count": t["sessions"], "depth": depth,
        "center": 1 if depth == 0 else 0, "href": f"/ui/topics/{quote(t['name'], safe='')}",
        "detail": [["種類", t["kind"] or "-"], ["会話", t["sessions"]], ["最後", (t["last_ts"] or "")[:10]]]}}


def _shared_claims(con: sqlite3.Connection, ids: set[int]) -> dict[tuple[int, int], list[sqlite3.Row]]:
    shared: dict[tuple[int, int], list[sqlite3.Row]] = {}
    marks = ",".join("?" * len(ids))
    for r in con.execute(
            "SELECT a.topic_id AS x, b.topic_id AS y, c.text, c.observed_at FROM claim_topic a JOIN claim_topic b"
            " ON a.claim_id = b.claim_id AND a.topic_id < b.topic_id JOIN claim c ON c.id = a.claim_id"
            f" WHERE c.valid_to IS NULL AND a.topic_id IN ({marks}) AND b.topic_id IN ({marks}) ORDER BY c.observed_at DESC",
            [*ids, *ids]):
        items = shared.setdefault((r["x"], r["y"]), [])
        if len(items) < EDGE_CLAIMS:
            items.append(r)
    return shared


def topic_graph(con: sqlite3.Connection, name: str) -> list[dict[str, Any]] | None:
    """1 つの対象を中心に、一緒に出る対象（多い順に EGO_NEIGHBORS 件）をつないだ図（Cytoscape.js の elements）。

    中心との線は、一緒に出た会話の数。まわりの対象どうしは EGO_PAIR_MIN 以上のときだけつなぐ。線には両方が付いた現役の記述を添える。
    """
    t, _ = resolve(con, name)
    if t is None:
        return None
    neighbors = con.execute(
        "SELECT t.*, COUNT(*) AS together FROM episode_topic a JOIN episode_topic b ON b.session_id = a.session_id"
        " AND b.topic_id != a.topic_id JOIN topic t ON t.id = b.topic_id WHERE a.topic_id = ?"
        " GROUP BY t.id ORDER BY together DESC, t.sessions DESC LIMIT ?", (t["id"], EGO_NEIGHBORS)).fetchall()
    by_id: dict[int, Any] = {t["id"]: t, **{r["id"]: r for r in neighbors}}
    ids = set(by_id)
    marks = ",".join("?" * len(ids))
    pairs = [p for p in con.execute(
        "SELECT a.topic_id AS x, b.topic_id AS y, COUNT(*) AS n FROM episode_topic a JOIN episode_topic b"
        f" ON a.session_id = b.session_id AND a.topic_id < b.topic_id WHERE a.topic_id IN ({marks}) AND b.topic_id IN ({marks})"
        " GROUP BY a.topic_id, b.topic_id", [*ids, *ids]) if t["id"] in (p["x"], p["y"]) or p["n"] >= EGO_PAIR_MIN]
    shared = _shared_claims(con, ids)
    elements = [_topic_node(by_id[i], 0 if i == t["id"] else 1) for i in [t["id"], *[r["id"] for r in neighbors]]]
    for p in pairs:
        detail = [["一緒に出た会話", p["n"]]] + [[(c["observed_at"] or "")[:10], mask(c["text"])] for c in shared.get((p["x"], p["y"]), [])]
        elements.append({"data": {
            "id": f"e{p['x']}-{p['y']}", "source": f"t{p['x']}", "target": f"t{p['y']}", "kind": "together", "count": p["n"],
            "label": "", "detail": detail, "detail_label": f"{by_id[p['x']]['name']} — {by_id[p['y']]['name']}"}})
    return elements


def _day(ts: str) -> datetime:
    return datetime.fromisoformat(ts[:10])


def _ticks(t0: datetime, t1: datetime) -> list[tuple[datetime, str]]:
    span = (t1 - t0).days
    if span <= TICKS_DAY_MAX:
        step, fmt = timedelta(days=1), "%m-%d"
        d = t0
    elif span <= TICKS_WEEK_MAX:
        step, fmt = timedelta(days=7), "%m-%d"
        d = t0 + timedelta(days=(7 - t0.weekday()) % 7)  # 月曜
    else:
        out, d = [], t0.replace(day=1)
        while d <= t1:
            if d >= t0:
                out.append((d, f"{d:%Y-%m}"))
            d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        return out
    out = []
    while d <= t1:
        out.append((d, d.strftime(fmt)))
        d += step
    return out


def change_chains(con: sqlite3.Connection, topic_id: int, now: datetime | None = None, limit: int = CHAINS_MAX) -> dict[str, Any]:
    """変化の時系列（年表）。閉じた記述と、それを閉じた新しい記述を並び（A → B → C）にまとめ、各記述を有効だった期間の棒にする。

    棒の左端は発言の日、右端は閉じた日（現役なら今日）。位置は期間全体（いちばん古い記述 〜 今日）に対する % で返す。
    並びは、最後に変わった日の新しい順に CHAINS_MAX 件。変化の無い記述は出さない（対象のページの「現在の状態」で見る）。
    """
    now = (now or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    closed = con.execute(
        "SELECT o.* FROM claim o JOIN claim_topic ct ON ct.claim_id = o.id WHERE ct.topic_id = ? AND o.valid_to IS NOT NULL"
        f" AND o.closed_as IN ({','.join('?' * len(CLOSE_LABELS))}) AND o.observed_at IS NOT NULL", (topic_id, *CLOSE_LABELS)).fetchall()
    if not closed:
        return {"chains": [], "ticks": [], "start": None, "end": now.strftime("%Y-%m-%d")}
    keys = {r["closed_by"] for r in closed if r["closed_by"]}
    newer = {r["key"]: r for r in con.execute(
        f"SELECT * FROM claim WHERE key IN ({','.join('?' * len(keys))})", list(keys))} if keys else {}
    # 並びにまとめる：閉じた記述 → 閉じた理由の記述 → …（その記述もまた閉じられていれば続く）
    by_key = {r["key"]: r for r in closed} | {k: v for k, v in newer.items() if k not in {r["key"] for r in closed}}
    successors = {r["key"]: r["closed_by"] for r in closed if r["closed_by"] in by_key}
    has_pred = set(successors.values())
    chains: list[list[sqlite3.Row]] = []
    visited: set[str] = set()

    def walk(r: sqlite3.Row) -> None:
        chain, key = [r], r["key"]
        visited.add(key)
        while key in successors and successors[key] not in visited:
            key = successors[key]
            visited.add(key)
            chain.append(by_key[key])
        chains.append(chain)

    ordered = sorted(closed, key=lambda r: r["observed_at"])
    for r in ordered:
        if r["key"] not in has_pred:  # 並びの先頭から辿る
            walk(r)
    for r in ordered:  # 互いに閉じ合う輪は、残った古い方から
        if r["key"] not in visited:
            walk(r)
    chains.sort(key=lambda c: max((x["valid_to"] or x["observed_at"]) for x in c), reverse=True)
    chains = chains[:limit]
    t0 = min(_day(x["observed_at"]) for c in chains for x in c)
    t1 = max(now, max(_day(x["valid_to"] or x["observed_at"]) for c in chains for x in c))
    span = max((t1 - t0).days, 1)

    def pct(d: datetime) -> float:
        return round((d - t0).days / span * 100, 2)

    out = []
    for c in chains:
        rows = []
        for i, x in enumerate(c):
            start, end = _day(x["observed_at"]), _day(x["valid_to"]) if x["valid_to"] else t1
            left = pct(start)
            rows.append({
                "type": x["type"], "type_label": LANE_LABELS.get(x["type"], x["type"]), "text": mask(x["text"]),
                "start": x["observed_at"][:10], "end": (x["valid_to"] or "")[:10], "live": x["valid_to"] is None,
                "how": CLOSE_LABELS.get(x["closed_as"] or "") if x["valid_to"] and i < len(c) - 1 else
                (CLOSE_LABELS.get(x["closed_as"] or "", "閉じた") if x["valid_to"] else None),
                "left": left, "width": max(pct(end) - left, BAR_MIN_PCT),
                "href": f"/ui/sessions/{quote(x['session_id'], safe='')}" + (f"#t{x['seq']}" if x["seq"] is not None else "")})
        out.append(rows)
    return {"chains": out, "start": t0.strftime("%Y-%m-%d"), "end": t1.strftime("%Y-%m-%d"),
            "ticks": [{"label": label, "left": pct(d)} for d, label in _ticks(t0, t1)]}
