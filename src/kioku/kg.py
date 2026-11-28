"""KG（docs/design.md §5.4）。事実は消さず、有効期間と出典を持つ。entity の別名を解決して引く。

書き込みの正本は追記ログ（kgevents.py）。事実の追加・終了（close）・誤りの取り消し（retract）・置き換え
（supersede）はどれも事件を追記し、表（entity / fact）へ反映する。表は事件の再生で作り直せる。
書かれた値（*_raw）と、書き込み要求そのもの（事件の raw）は加工せずに残す。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from .kgevents import EventLog
from .mask import mask

CANDIDATE_LIMIT = 5
FACT_LIMIT = 200
DIRECTIONS = ("both", "out", "in")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?$")
ACTOR_MAX = 64
APPLIED_KEY = "kg_applied"
IMPORT_ACTOR = "import:mempalace"


class KgError(ValueError):
    """書き込みを受け付けない理由。{"error": ..., ...} の形で返せる。"""

    def __init__(self, error: str, **detail) -> None:
        super().__init__(error)
        self.error, self.detail = error, detail

    def as_dict(self) -> dict:
        return {"error": self.error, **self.detail}


def kg_entity_id(name: str) -> str:
    """mempalace の KG と同じ規則で名前から entity ID を作る。"""
    return name.lower().replace(" ", "_").replace("'", "")


def normalize_predicate(predicate: str) -> str:
    return predicate.strip().lower().replace(" ", "_")


# ------------------------------------------------------------------ 事件の反映（表は派生物）


def _meta(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def reset_kg(con: sqlite3.Connection) -> None:
    """表を空にして、ログを最初から再生できる状態にする。"""
    con.execute("DELETE FROM fact")
    con.execute("DELETE FROM entity")
    _set_meta(con, APPLIED_KEY, "0")


def _upsert_entity(con: sqlite3.Connection, e: dict) -> None:
    con.execute("INSERT OR IGNORE INTO entity(id, name, type, pending, origin) VALUES (?,?,?,?,?)",
                (e["id"], e["name"], e.get("type"), int(e.get("pending", 0)), e.get("origin")))


FACT_COLUMNS = (
    "id", "subject", "predicate", "object", "valid_from", "valid_to", "recorded_at", "confidence", "source_session",
    "source_ref", "source_file", "quote", "origin", "actor", "event_id", "subject_raw", "predicate_raw", "object_raw",
    "supersedes",
)


def _apply_assert(con: sqlite3.Connection, ev: dict, p: dict) -> None:
    for e in p.get("entities", []):
        _upsert_entity(con, e)
    src = p.get("source") or {}
    values = {
        **{k: p.get(k) for k in FACT_COLUMNS},
        "source_session": src.get("session_id"), "source_ref": src.get("ref"), "source_file": src.get("file"),
        "quote": src.get("quote"), "recorded_at": p.get("recorded_at") or ev["ts"],
        "origin": p.get("origin") or "write", "actor": ev["actor"], "event_id": ev["id"],
    }
    # 同じ ID が既にあれば何もしない（取り消した事実を再び主張するときは、書く側が別の ID を付ける）
    con.execute(f"INSERT OR IGNORE INTO fact({','.join(FACT_COLUMNS)}) VALUES ({','.join('?' * len(FACT_COLUMNS))})",
                [values[k] for k in FACT_COLUMNS])


def apply_event(con: sqlite3.Connection, ev: dict) -> None:
    t, p = ev["type"], ev["payload"]
    if t == "entity":
        _upsert_entity(con, p)
    elif t == "assert":
        _apply_assert(con, ev, p)
    elif t == "close":
        con.execute("UPDATE fact SET valid_to = ?, close_reason = ? WHERE id = ?", (p["valid_to"], p.get("reason"), p["fact_id"]))
    elif t == "retract":
        con.execute("UPDATE fact SET status = 'retracted', status_reason = ? WHERE id = ?", (p["reason"], p["fact_id"]))
    elif t == "supersede":
        con.execute("UPDATE fact SET valid_to = ?, close_reason = ?, superseded_by = ? WHERE id = ?",
                    (p["old_valid_to"], p.get("reason") or "superseded", p["new"]["id"], p["old"]))
        _apply_assert(con, ev, p["new"])


def apply_pending(con: sqlite3.Connection, log: EventLog, allow_reset: bool = False) -> int:
    """ログのうち、まだ表に反映していない事件を反映する（クラッシュからの復旧も兼ねる）。反映した件数を返す。

    ログを使い始める前の表（古い版が取り込みから作ったもの）は、ログから作り直す必要がある。
    ログが空のまま表だけがあるときは、勝手に消さずに断る（allow_reset は取り込みだけが立てる）。
    """
    applied = _meta(con, APPLIED_KEY)
    if applied is None:
        if not allow_reset and log.count() == 0 and con.execute("SELECT 1 FROM fact LIMIT 1").fetchone():
            raise KgError("kg-not-bootstrapped", hint="先に `kioku ingest mempalace` を実行して、KG をログに移す")
        reset_kg(con)
        applied = "0"
    index = int(applied)
    done = 0
    for index, ev in log.read(index):
        if ev is not None:
            apply_event(con, ev)
        done += 1
    if done:
        _set_meta(con, APPLIED_KEY, str(index + 1))
    return done


def _commit_event(con: sqlite3.Connection, log: EventLog, type_: str, actor: str, payload: dict, raw: dict | None) -> dict:
    ev = log.append(type_, actor, payload, raw)
    apply_event(con, ev)
    _set_meta(con, APPLIED_KEY, str(log.count()))
    con.commit()
    return ev


# ------------------------------------------------------------------ 取り込み（mempalace のスナップショット）


def import_snapshot(con: sqlite3.Connection, log: EventLog, data: dict) -> dict:
    """mempalace の KG のスナップショットとの差を、事件として追記する。既にある事実には触れない。

    新しい entity と事実は assert / entity、スナップショットで終了済みになった事実は close。
    スナップショットから消えた事実は、そのまま残す。
    """
    counts = {"entities": 0, "facts": 0, "closed": 0}
    with log.lock():
        apply_pending(con, log, allow_reset=True)
        known = {r[0] for r in con.execute("SELECT id FROM entity")}
        for e in data["entities"]:
            if e["id"] not in known:
                _commit_event(con, log, "entity", IMPORT_ACTOR, {**e, "pending": 0, "origin": "mempalace"}, e)
                counts["entities"] += 1
        have = {r["id"]: r for r in con.execute("SELECT id, valid_to FROM fact")}
        names = {e["id"]: e["name"] for e in data["entities"]}
        for f in data["facts"]:
            cur = have.get(f["id"])
            if cur is None:
                payload = {
                    "id": f["id"], "subject": f["subject"], "predicate": f["predicate"], "object": f["object"],
                    "valid_from": f["valid_from"], "valid_to": f["valid_to"], "confidence": f["confidence"],
                    "recorded_at": f["recorded_at"], "origin": "mempalace",
                    "subject_raw": names.get(f["subject"], f["subject"]), "predicate_raw": f["predicate"],
                    "object_raw": names.get(f["object"], f["object"]),
                    "source": {"session_id": f["source_session"], "ref": f["source_ref"], "file": f["source_file"]},
                }
                _commit_event(con, log, "assert", IMPORT_ACTOR, payload, f)
                counts["facts"] += 1
            elif f["valid_to"] and not cur["valid_to"]:
                _commit_event(con, log, "close", IMPORT_ACTOR,
                              {"fact_id": f["id"], "valid_to": f["valid_to"], "reason": "mempalace で無効化された"}, f)
                counts["closed"] += 1
    return counts


def import_aliases(con: sqlite3.Connection, dicts: list[dict]) -> int:
    """entity 辞書の別名で entity_alias と predicate_alias を置き換える（辞書は保管庫に原本がある）。"""
    con.execute("DELETE FROM entity_alias")
    con.execute("DELETE FROM predicate_alias")
    rows, preds = [], []
    for d in dicts:
        for e in d["entities"]:
            eid = kg_entity_id(e["canonical"])
            rows += [(eid, a, e["canonical"]) for a in [e["canonical"], *e["aliases"]]]
        for pr in d.get("predicates", []):
            preds += [(normalize_predicate(a), pr["canonical"]) for a in pr["aliases"]]
    con.executemany("INSERT INTO entity_alias(entity_id, alias, canonical) VALUES (?,?,?)", rows)
    con.executemany("INSERT INTO predicate_alias(alias, canonical) VALUES (?,?)", preds)
    return len(rows)


# ------------------------------------------------------------------ 名前の解決


def resolve(con: sqlite3.Connection, name: str) -> tuple[list[sqlite3.Row], bool]:
    """名前から entity を探す。(候補, 完全一致か)。

    ID・名前・別名の完全一致（大文字小文字を無視）を先に探し、無ければ部分一致の候補を返す。
    """
    key = name.strip().lower()
    if not key:
        return [], False
    exact = con.execute(
        "SELECT DISTINCT e.* FROM entity e LEFT JOIN entity_alias a ON a.entity_id = e.id"
        " WHERE e.id = ? OR lower(e.name) = ? OR lower(a.alias) = ?", (kg_entity_id(key), key, key)).fetchall()
    if exact:
        return exact, True
    partial = con.execute(
        "SELECT DISTINCT e.* FROM entity e LEFT JOIN entity_alias a ON a.entity_id = e.id"
        " WHERE instr(lower(e.name), ?) > 0 OR instr(lower(a.alias), ?) > 0"
        " ORDER BY length(e.name) LIMIT ?", (key, key, CANDIDATE_LIMIT)).fetchall()
    return partial, False


def _entity_for_write(con: sqlite3.Connection, name: str, created: list[dict], similar: dict) -> str:
    """書き込む名前を entity の ID にする。曖昧なら断る。無ければ「保留」の entity として作る。

    部分一致は採用しない（「Mac mini」を勝手に別の機種に結びつけない）。似た名前は結果で知らせる。
    """
    name = name.strip()
    if not name:
        raise KgError("empty-name")
    found, exact = resolve(con, name)
    if exact and len(found) == 1:
        return found[0]["id"]
    if exact:
        raise KgError("ambiguous", name=name, candidates=[{"id": e["id"], "name": mask(e["name"])} for e in found])
    eid = kg_entity_id(name)
    if all(c["id"] != eid for c in created):
        created.append({"id": eid, "name": name, "type": None, "pending": 1, "origin": "write"})
    if found:
        similar[name] = [{"id": e["id"], "name": mask(e["name"])} for e in found]
    return eid


def _canonical_predicate(con: sqlite3.Connection, predicate: str) -> tuple[str, bool]:
    """(正規化した述語, 初めて見る述語か)。別名は辞書の正準述語に寄せる。"""
    p = normalize_predicate(predicate)
    if not p:
        raise KgError("empty-predicate")
    row = con.execute("SELECT canonical FROM predicate_alias WHERE alias = ? COLLATE NOCASE", (p,)).fetchone()
    if row:
        p = row[0]
    known = con.execute("SELECT 1 FROM fact WHERE predicate = ? LIMIT 1", (p,)).fetchone() is not None or con.execute(
        "SELECT 1 FROM predicate_alias WHERE canonical = ? LIMIT 1", (p,)).fetchone() is not None
    return p, not known


# ------------------------------------------------------------------ 書き込み（事件を追記する）


def _check_date(value: str | None, field: str) -> str | None:
    if value is None or value == "":
        return None
    if not DATE_RE.match(value):
        raise KgError("bad-date", field=field, value=value, hint="YYYY-MM-DD（時刻付きも可）")
    return value


def _today() -> str:
    return date.today().isoformat()


def _day_before(value: str) -> str:
    try:
        return (datetime.fromisoformat(value[:10]).date() - timedelta(days=1)).isoformat()
    except ValueError:
        return value


def _actor(actor: str | None) -> str:
    return (actor or "agent").strip()[:ACTOR_MAX] or "agent"


def _fact_id(subject: str, predicate: str, object_: str, valid_from: str | None) -> str:
    import hashlib

    return "k_" + hashlib.sha256("\x1f".join((subject, predicate, object_, valid_from or "")).encode()).hexdigest()[:16]


def _next_generation(con: sqlite3.Connection, fact_id: str) -> str:
    base = re.sub(r"_r\d+$", "", fact_id)
    n = con.execute("SELECT count(*) FROM fact WHERE id = ? OR id GLOB ?", (base, f"{base}_r[0-9]*")).fetchone()[0]
    return f"{base}_r{n}"


def _assert_payload(
    con: sqlite3.Connection, subject: str, predicate: str, object_: str, valid_from: str | None, valid_to: str | None,
    confidence: float | None, session_id: str | None, ref: str | None, quote: str | None,
) -> tuple[dict, dict]:
    """(assert の payload, 結果に添える注意)。値は書かれたまま *_raw に残し、正規化後の値を本体にする。"""
    created: list[dict] = []
    similar: dict = {}
    sid = _entity_for_write(con, subject, created, similar)
    oid = _entity_for_write(con, object_, created, similar)
    pred, new_pred = _canonical_predicate(con, predicate)
    valid_from, valid_to = _check_date(valid_from, "valid_from"), _check_date(valid_to, "valid_to")
    payload = {
        "id": _fact_id(sid, pred, oid, valid_from), "subject": sid, "predicate": pred, "object": oid,
        "valid_from": valid_from, "valid_to": valid_to, "confidence": confidence, "origin": "write",
        "subject_raw": subject, "predicate_raw": predicate, "object_raw": object_,
        "source": {"session_id": session_id, "ref": ref, "quote": quote},
        "entities": created,
    }
    notes = {}
    if created:
        notes["created_entities"] = [{"id": e["id"], "name": mask(e["name"])} for e in created]
    if similar:
        notes["similar_entities"] = similar
    if new_pred:
        notes["new_predicate"] = pred
    if not session_id:
        notes["source"] = "none"
    return payload, notes


def add_fact(
    con: sqlite3.Connection, log: EventLog, subject: str, predicate: str, object_: str, valid_from: str | None = None,
    valid_to: str | None = None, confidence: float | None = None, session_id: str | None = None, ref: str | None = None,
    quote: str | None = None, actor: str | None = None,
) -> dict:
    """事実を追加する。同じ（主語・述語・目的語）が有効なまま既にあれば何も書かない。出典が無くても受け付ける。"""
    raw = {"subject": subject, "predicate": predicate, "object": object_, "valid_from": valid_from, "valid_to": valid_to,
           "confidence": confidence, "session_id": session_id, "ref": ref, "quote": quote}
    try:
        with log.lock():
            apply_pending(con, log)
            payload, notes = _assert_payload(con, subject, predicate, object_, valid_from, valid_to, confidence, session_id, ref, quote)
            same = con.execute("SELECT id, status FROM fact WHERE id = ?", (payload["id"],)).fetchone()
            if same and same["status"] == "active":
                return {"fact_id": same["id"], "duplicate": True}
            if same:
                # 取り消した事実を再び主張する。取り消した行（理由つき）は残し、別の ID の新しい行にする
                payload["id"] = _next_generation(con, payload["id"])
            # 有効なまま同じ三つ組が既にあれば、開始日が違っても重複とみなす（終了済みの事実を足すときは除く）
            dup = None if payload["valid_to"] else con.execute(
                "SELECT id FROM fact WHERE subject = ? AND predicate = ? AND object = ? AND status = 'active'"
                " AND valid_to IS NULL", (payload["subject"], payload["predicate"], payload["object"])).fetchone()
            if dup:
                return {"fact_id": dup["id"], "duplicate": True}
            ev = _commit_event(con, log, "assert", _actor(actor), payload, raw)
            return {"fact_id": payload["id"], "duplicate": False, "event_id": ev["id"], **notes}
    except KgError as exc:
        return exc.as_dict()


def _find_fact(con: sqlite3.Connection, fact_id: str | None, subject: str | None, predicate: str | None,
                    object_: str | None) -> sqlite3.Row:
    if fact_id:
        row = con.execute("SELECT * FROM fact WHERE id = ?", (fact_id,)).fetchone()
        if row is None:
            raise KgError("fact-not-found", fact_id=fact_id)
        return row
    if not (subject and predicate and object_):
        raise KgError("need-fact", hint="fact_id か、subject・predicate・object の 3 つを指定する")
    sid = _resolve_exact(con, subject)
    oid = _resolve_exact(con, object_)
    pred, _ = _canonical_predicate(con, predicate)
    rows = con.execute("SELECT * FROM fact WHERE subject = ? AND predicate = ? AND object = ? AND status = 'active'"
                       " AND valid_to IS NULL", (sid, pred, oid)).fetchall()
    if not rows:
        raise KgError("fact-not-found", subject=subject, predicate=predicate, object=object_)
    if len(rows) > 1:
        raise KgError("ambiguous", fact_ids=[r["id"] for r in rows])
    return rows[0]


def _resolve_exact(con: sqlite3.Connection, name: str) -> str:
    found, exact = resolve(con, name)
    if not found or not exact:
        raise KgError("entity-not-found", entity=name)
    if len(found) > 1:
        raise KgError("ambiguous", name=name, candidates=[{"id": e["id"], "name": mask(e["name"])} for e in found])
    return found[0]["id"]


def close_fact(
    con: sqlite3.Connection, log: EventLog, fact_id: str | None = None, subject: str | None = None,
    predicate: str | None = None, object_: str | None = None, valid_to: str | None = None, reason: str | None = None,
    actor: str | None = None,
) -> dict:
    """事実を終了にする（いつまで有効だったかを閉じる。誤りの取り消しは retract）。"""
    raw = {"fact_id": fact_id, "subject": subject, "predicate": predicate, "object": object_, "valid_to": valid_to, "reason": reason}
    try:
        with log.lock():
            apply_pending(con, log)
            fact = _find_fact(con, fact_id, subject, predicate, object_)
            if fact["status"] == "retracted":
                raise KgError("already-retracted", fact_id=fact["id"])
            if fact["valid_to"]:
                raise KgError("already-closed", fact_id=fact["id"], valid_to=fact["valid_to"])
            valid_to = _check_date(valid_to, "valid_to") or _today()
            ev = _commit_event(con, log, "close", _actor(actor), {"fact_id": fact["id"], "valid_to": valid_to, "reason": reason}, raw)
            return {"fact_id": fact["id"], "valid_to": valid_to, "event_id": ev["id"]}
    except KgError as exc:
        return exc.as_dict()


def retract_fact(con: sqlite3.Connection, log: EventLog, fact_id: str, reason: str, actor: str | None = None) -> dict:
    """事実を誤りとして取り消す。消さずに残し、既定の検索から外す。理由は必須。"""
    raw = {"fact_id": fact_id, "reason": reason}
    try:
        if not (reason or "").strip():
            raise KgError("reason-required", hint="なぜ誤りか、一言の理由を付ける")
        with log.lock():
            apply_pending(con, log)
            fact = _find_fact(con, fact_id, None, None, None)
            if fact["status"] == "retracted":
                raise KgError("already-retracted", fact_id=fact_id)
            ev = _commit_event(con, log, "retract", _actor(actor), {"fact_id": fact_id, "reason": reason.strip()}, raw)
            return {"fact_id": fact_id, "retracted": True, "event_id": ev["id"]}
    except KgError as exc:
        return exc.as_dict()


def supersede_fact(
    con: sqlite3.Connection, log: EventLog, fact_id: str, object_: str, valid_from: str | None = None,
    subject: str | None = None, predicate: str | None = None, reason: str | None = None, confidence: float | None = None,
    session_id: str | None = None, ref: str | None = None, quote: str | None = None, actor: str | None = None,
) -> dict:
    """古い事実を閉じて、新しい事実に置き換える（1 つの事件として追記する）。主語・述語は省けば古い事実と同じ。"""
    raw = {"fact_id": fact_id, "object": object_, "valid_from": valid_from, "subject": subject, "predicate": predicate,
           "reason": reason, "confidence": confidence, "session_id": session_id, "ref": ref, "quote": quote}
    try:
        with log.lock():
            apply_pending(con, log)
            old = _find_fact(con, fact_id, None, None, None)
            if old["status"] == "retracted" or old["valid_to"]:
                raise KgError("not-open", fact_id=fact_id)
            names = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM entity WHERE id IN (?, ?)", (old["subject"], old["object"]))}
            new_from = _check_date(valid_from, "valid_from") or _today()
            payload, notes = _assert_payload(
                con, subject or names.get(old["subject"], old["subject"]), predicate or old["predicate"], object_,
                new_from, None, confidence, session_id, ref, quote)
            payload["supersedes"] = old["id"]
            if payload["id"] == old["id"] or con.execute("SELECT 1 FROM fact WHERE id = ?", (payload["id"],)).fetchone():
                raise KgError("already-exists", fact_id=payload["id"])
            ev = _commit_event(con, log, "supersede", _actor(actor),
                               {"old": old["id"], "old_valid_to": _day_before(new_from), "reason": reason, "new": payload}, raw)
            return {"old_fact_id": old["id"], "fact_id": payload["id"], "event_id": ev["id"], **notes}
    except KgError as exc:
        return exc.as_dict()


# ------------------------------------------------------------------ 読み出し


def _status(valid_from: str | None, valid_to: str | None, as_of: str | None) -> str:
    """as_of（無ければ今）での有効性。valid_to は含む。"""
    if as_of is None:
        return "historical" if valid_to else "active"
    if valid_from and valid_from > as_of:
        return "future"
    return "historical" if valid_to and valid_to < as_of else "active"


def source_info(con: sqlite3.Connection, session_id: str | None, ref: str | None, quote: str | None) -> dict | None:
    """出典の状態を、その場で調べる。

    none: 出典なし / unverified: セッションが（まだ）kioku に無い、または引用が見つからない /
    unchecked: セッションはあるが引用が無く確かめられない / verified: 引用が原文にある。
    observed_at は根拠の発話の時刻（無ければセッションの開始時刻）。valid_from とは別の情報。
    """
    if not session_id:
        return None
    out = {"session_id": session_id, "ref": ref, "quote": quote, "status": "unverified", "observed_at": None}
    session = con.execute("SELECT started_at FROM session WHERE id = ?", (session_id,)).fetchone()
    if session is None:
        return out
    ts = con.execute("SELECT min(ts) FROM turn WHERE session_id = ? AND ref = ?", (session_id, ref)).fetchone()[0] if ref else None
    out["observed_at"] = ts or session["started_at"]
    if not quote:
        out["status"] = "unchecked"
    elif con.execute("SELECT 1 FROM turn WHERE session_id = ? AND instr(text, ?) > 0 LIMIT 1", (session_id, quote)).fetchone():
        out["status"] = "verified"
    return out


def query(con: sqlite3.Connection, name: str, as_of: str | None = None, direction: str = "both",
          include_retracted: bool = False) -> dict:
    """entity の事実を引く。as_of（YYYY-MM-DD）を指定すると、その時点で有効だった事実だけを返す。

    誤りとして取り消した事実（retracted）は既定で出さない。include_retracted で理由つきで見られる。
    """
    if direction not in DIRECTIONS:
        return {"error": f"direction は {', '.join(DIRECTIONS)} のどれか"}
    found, exact = resolve(con, name)
    if not found:
        return {"error": "entity-not-found", "entity": name}
    if len(found) > 1:
        # 別名が複数の entity に付いている、または部分一致が複数ある。勝手に選ばず候補を返す
        return {"error": "ambiguous", "candidates": [{"id": e["id"], "name": mask(e["name"])} for e in found]}
    ent = found[0]
    where = {"both": "f.subject = :id OR f.object = :id", "out": "f.subject = :id", "in": "f.object = :id"}[direction]
    rows = con.execute(
        "SELECT f.*, se.name AS subject_name, oe.name AS object_name FROM fact f"
        " LEFT JOIN entity se ON se.id = f.subject LEFT JOIN entity oe ON oe.id = f.object"
        f" WHERE ({where}) {'' if include_retracted else "AND f.status = 'active'"}"
        " ORDER BY f.valid_to IS NOT NULL, f.valid_from DESC, f.predicate LIMIT :n",
        {"id": ent["id"], "n": FACT_LIMIT + 1}).fetchall()
    facts = []
    for r in rows[:FACT_LIMIT]:
        status = "retracted" if r["status"] == "retracted" else _status(r["valid_from"], r["valid_to"], as_of)
        if as_of and status != "active":
            continue
        fact = {
            "fact_id": r["id"], "subject": mask(r["subject_name"] or r["subject"]), "predicate": r["predicate"],
            "object": mask(r["object_name"] or r["object"]), "valid_from": r["valid_from"], "valid_to": r["valid_to"],
            "status": status, "recorded_at": r["recorded_at"], "origin": r["origin"], "actor": r["actor"],
            "source": source_info(con, r["source_session"], r["source_ref"], r["quote"]),
        }
        if r["status"] == "retracted":
            fact["retract_reason"] = mask(r["status_reason"])
        if r["close_reason"]:
            fact["close_reason"] = mask(r["close_reason"])
        if r["superseded_by"]:
            fact["superseded_by"] = r["superseded_by"]
        facts.append(fact)
    aliases = [r[0] for r in con.execute(
        "SELECT DISTINCT alias FROM entity_alias WHERE entity_id = ? AND lower(alias) != lower(?)", (ent["id"], ent["name"]))]
    return {
        "entity": {"id": ent["id"], "name": mask(ent["name"]), "type": ent["type"], "aliases": [mask(a) for a in aliases],
                   "pending": bool(ent["pending"])},
        "match": "exact" if exact else "partial", "as_of": as_of, "count": len(facts),
        "truncated": len(rows) > FACT_LIMIT, "facts": facts,
    }


def pending(con: sqlite3.Connection) -> dict:
    """書き込みで初めて現れた entity と述語。週次レビューで昇格・統合を決める。"""
    return {
        "entities": [{"id": r["id"], "name": mask(r["name"]), "facts": r["n"]} for r in con.execute(
            "SELECT e.id, e.name, (SELECT count(*) FROM fact f WHERE f.subject = e.id OR f.object = e.id) AS n"
            " FROM entity e WHERE e.pending = 1 ORDER BY e.id")],
        "predicates": [{"predicate": r[0], "facts": r[1]} for r in con.execute(
            "SELECT predicate, count(*) FROM fact WHERE origin = 'write' AND predicate NOT IN"
            " (SELECT canonical FROM predicate_alias) AND predicate NOT IN"
            " (SELECT predicate FROM fact WHERE origin = 'mempalace') GROUP BY 1 ORDER BY 1")],
    }


def _names(con: sqlite3.Connection, entity_id: str, raw: str | None) -> list[str]:
    """entity の照合に使う名前（表示名・別名・書かれたままの値）。表記の差を除いた形で返す。"""
    from .transcript import normalize

    names = [entity_id, raw or ""]
    row = con.execute("SELECT name FROM entity WHERE id = ?", (entity_id,)).fetchone()
    if row:
        names.append(row[0])
    names += [r[0] for r in con.execute("SELECT alias FROM entity_alias WHERE entity_id = ?", (entity_id,))]
    return [n for n in dict.fromkeys(normalize(x) for x in names) if len(n) >= 2]


def coverage(con: sqlite3.Connection) -> dict[str, Any]:
    """mempalace から取り込んだ有効な事実が、出典の会話の記述（§5.6）に出てくるかを調べる（docs/design.md §5.9、段階 R4.5）。

    記述の文・引用・対象の名前に、主語と目的語の名前（別名を含む、表記の差を除く）が両方出てくれば「出てくる」、
    片方だけなら「一部」、出典の会話に記述が無ければ「記述なし」、出典が無ければ「出典なし」。LLM は使わない。
    返す形: {counts: {...}, missing: [{id, subject, predicate, object, session, status}]}（出てくる以外を missing に入れる）
    """
    from .transcript import normalize

    texts: dict[str, str] = {}
    for sid, text, quote, names in con.execute("SELECT session_id, text, coalesce(quote, ''), names FROM claim"):
        texts[sid] = texts.get(sid, "") + "\n" + normalize(f"{text} {quote} {names}")
    counts = {"covered": 0, "partial": 0, "no_claims": 0, "no_source": 0}
    missing: list[dict[str, Any]] = []
    for f in con.execute("SELECT * FROM fact WHERE origin = 'mempalace' AND status = 'active' ORDER BY subject, predicate, object"):
        sid = f["source_session"]
        if not sid:
            status = "no_source"
        elif sid not in texts:
            status = "no_claims"
        else:
            body = texts[sid]
            subj = any(n in body for n in _names(con, f["subject"], f["subject_raw"]))
            obj = any(n in body for n in _names(con, f["object"], f["object_raw"]))
            status = "covered" if subj and obj else "partial"
        counts[status] += 1
        if status != "covered":
            missing.append({"id": f["id"], "subject": f["subject"], "predicate": f["predicate"], "object": f["object"],
                            "session": sid, "status": status})
    return {"counts": counts, "missing": missing}
