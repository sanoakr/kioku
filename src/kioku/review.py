"""対象ごとの整理（docs/design.md §5.9、段階 R7）。

置き換えの判定（links.py）は記述の組ごとに見るので、言い方の違う後続の記述や、会話の流れで自然に片付いたものを拾えない。
ここでは対象ごとに、現役の記述と会話の一行の要約をまとめて Claude に読ませ、もう現在のことではない記述（片付いた・置き換わった・
意味を失った）と、その根拠（あとの記述か会話）を返させる。同じ呼び出しで、対象の短いまとめも作る。

- 対象：会話が MIN_SESSIONS 以上で、現役の記述がある対象
- 入力：整理の閉じを除いた現役の記述（置き換えと訂正で閉じたものは入れない）と、会話の一行の要約（新しい順に SESSION_LINES 件まで）。
  入力のハッシュが変わった対象だけを呼ぶ
- 検査：根拠が、閉じる記述より発言の時刻があとでなければ捨てる。根拠の権限（記述の origin、会話なら「抽出」）が同じか上で、
  確信度が CLOSE_MIN_CONFIDENCE 以上のときだけ閉じる。閉じる種類は「いまの値」を持つ記述だけ（resolved は未解決だけ）
- キャッシュ：`derived/review-steps.jsonl`（追記のみ）。番号と記述の鍵の対応も一緒に置くので、作り直しても同じ閉じになる。
  links.apply が置き換えのあと・訂正の前に apply_cached を呼ぶ（ENABLED のときだけ）
- ENABLED は、判定役の評価（閉じた判定の正しさ 90% 以上、まとめの誤り 5% 以下）を満たすまで False
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import claims, episodes
from .batch.llm import LLMError, parse_json_lenient
from .mask import mask

# 判定役の評価を満たすまで、閉じを記述に当てない（§5.9 の R7）。
# 2026-11-28、review-v2 で 20 対象を評価：当てる閉じの正しさ 96.9%（65 件中 63）、まとめの誤り 3.3%（60 文中 2）。基準を満たしたので有効にした
ENABLED = True
# 版。プロンプトや渡すものを変えたら上げる
# v1: 対象ごとに、現役の記述（番号・日付・種類・文・会話の題）と会話の一行の要約を渡し、閉じる記述とまとめを返させる。
#     判定役の評価（2026-11-28、20 対象）で、当てる閉じの正しさ 70%（誤りの 22/23 は同じ内容の言い直しを superseded にしたもの）、
#     まとめの誤り 18%（裏付けの無い文）で、基準に届かなかった
# v2: superseded は値や方針が変わったときだけ（言い直し・待ちの続きは閉じない）。まとめの各文に、もとにした記述の番号（from）を付けさせ、
#     番号の無い文・範囲外の番号・同じ整理で閉じる記述を挙げた文は捨てる
GENERATOR = "review-v2"
DEFAULT_MODEL = "claude-opus-5-5"
CACHE_FILE = "review-steps.jsonl"
MIN_SESSIONS = 5
SESSION_LINES = 20
CLOSE_MIN_CONFIDENCE = 0.7
CLOSABLE = ("decision", "state", "constraint", "preference", "open")
ACTIONS = ("resolved", "superseded", "obsolete")
ORIGIN_RANK = {"explicit": 0, "extracted": 1, "imported": 2}  # 小さいほど権限が高い
SESSION_RANK = ORIGIN_RANK["extracted"]  # 会話そのものを根拠にするときの権限
SUMMARY_ITEMS = 5
REASON_MAX = 300

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS topic_review(
    topic_key TEXT PRIMARY KEY, name TEXT NOT NULL, generator TEXT NOT NULL, what TEXT, now TEXT NOT NULL, created_at TEXT NOT NULL
);
"""

SYSTEM = """オーナーと AI エージェントの過去の会話から自動で取り出した、1 つの対象（プロジェクト・マシン・ツールなど）についての
現役の記述の一覧と、その対象が出てきた会話の一覧を読む。

目的 1: もう現在のことではない記述を見つける。
- resolved: 未解決（open）のことが、あとの記述か会話で済んだ・片付いたと分かる
- superseded: 同じ項目の値や方針が、あとの記述で別の値・別の方針に変わった。
  同じ内容の言い直し、同じ待ち・同じ監視の続き、詳しくしただけの記述は superseded にしない（古い方もいまも正しいので閉じない）
- obsolete: あとの記述か会話から、前提が無くなった（やめた計画、無くなった環境・機材、使わなくなった道具）と分かる
それぞれ by に根拠を入れる。根拠は、閉じる記述より日付があとの記述の番号（c…）か会話の番号（s…）。根拠の無いものは出さない。
確かなものだけを出す。会話の題や一行だけでは片付いたか分からない未解決は、残す。迷ったら残す。
似ているだけの別の項目（別のリポジトリ・別のマシン・別の試験）は閉じない。複数の値を同時に持てる項目に値が加わっただけなら閉じない。

目的 2: 対象の短いまとめ。what は対象が何か 1 文。now は、閉じない記述から分かるいまの状態を 5 項目まで（1 項目 1 文）。
各文の from に、その文のもとにした記述の番号（c…）を入れる。from の記述に書かれていることだけを書く。
会話の題・一行、一般知識、推測で補わない。決めただけのことを「入った」「済んだ」と書かない。閉じる記述は from に入れない。

出力は JSON の値 1 つだけ:
{"close": [{"id": "c3", "as": "resolved", "by": "c12", "confidence": 0.9, "reason": "1 文"}],
 "summary": {"what": {"text": "1 文", "from": ["c1", "c4"]}, "now": [{"text": "1 文", "from": ["c12"]}]}}"""


def ensure_schema(con: sqlite3.Connection) -> None:
    claims.ensure_schema(con)
    con.executescript(SCHEMA_SQL)


def generator_id(model: str) -> str:
    return f"{GENERATOR}/{model}"


@dataclass
class Stats:
    topics: int = 0
    reviewed: int = 0
    cached: int = 0
    calls: int = 0
    errors: int = 0
    proposed: int = 0
    stopped_early: bool = False
    closed: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0


@dataclass
class Input:
    topic: dict[str, Any]
    claims: list[dict[str, Any]]  # c1, c2, … の順（日付の古い順）
    sessions: list[dict[str, Any]]  # s1, s2, … の順（新しい順）
    text: str
    key: str


def targets(con: sqlite3.Connection, names: list[str] | None = None) -> list[dict[str, Any]]:
    """整理する対象（会話の多い順）。names があればその対象だけ。"""
    if names:  # 指定した対象は、会話の数によらず整理する
        wanted = set(names)
        return [dict(r) for r in con.execute("SELECT * FROM topic ORDER BY sessions DESC, name") if r["name"] in wanted]
    return [dict(r) for r in con.execute("SELECT * FROM topic WHERE sessions >= ? ORDER BY sessions DESC, name", (MIN_SESSIONS,))]


def _open_claims(con: sqlite3.Connection, topic_id: int) -> list[dict[str, Any]]:
    """整理の入力にする記述：現役か、整理で閉じたもの（置き換えと訂正で閉じたものは入れない）。古い順。"""
    return [dict(r) for r in con.execute(
        "SELECT c.key, c.session_id, c.origin, c.type, c.text, c.observed_at FROM claim_topic ct JOIN claim c ON c.id = ct.claim_id"
        " WHERE ct.topic_id = ? AND c.key IS NOT NULL AND (c.valid_to IS NULL OR c.closed_as LIKE 'review_%')"
        " ORDER BY c.observed_at, c.id", (topic_id,))]


def build_input(con: sqlite3.Connection, topic: dict[str, Any], generator: str) -> Input | None:
    items = _open_claims(con, topic["id"])
    if not items:
        return None
    sessions = [dict(r) for r in con.execute(
        "SELECT e.session_id, e.title, e.one_line, e.last_ts FROM episode_topic et JOIN episode e ON e.session_id = et.session_id"
        " WHERE et.topic_id = ? ORDER BY e.last_ts DESC LIMIT ?", (topic["id"], SESSION_LINES))]
    titles = {r["session_id"]: r["title"] for r in con.execute(
        f"SELECT session_id, title FROM episode WHERE session_id IN ({','.join('?' * len(items))})", [c["session_id"] for c in items])}
    lines = [f"対象: {topic['name']}（{topic.get('kind') or '種類不明'}、会話 {topic['sessions']}）", "", "記述（古い順）:"]
    for n, c in enumerate(items, 1):
        lines.append(f"[c{n}] {(c['observed_at'] or '')[:10]} {c['type']}: {mask(c['text'])}（会話: {mask(titles.get(c['session_id']) or '不明')}）")
    lines += ["", "会話（新しい順）:"]
    for n, s in enumerate(sessions, 1):
        lines.append(f"[s{n}] {(s['last_ts'] or '')[:10]} {mask(s['title'] or '')}／{mask(s['one_line'] or '')}")
    text = "\n".join(lines)
    h = hashlib.sha256()
    for part in (generator, topic["key"], text):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return Input(topic, items, sessions, text, h.hexdigest())


def normalize(value: Any, n_claims: int, n_sessions: int) -> dict[str, Any] | None:
    """{close, summary} にそろえる。番号の範囲外や形の崩れた閉じは落とす。summary が無ければ None（やり直す）。"""
    if not isinstance(value, dict) or not isinstance(value.get("summary"), dict):
        return None
    out: list[dict[str, Any]] = []
    for item in value.get("close") or []:
        if not isinstance(item, dict) or item.get("as") not in ACTIONS:
            continue
        ident, by = str(item.get("id") or "").strip(), str(item.get("by") or "").strip()
        if not (ident.startswith("c") and ident[1:].isdigit() and 1 <= int(ident[1:]) <= n_claims):
            continue
        limit = n_claims if by.startswith("c") else n_sessions
        if not (by[:1] in ("c", "s") and by[1:].isdigit() and 1 <= int(by[1:]) <= limit):
            continue
        try:
            conf = max(0.0, min(1.0, float(item.get("confidence"))))
        except (TypeError, ValueError):
            conf = 0.5
        out.append({"id": ident, "as": item["as"], "by": by, "confidence": conf, "reason": str(item.get("reason") or "")[:REASON_MAX]})
    closing = {c["id"] for c in out}
    s = value["summary"]
    what = _cited(s.get("what"), n_claims, closing)
    now = [x for x in (_cited(item, n_claims, closing) for item in (s.get("now") or [])) if x][:SUMMARY_ITEMS]
    return {"close": out, "summary": {"what": what["text"] if what else "", "now": [x["text"] for x in now],
                                      "from": {"what": what["from"] if what else [], "now": [x["from"] for x in now]}}}


def _cited(item: Any, n_claims: int, closing: set[str]) -> dict[str, Any] | None:
    """まとめの 1 文。出典の番号（from）が 1 つ以上あり、どれも範囲内で、閉じる記述でなければ残す。"""
    if not isinstance(item, dict) or not str(item.get("text") or "").strip():
        return None
    ids = [str(x).strip() for x in (item.get("from") or [])]
    ok = ids and all(i.startswith("c") and i[1:].isdigit() and 1 <= int(i[1:]) <= n_claims and i not in closing for i in ids)
    return {"text": str(item["text"]).strip()[:REASON_MAX], "from": ids} if ok else None


def run(con: sqlite3.Connection, backend: Any, cache: episodes.StepCache, names: list[str] | None = None, limit: int | None = None,
        max_seconds: float | None = None, now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        on_done: Callable[[str, dict[str, Any]], None] | None = None) -> Stats:
    """入力が変わった対象を整理する（1 対象 1 回の呼び出し）。max_seconds を過ぎたら新しい呼び出しを始めない。"""
    ensure_schema(con)
    generator = generator_id(backend.model)
    stats = Stats()
    started = time.monotonic()
    todo = targets(con, names)
    for topic in todo[:limit] if limit else todo:
        inp = build_input(con, topic, generator)
        if inp is None:
            continue
        stats.topics += 1
        if cache.get(inp.key) is not None:
            stats.cached += 1
            continue
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            stats.stopped_early = True
            break
        out = None
        for _ in range(2):  # 形が崩れたら 1 回だけやり直す
            stats.calls += 1
            try:
                text, _usage = backend.complete(SYSTEM, inp.text)
            except LLMError:
                break
            try:
                out = normalize(parse_json_lenient(text), len(inp.claims), len(inp.sessions))
            except ValueError:
                out = None
            if out is not None:
                break
        if out is None:
            stats.errors += 1
            continue
        row = {"key": inp.key, "generator": generator, "topic": topic["key"], "name": topic["name"],
               "claims": [c["key"] for c in inp.claims], "sessions": [s["session_id"] for s in inp.sessions],
               "output": out, "created_at": now().isoformat(timespec="seconds")}
        cache.put(row)
        stats.reviewed += 1
        stats.proposed += len(out["close"])
        if on_done:
            on_done(topic["name"], out)
    stats.seconds = round(time.monotonic() - started, 1)
    return stats


def latest_rows(cache: episodes.StepCache, model: str | None = None) -> dict[str, dict[str, Any]]:
    """対象ごとの最新の整理（いまの版のもの）。model を省くと DEFAULT_MODEL。"""
    generator = generator_id(model or DEFAULT_MODEL)
    out: dict[str, dict[str, Any]] = {}
    for row in cache.rows():
        if row.get("generator") == generator and (row["topic"] not in out or row["created_at"] >= out[row["topic"]]["created_at"]):
            out[row["topic"]] = row
    return out


def proposals(con: sqlite3.Connection, cache: episodes.StepCache, model: str | None = None,
              stats: Stats | None = None) -> list[dict[str, Any]]:
    """最新の整理から、検査を通った閉じの案。(閉じる記述, 根拠, 閉じ方, 確信度, 理由, 閉じる時刻, 当てるか)。

    記述が消えた・変わったもの、根拠が閉じる記述より前のもの、閉じられない種類は捨てる（stats.rejected に理由ごとに数える）。
    """
    stats = stats or Stats()
    cs = {r["key"]: dict(r) for r in con.execute(
        "SELECT key, session_id, origin, type, text, observed_at, valid_to, closed_as FROM claim WHERE key IS NOT NULL")}
    last = {r[0]: r[1] for r in con.execute("SELECT session_id, last_ts FROM episode")}

    def reject(reason: str) -> None:
        stats.rejected[reason] = stats.rejected.get(reason, 0) + 1

    out: list[dict[str, Any]] = []
    for row in latest_rows(cache, model).values():
        for item in row["output"]["close"]:
            target = cs.get(row["claims"][int(item["id"][1:]) - 1])
            if target is None:
                reject("claim_gone")
                continue
            if target["type"] not in CLOSABLE or (item["as"] == "resolved" and target["type"] != "open"):
                reject("not_closable")
                continue
            if item["by"].startswith("c"):
                by = cs.get(row["claims"][int(item["by"][1:]) - 1])
                if by is None:
                    reject("evidence_gone")
                    continue
                when, rank, by_text, by_ref = by["observed_at"], ORIGIN_RANK.get(by["origin"], 9), by["text"], by["key"]
            else:
                sid = row["sessions"][int(item["by"][1:]) - 1]
                when, rank, by_text, by_ref = last.get(sid), SESSION_RANK, None, f"session:{sid}"
            if not when or not target["observed_at"] or not when > target["observed_at"]:
                reject("evidence_not_later")
                continue
            apply_it = item["confidence"] >= CLOSE_MIN_CONFIDENCE and rank <= ORIGIN_RANK.get(target["origin"], 9)
            if not apply_it:
                reject("low_confidence_or_authority")
            out.append({"topic": row["name"], "key": target["key"], "type": target["type"], "text": target["text"],
                        "date": (target["observed_at"] or "")[:10], "as": item["as"], "by": by_ref, "by_text": by_text,
                        "by_date": when[:10], "confidence": item["confidence"], "reason": item["reason"], "valid_to": when,
                        "apply": apply_it})
    return out


def apply_cached(con: sqlite3.Connection, cache: episodes.StepCache, model: str | None = None, stats: Stats | None = None) -> Stats:
    """最新の整理を記述に当てる（LLM は使わない）。links.apply が置き換えのあと・訂正の前に呼ぶ。まとめの表も作り直す。

    すでに閉じた記述（置き換え）は触らない。同じ記述を複数の対象の整理が閉じるときは、いちばん早い時刻のもの。
    """
    ensure_schema(con)
    stats = stats or Stats()
    # オーナーが根拠よりあとに「合っている」とした記述は閉じない（訂正は自動の判定より強い。§5.8）
    confirmed: dict[str, str] = {}
    if con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'correction'").fetchone():
        confirmed = {r[0]: r[1] for r in con.execute(
            "SELECT target, max(created_at) FROM correction WHERE action = 'confirmed' GROUP BY target")}
    closes: dict[str, dict[str, Any]] = {}
    for p in proposals(con, cache, model, stats):
        if p["key"] in confirmed and confirmed[p["key"]] >= p["valid_to"]:
            stats.rejected["owner_confirmed"] = stats.rejected.get("owner_confirmed", 0) + 1
            continue
        if p["apply"] and (p["key"] not in closes or p["valid_to"] < closes[p["key"]]["valid_to"]):
            closes[p["key"]] = p
    for key, p in closes.items():
        cur = con.execute("UPDATE claim SET valid_to = ?, closed_by = ?, closed_as = ? WHERE key = ? AND valid_to IS NULL",
                          (p["valid_to"], p["by"], f"review_{p['as']}", key))
        stats.closed += cur.rowcount
    con.execute("DELETE FROM topic_review")
    for topic_key, row in latest_rows(cache, model).items():
        s = row["output"]["summary"]
        con.execute("INSERT INTO topic_review VALUES (?, ?, ?, ?, ?, ?)",
                    (topic_key, row["name"], row["generator"], s["what"], json.dumps(s["now"], ensure_ascii=False), row["created_at"]))
    return stats


def summary_for(con: sqlite3.Connection, topic_key: str) -> dict[str, Any] | None:
    """対象のまとめ（ENABLED のときだけ）。"""
    if not ENABLED:
        return None
    ensure_schema(con)
    r = con.execute("SELECT * FROM topic_review WHERE topic_key = ?", (topic_key,)).fetchone()
    return {"what": r["what"], "now": json.loads(r["now"]), "created_at": r["created_at"]} if r else None
