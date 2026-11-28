"""オーナーの訂正と確認（docs/design.md §5.8）。記述（claim）への「片付いた」「違う」「提案だった」「もう変わった」「合っている」「済んだ」。

人の見直しを前提にはしない（§1）が、オーナーが誤りに気づいたときに直せる口を持つ。§4.2 の原則どおり、派生物（記述）に印を付けず、
訂正は新しい正本（訂正のノート、kind=correction）として保管庫に追記し、記述への反映はそこから作り直す。

- 書き込み：`add_correction`（`POST /v1/corrections`、主のトークンか correct の権限のトークン）。対象は記述の鍵（claim_key。作り直しても変わらない）
- 操作と対象の種類
  - resolved（片付いた）：未解決だけ。記述を閉じる
  - wrong（違う）：決定・状態・制約・好み・未解決。記述を閉じる
  - proposal（提案だった）：決定だけ。オーナーが決めたのではなかった。記述を閉じる
  - changed（もう変わった）：決定・状態・制約・好み。正しい文が要る。正しい文を明示の記述（同じ種類）として足し、古い方を閉じる
  - confirmed（合っている）：決定・状態・制約・好み。記述は閉じず、確かめた印（confirmed_at）を付ける。日ごとのまとめに出なくなる
  - done（済んだ）：決定だけ。正しい決定で、もう実行し終えた。確かめた印を付けたうえで記述を閉じる（2026-11-27 に決定）
- 反映：`apply`。置き換えの判定（links.apply）を当て直すたびに、その最後に当てる（オーナーの訂正は自動の判定より強い）。受け口でも書いた直後に当てる
- 同じ対象に同じ操作の訂正が既にあれば、新しく書かずにそれを返す（二度押し）
- 対象が見つからない訂正（生成器の版を上げて記述の文が変わったなど）は、何も閉じずに残る。changed の正しい文は明示の記述として残るので、置き換えの判定で拾い直せる
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from . import notes
from .archive import Archive
from .claims import claim_key, ensure_columns

ACTIONS = {
    "resolved": ("open",),
    "wrong": ("decision", "state", "constraint", "preference", "open"),
    "proposal": ("decision",),
    "changed": ("decision", "state", "constraint", "preference"),
    "confirmed": ("decision", "state", "constraint", "preference"),
    "done": ("decision",),
}
ACTION_LABELS = {"resolved": "片付いた", "wrong": "違う", "proposal": "提案だった", "changed": "もう変わった",
                 "confirmed": "合っている", "done": "済んだ"}
# 記述を閉じない操作（確かめた印だけ）と、確かめた印を付ける操作
KEEPS_OPEN = frozenset({"confirmed"})
CONFIRMS = frozenset({"confirmed", "done"})
CLOSED_AS_PREFIX = "owner_"
TEXT_MAX = 300
REASON_MAX = 300
ACTOR_MAX = 40
TITLE_TARGET_MAX = 60


@dataclass
class Stats:
    applied: int = 0
    missing: int = 0


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def add_correction(con: sqlite3.Connection, archive: Archive, key: str, action: str, text: str | None = None,
                   reason: str | None = None, actor: str | None = None, now: datetime | None = None) -> dict:
    """訂正を正本に追記して、すぐ記述に当てる。入力が不正なら {"error": ...}。"""
    key, text, reason, actor = (key or "").strip(), (text or "").strip(), (reason or "").strip(), (actor or "").strip()[:ACTOR_MAX]
    if action not in ACTIONS:
        return {"error": f"action は {', '.join(ACTIONS)} のどれか"}
    if len(text) > TEXT_MAX or len(reason) > REASON_MAX:
        return {"error": f"text と reason は {TEXT_MAX} 字まで"}
    if action == "changed" and not text:
        return {"error": "changed には正しい文（text）が要る"}
    if action != "changed" and text:
        return {"error": "text は changed のときだけ"}
    row = con.execute("SELECT type, text, names FROM claim WHERE key = ? ORDER BY id LIMIT 1", (key,)).fetchone() if key else None
    if row is None:
        return {"error": "対象の記述が無い", "key": key}
    if row["type"] not in ACTIONS[action]:
        return {"error": f"{ACTION_LABELS[action]}は {', '.join(ACTIONS[action])} の記述にだけ使える", "type": row["type"]}
    prev = con.execute("SELECT note_id, created_at FROM correction WHERE target = ? AND action = ? AND COALESCE(text, '') = ?",
                       (key, action, text)).fetchone()
    if prev is not None:
        return {"id": prev["note_id"], "created_at": prev["created_at"], "duplicate": True}
    label = ACTION_LABELS[action]
    body = [f"対象の記述（{row['type']}）: {row['text']}", f"操作: {label}"]
    if text:
        body.append(f"正しい文: {text}")
    if reason:
        body.append(f"理由: {reason}")
    out = notes.add_note(
        con, archive, f"訂正（{label}）: {_clip(row['text'], TITLE_TARGET_MAX)}", "\n".join(body), kind="correction",
        actor=actor or None, now=now,
        extra={"target": key, "action": action, "target_type": row["type"], "target_text": row["text"],
               "target_names": json.loads(row["names"] or "[]"), "correct_text": text or None, "reason": reason or None})
    if "error" in out:
        return out
    apply(con)
    con.commit()
    return {"id": out["id"], "created_at": out["created_at"], "duplicate": False}


def explicit_claims(con: sqlite3.Connection) -> list[dict]:
    """「もう変わった」の正しい文を、明示の記述にする（claims.build から呼ぶ）。"""
    out = []
    for r in con.execute("SELECT * FROM correction WHERE action = 'changed' AND text IS NOT NULL AND target_type IS NOT NULL"
                         " ORDER BY created_at, note_id"):
        out.append({"session_id": r["note_id"], "origin": "explicit", "type": r["target_type"], "text": r["text"], "quote": None,
                    "turn_id": None, "seq": 0, "speaker": "correction", "observed_at": r["created_at"],
                    "names": json.loads(r["target_names"] or "[]"), "generator": "correction"})
    return out


def apply(con: sqlite3.Connection, stats: Stats | None = None) -> Stats:
    """訂正を記述に当てる（古い順。あとの訂正が勝つ）。links.apply の最後と、受け口で書いた直後に呼ぶ。LLM は使わない。"""
    stats = stats or Stats()
    have = con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'claim'").fetchone()
    if have is None:
        return stats
    ensure_columns(con)  # confirmed_at は後から足した列
    for r in con.execute("SELECT * FROM correction ORDER BY created_at, note_id").fetchall():
        by = r["note_id"]
        if r["action"] == "changed" and r["text"] and r["target_type"]:
            by = claim_key(r["note_id"], r["target_type"], r["text"])  # 足した明示の記述
        if r["action"] in KEEPS_OPEN:
            cur = con.execute("UPDATE claim SET confirmed_at = ? WHERE key = ?", (r["created_at"], r["target"]))
        else:
            cur = con.execute("UPDATE claim SET valid_to = ?, closed_by = ?, closed_as = ?, confirmed_at = ? WHERE key = ?",
                              (r["created_at"], by, f"{CLOSED_AS_PREFIX}{r['action']}",
                               r["created_at"] if r["action"] in CONFIRMS else None, r["target"]))
        if cur.rowcount:
            stats.applied += 1
        else:
            stats.missing += 1
    return stats
