"""mempalace の KG（mempalace_ui の ui.db にある entity / triple）と、entity 辞書（別名）の読み取り。

triple の出典は drawer（chunk の ID）で、そこから (セッション, 保存の ref) を引いておく。ref は
mempalace の発話の ref（親 drawer の ID）と同じなので、保管庫の元データ（mempalace:<ref>）に戻れる。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import yaml

KG_URI = "mempalace-kg:ui.db"
KG_KIND = "mempalace-kg"
DICT_KIND = "entity-dict"


def read_kg(ui_db: Path) -> dict:
    """{'entities': [...], 'facts': [...]}。内容が同じなら同じ並びになる（保管庫で版を見分けるため）。"""
    con = sqlite3.connect(f"file:{ui_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        entities = [
            {"id": r["id"], "name": r["name"], "type": r["type"]}
            for r in con.execute("SELECT id, name, type FROM entity ORDER BY id")
        ]
        facts = []
        for t in con.execute(
            "SELECT t.*, d.session_key, d.parent_id, d.id AS drawer FROM triple t"
            " LEFT JOIN drawer d ON d.id = t.drawer_ref ORDER BY t.id"
        ):
            ref = t["parent_id"] or t["drawer"]
            session = t["session_key"] or (f"diary-{ref}" if ref else None)
            facts.append({
                "id": t["id"], "subject": t["subject"], "predicate": t["predicate"], "object": t["object"],
                "valid_from": t["valid_from"], "valid_to": t["valid_to"], "confidence": t["confidence"],
                "recorded_at": t["extracted_at"],
                "source_session": session if ref else None, "source_ref": ref,
                "source_file": t["source_file"],
            })
        return {"entities": entities, "facts": facts}
    finally:
        con.close()


def canonical(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")


def read_dict(path: Path) -> dict:
    """entity 辞書（entity_dict*.yaml）から、正準名と別名だけを取る。"""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {
        "entities": [
            {"canonical": e["canonical"], "aliases": [str(a) for a in e.get("aliases") or []], "type": e.get("type")}
            for e in data.get("entities") or [] if e.get("canonical")
        ],
        "predicates": [
            {"canonical": x["canonical"], "aliases": [str(a) for a in x.get("aliases") or []]}
            for x in data.get("predicates") or [] if x.get("canonical")
        ],
    }
