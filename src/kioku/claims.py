"""記述（claim、docs/design.md §5.6、段階 R3）。

会話の要約・ノート・事実から、1 件 1 文の記述（決定・状態・未解決・分かったこと・出来事など）を作る。置き換え（段階 R4）の材料になる。

- 要約から（extracted）：会話の要約（R1、会話の最後の状態）の項目を 1 件ずつ記述にする（決めたこと → decision、分かったこと → learned、
  未解決 → open、やったこと → event）。出典の発話は、項目と発話の文字の 2 字組の重なりで探す（LLM は使わない）。
  会話の原文から LLM で直接取り出す方式（claim-v1〜v3）は、判定役の評価で有用 51〜54%・根拠にならない引用 最大 13% で基準に届かなかった
- 明示（explicit）：決定・メモのノートの箇条と、`kioku_kg_add` の事実、オーナーの訂正の正しい文（corrections.py）。意図して書かれたものなので LLM を通さない
- 取り込み（imported）：claude.ai のメモリの要約。権限は最も低い
- mempalace の KG は使わない（kioku は mempalace から独立。§4.2）

LLM を使わないので、索引の `claim`・`claim_topic` は要約の表と正本から毎回作り直す（`kioku claims`・`kioku rebuild`）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from . import digest, episodes, topics
from .mask import mask
from .transcript import normalize, text_turns

# 作り方の版（要約の生成器の版と合わせて記録する）
# v5: 決定の出典はオーナーの発話から先に探す
GENERATOR = "claim-v5"
TYPES = ("decision", "state", "constraint", "preference", "open", "learned", "event")
ORIGINS = ("explicit", "extracted", "imported")  # 権限の高い順
# 要約の欄 → 記述の種類
SECTION_TYPES = {"decisions": "decision", "learned": "learned", "open": "open", "done": "event"}
NOTE_TYPES = {"decision": "decision", "memo": "state"}
NOTE_CLAIM_MAX = 400  # ノートの箇条（下の箇条を含む）を 1 件にしたときの上限
MEMORY_PREFIX = "claude-memory-"  # claude.ai のメモリの会話（adapters/claude_ai.py の MEMORY_SESSION_PREFIX）
# 出典の発話：項目の 2 字組のうち、発話に含まれる割合がこれ以上の、いちばん高い発話。届かなければ出典の発話なし（会話だけ）
SOURCE_OVERLAP_MIN = 0.35
SNIPPET_CHARS = 120  # 出典の発話から、項目にいちばん重なるところを抜き出す長さ

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS claim(
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, origin TEXT NOT NULL, type TEXT NOT NULL, text TEXT NOT NULL,
    quote TEXT, turn_id INTEGER, seq INTEGER, speaker TEXT, observed_at TEXT, names TEXT NOT NULL, generator TEXT NOT NULL,
    key TEXT, valid_to TEXT, closed_by TEXT, closed_as TEXT, flags TEXT,  -- key は中身のハッシュ。valid_to 以下は置き換え（links.apply）が書く
    confirmed_at TEXT  -- オーナーが「合っている」「済んだ」と確かめた時刻（corrections.apply が書く）
);
CREATE INDEX IF NOT EXISTS claim_session ON claim(session_id);
CREATE INDEX IF NOT EXISTS claim_observed ON claim(observed_at);
CREATE TABLE IF NOT EXISTS claim_topic(claim_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, PRIMARY KEY(claim_id, topic_id));
CREATE INDEX IF NOT EXISTS claim_topic_topic ON claim_topic(topic_id);
"""


# 後から足した列（古い索引にも足す。派生の表なので値は作り直しで埋まる）
_ADDED_COLUMNS = ("key TEXT", "valid_to TEXT", "closed_by TEXT", "closed_as TEXT", "flags TEXT", "confirmed_at TEXT")


def ensure_schema(con: sqlite3.Connection) -> None:
    topics.ensure_schema(con)
    con.executescript(SCHEMA_SQL)
    ensure_columns(con)
    con.execute("CREATE INDEX IF NOT EXISTS claim_key ON claim(key)")


def ensure_columns(con: sqlite3.Connection) -> None:
    """後から足した列を、既にある claim 表に足す（表が無ければ何もしない）。
    夜の処理より先に、読み出し（日ごとのまとめ）や訂正の受け口が新しい列を使うときに呼ぶ。"""
    have = {r[1] for r in con.execute("PRAGMA table_info(claim)")}
    if not have:
        return
    for col in _ADDED_COLUMNS:
        if col.split()[0] not in have:
            con.execute(f"ALTER TABLE claim ADD COLUMN {col}")


def claim_key(session_id: str, kind: str, text: str) -> str:
    """記述の変わらない鍵（会話・種類・文のハッシュ）。表を作り直しても同じになり、置き換えの判定をこれで結ぶ。"""
    h = hashlib.sha256()
    for part in (session_id, kind, text):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:32]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def bigrams(text: str) -> set[str]:
    t = normalize(text)
    return {t[i:i + 2] for i in range(len(t) - 1)}


# オーナーの意思を表す種類。出典はオーナーの発話から先に探す（長いアシスタントの発話は語が多く、重なりで選ばれやすい）
OWNER_TYPES = ("decision", "constraint", "preference")
OWNER_ROLES = ("user", "text")


def source_for(kind: str, item: str, turns: list[tuple[sqlite3.Row, set[str]]]) -> tuple[sqlite3.Row | None, float]:
    if kind in OWNER_TYPES:
        t, score = best_source(item, [x for x in turns if x[0]["role"] in OWNER_ROLES])
        if t is not None:
            return t, score
    return best_source(item, turns)


def best_source(item: str, turns: list[tuple[sqlite3.Row, set[str]]]) -> tuple[sqlite3.Row | None, float]:
    """項目にいちばん重なる発話（2 字組の重なりの割合）。同じ割合なら後の発話（最後の状態に近い方）。"""
    grams = bigrams(item)
    if not grams:
        return None, 0.0
    best, score = None, 0.0
    for t, tg in turns:
        s = len(grams & tg) / len(grams)
        if s >= score:
            best, score = t, s
    return (best, score) if score >= SOURCE_OVERLAP_MIN else (None, score)


def snippet(item: str, text: str, width: int = SNIPPET_CHARS) -> str:
    """出典の発話から、項目の 2 字組をいちばん多く含む幅 width の部分。"""
    grams = bigrams(item)
    if len(text) <= width:
        return text
    best, best_n = 0, -1
    step = max(1, width // 4)
    for i in range(0, len(text) - width + 1, step):
        n = len(grams & bigrams(text[i:i + width]))
        if n > best_n:
            best, best_n = i, n
    return text[best:best + width]


def topic_names_in(text: str, candidates: list[tuple[str, list[str]]]) -> list[str]:
    """会話に付いた対象のうち、名前（どれかの書き方）が文に出てくるもの。"""
    key = topics.name_key(text)
    return [name for name, surfaces in candidates if any(len(k) >= 2 and k in key for k in (topics.name_key(x) for x in surfaces))]


@dataclass
class Stats:
    built: int = 0
    from_summaries: int = 0
    explicit: int = 0
    without_source_turn: int = 0
    dropped_no_quote: int = 0
    dropped_not_owner: int = 0


# ---- 表の作り直し（LLM を使わない） ----

def _note_items(body: str) -> list[str]:
    """ノートの本文の上の階層の箇条を 1 件ずつに（下の箇条は同じ件に含める）。"""
    items: list[list[str]] = []
    for line in body.splitlines():
        if re.match(r"^[-*] ", line):
            items.append([line[2:].strip()])
        elif re.match(r"^\s+[-*] ", line) and items:
            items[-1].append(line.strip()[2:].strip())
    return [_clip("。".join(x.rstrip("。") for x in parts if x) + "。", NOTE_CLAIM_MAX) for parts in items if parts and parts[0]]


def _explicit(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """決定・メモのノート（置き換えられたものを除く）と、mempalace 以外の事実から作る明示の記述。"""
    out: list[dict[str, Any]] = []
    rows = con.execute(
        "SELECT n.id, n.kind, n.tags, n.created_at, s.title, s.project, (SELECT id FROM turn WHERE session_id = n.id ORDER BY seq LIMIT 1) AS turn_id,"
        " (SELECT text FROM turn WHERE session_id = n.id ORDER BY seq LIMIT 1) AS text FROM note n JOIN session s ON s.id = n.id"
        f" WHERE n.kind IN ({','.join('?' * len(NOTE_TYPES))}) AND NOT EXISTS (SELECT 1 FROM note x WHERE x.supersedes = n.id)"
        " ORDER BY n.created_at, n.id", tuple(NOTE_TYPES)).fetchall()
    for r in rows:
        body = (r["text"] or "").split("\n", 1)[-1]
        names = [t for t in (r["tags"] or "").split(",") if t]
        for item in _note_items(body) or [r["title"] or ""]:
            if item:
                out.append({"session_id": r["id"], "origin": "explicit", "type": NOTE_TYPES[r["kind"]], "text": item, "quote": None,
                            "turn_id": r["turn_id"], "seq": 0, "speaker": "note", "observed_at": r["created_at"], "names": names,
                            "generator": "note"})
    for f in con.execute("SELECT * FROM fact WHERE origin != 'mempalace' AND status = 'active' ORDER BY id"):
        out.append({"session_id": f["source_session"] or f"fact-{f['id']}", "origin": "explicit", "type": "state",
                    "text": f"{f['subject']} {f['predicate']} {f['object']}", "quote": f["quote"], "turn_id": None, "seq": None,
                    "speaker": "kg_add", "observed_at": f["valid_from"] or f["recorded_at"], "names": [f["subject"]], "generator": "kg_add"})
    from . import corrections  # 循環を避けて、ここで読む

    out.extend(corrections.explicit_claims(con))  # オーナーの訂正の正しい文（§5.8）
    return out


def _from_summaries(con: sqlite3.Connection, stats: Stats, digest_cache: episodes.StepCache | None = None) -> list[dict[str, Any]]:
    """要約の項目を記述にする。出典の発話は文字の重なりで探す。Claude（digest）の会話は、その記述を使う。"""
    out: list[dict[str, Any]] = []
    keys = dict(con.execute("SELECT session_id, input_key FROM episode"))
    sessions = [r[0] for r in con.execute("SELECT session_id FROM episode ORDER BY last_ts, session_id")]
    eps = {sid: e | {"input_key": keys[sid]} for sid, e in episodes.for_sessions(con, sessions).items()}
    for sid in sessions:
        e = eps[sid]
        turns = [(t, bigrams(mask(t["text"] or ""))) for t in text_turns(con, sid)]
        cands = [(r["name"], [x[0] for x in con.execute("SELECT surface FROM topic_name WHERE topic_id = ?", (r["id"],))])
                 for r in con.execute("SELECT t.id, t.name FROM episode_topic et JOIN topic t ON t.id = et.topic_id WHERE et.session_id = ?"
                                      " ORDER BY t.sessions DESC, t.name", (sid,))]
        generator = f"{GENERATOR}/{e['generator']}"
        if digest.is_digest(e["generator"]):
            # Claude（digest）で作った会話は、会話を丸ごと読んで返した記述を使う（引用を原文で照らす）
            row = digest_cache.row(e["input_key"]) if digest_cache is not None else None
            if row is not None:
                out += _from_digest(sid, e, row, [t for t, _ in turns], cands, generator, stats)
                continue
        for section, kind in SECTION_TYPES.items():
            for item in e.get(section) or []:
                t, _ = source_for(kind, item, turns)
                if t is None:
                    stats.without_source_turn += 1
                # 未解決は会話の終わりの時点の状態。ほかは出典の発話の時刻（無ければ会話の終わり）
                observed = e["last_ts"] if kind == "open" or t is None else t["ts"]
                out.append({"session_id": sid, "origin": "imported" if sid.startswith(MEMORY_PREFIX) else "extracted", "type": kind,
                            "text": item, "quote": episodes.scrub(snippet(item, mask(t["text"] or ""))) if t else None,
                            "turn_id": t["id"] if t else None, "seq": t["seq"] if t else None, "speaker": t["role"] if t else None,
                            "observed_at": observed, "names": topic_names_in(item, cands), "generator": generator})
    stats.from_summaries = len(out)
    return out


_MARKUP = re.compile(r"[*`|#>_~]")
_ELLIPSIS = re.compile(r"…+|\.{3,}")


def _plain(text: str) -> str:
    return normalize(_MARKUP.sub("", text))


def quote_in(quote: str | None, text: str) -> bool:
    """引用が本文にあるか。空白・全半角・Markdown の記号の差は無視し、「…」で省いた引用は断片が順にあればよい。"""
    body = _plain(text)
    segments = [x for x in (_plain(seg).strip("「」\"'") for seg in _ELLIPSIS.split(quote or "")) if x]
    if not segments or len(segments[0]) < 2:
        return False
    pos = 0
    for seg in segments:
        found = body.find(seg, pos)
        if found < 0:
            return False
        pos = found + len(seg)
    return True


def _from_digest(sid: str, e: dict[str, Any], row: dict[str, Any], turns: list[sqlite3.Row], cands: list[tuple[str, list[str]]],
                 generator: str, stats: Stats) -> list[dict[str, Any]]:
    """Claude が返した記述を、引用のある発話に結ぶ。引用が原文に無いもの、オーナーの受け入れの発話を指さない決定は捨てる。"""
    by_seq = {t["seq"]: t for t in turns}
    out: list[dict[str, Any]] = []
    for c in row["output"].get("claims") or []:
        ordered = sorted(turns, key=lambda t: (t["seq"] != c.get("seq"), t["seq"]))
        t = next((x for x in ordered if quote_in(c.get("quote"), mask(x["text"] or ""))), None)
        if t is None:
            stats.dropped_no_quote += 1
            continue
        owner = by_seq.get(c.get("owner_seq")) if c.get("owner_seq") is not None else None
        if c["type"] in OWNER_TYPES and c.get("owner_seq") is not None and (owner is None or owner["role"] not in OWNER_ROLES):
            stats.dropped_not_owner += 1
            continue
        observed = e["last_ts"] if c["type"] == "open" else (owner or t)["ts"]
        # claude.ai のメモリと、mempalace から移した日誌（エージェントが書いたもの。§5.9）は権限が最低の「取り込み」
        imported = sid.startswith(MEMORY_PREFIX) or digest.is_diary_generator(e["generator"])
        out.append({"session_id": sid, "origin": "imported" if imported else "extracted", "type": c["type"],
                    "text": episodes.scrub(c["text"]), "quote": episodes.scrub(c.get("quote") or ""), "turn_id": t["id"], "seq": t["seq"],
                    "speaker": t["role"], "observed_at": observed,
                    "names": list(dict.fromkeys(topic_names_in(c["text"], cands) + list(c.get("topics") or []))), "generator": generator})
    return out


def _topic_ids(con: sqlite3.Connection, names: list[str]) -> list[int]:
    ids: list[int] = []
    for n in names:
        t = topics.find(con, n)
        if t and t["id"] not in ids:
            ids.append(t["id"])
    return ids


def relink(con: sqlite3.Connection) -> int:
    """記述と対象のつながりを、いまの対象の表で付け直す（対象の表を作り直すと番号が変わるため）。"""
    ensure_schema(con)
    con.execute("DELETE FROM claim_topic")
    n = 0
    for cid, names in con.execute("SELECT id, names FROM claim").fetchall():
        ids = _topic_ids(con, json.loads(names or "[]"))
        con.executemany("INSERT OR IGNORE INTO claim_topic VALUES (?, ?)", [(cid, t) for t in ids])
        n += len(ids)
    con.commit()
    return n


def build(con: sqlite3.Connection, stats: Stats | None = None, digest_cache: episodes.StepCache | None = None) -> int:
    """要約の表・ノート・事実から記述の表を作り直す（LLM は使わない）。記述の数を返す。要約と対象の表の後に呼ぶ。"""
    ensure_schema(con)
    stats = stats or Stats()
    explicit = _explicit(con)
    stats.explicit = len(explicit)
    rows = explicit + _from_summaries(con, stats, digest_cache)
    con.execute("DELETE FROM claim_topic")
    con.execute("DELETE FROM claim")
    for c in rows:
        cur = con.execute(
            "INSERT INTO claim(session_id, origin, type, text, quote, turn_id, seq, speaker, observed_at, names, generator, key)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (c["session_id"], c["origin"], c["type"], c["text"], c["quote"], c["turn_id"], c["seq"], c["speaker"], c["observed_at"],
             json.dumps(c["names"], ensure_ascii=False), c["generator"], claim_key(c["session_id"], c["type"], c["text"])))
        con.executemany("INSERT OR IGNORE INTO claim_topic VALUES (?, ?)", [(cur.lastrowid, t) for t in _topic_ids(con, c["names"])])
    con.commit()
    stats.built = len(rows)
    return len(rows)


# ---- 読み出し ----

def _row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["names"] = json.loads(d["names"] or "[]")
    d["flags"] = json.loads(d.get("flags") or "[]")
    d["notes"] = flag_labels(d["flags"])
    return d


def for_session(con: sqlite3.Connection, session_id: str) -> list[dict[str, Any]]:
    ensure_schema(con)
    return [_row(r) for r in con.execute("SELECT * FROM claim WHERE session_id = ? ORDER BY seq, id", (session_id,))]


def for_topic(con: sqlite3.Connection, topic_id: int, limit: int = 200) -> list[dict[str, Any]]:
    """対象の記述（新しい順）。"""
    ensure_schema(con)
    return [_row(r) for r in con.execute(
        "SELECT c.*, (SELECT n.text FROM claim n WHERE n.key = c.closed_by LIMIT 1) AS closed_by_text"
        " FROM claim_topic ct JOIN claim c ON c.id = ct.claim_id WHERE ct.topic_id = ? ORDER BY c.observed_at DESC, c.id DESC LIMIT ?",
        (topic_id, limit))]


def flag_labels(flags: list[str]) -> list[str]:
    """記述の注記（links.apply が付ける）を、使うときに出す言葉にする。"""
    out = []
    if any(f.startswith("conflict:") for f in flags):
        out.append("食い違いの可能性")
    if any(f.startswith(("maybe_update:", "maybe_resolve:")) for f in flags):
        out.append("置き換えの可能性")
    return out


def counts(con: sqlite3.Connection) -> dict[str, Any]:
    ensure_schema(con)
    return {"claims": con.execute("SELECT COUNT(*) FROM claim").fetchone()[0],
            "by_origin": dict(con.execute("SELECT origin, COUNT(*) FROM claim GROUP BY 1").fetchall()),
            "by_type": dict(con.execute("SELECT type, COUNT(*) FROM claim GROUP BY 1").fetchall()),
            "with_topic": con.execute("SELECT COUNT(DISTINCT claim_id) FROM claim_topic").fetchone()[0]}
