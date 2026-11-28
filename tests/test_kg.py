import json
from pathlib import Path

import pytest
from conftest import FAKE_TOKEN, SESSION_HOOK

from kioku import kg
from kioku.ingest import ingest_kg, ingest_mempalace
from kioku.mask import MASK


@pytest.fixture()
def con(kioku, ui_db: Path, entity_dict: Path):
    c, archive = kioku
    ingest_mempalace(c, archive, ui_db)
    ingest_kg(c, archive, ui_db, [entity_dict, Path("/nonexistent/dict.yaml")])
    return c


def test_import_counts_and_provenance(con):
    assert con.execute("SELECT count(*) FROM entity").fetchone()[0] == 5
    assert con.execute("SELECT count(*) FROM fact").fetchone()[0] == 4
    src = {r["id"]: (r["source_session"], r["source_ref"]) for r in con.execute("SELECT * FROM fact")}
    assert src["t1"] == (SESSION_HOOK, "h2")
    assert src["t2"] == (SESSION_HOOK, "h1")  # chunk の ID から親（保存）の ref に戻る
    assert src["t3"] == (None, None)
    assert src["t4"] == ("diary-d1", "d1")  # diary はセッションに属さないのでエントリごとの擬似セッション


def test_import_is_idempotent(kioku, ui_db: Path, entity_dict: Path):
    c, archive = kioku
    first = ingest_kg(c, archive, ui_db, [entity_dict])
    assert first["kg"] and first["aliases"]
    assert ingest_kg(c, archive, ui_db, [entity_dict]) == {"kg": False, "aliases": False}


def test_resolve_by_id_name_alias_and_partial(con):
    for name in ("mempalace", "MEMPALACE", "メムパレス"):
        assert kg.query(con, name)["entity"]["id"] == "mempalace"
    assert kg.query(con, "メムパレス")["match"] == "exact"
    assert kg.query(con, "全文")["entity"]["id"] == "fts5" and kg.query(con, "全文")["match"] == "partial"
    assert kg.query(con, "nope")["error"] == "entity-not-found"
    assert kg.query(con, "記憶の外")["error"] == "entity-not-found"  # 辞書にあっても KG に無い entity は出さない
    amb = kg.query(con, "共通")
    assert amb["error"] == "ambiguous" and {c["id"] for c in amb["candidates"]} == {"mempalace", "fts5"}
    assert kg.query(con, "x", direction="bad")["error"]


def test_query_status_and_direction(con):
    out = kg.query(con, "MemPalace")
    status = {f["object"]: f["status"] for f in out["facts"]}
    assert status["FTS5"] == "active" and status["old host"] == "historical" and status["木・金リリース禁止"] == "active"
    assert out["entity"]["aliases"] == ["メムパレス", "共通"]
    uses = next(f for f in out["facts"] if f["predicate"] == "uses")
    assert (uses["source"]["session_id"], uses["source"]["ref"]) == (SESSION_HOOK, "h2")
    assert uses["source"]["status"] == "unchecked" and uses["source"]["observed_at"]  # 引用が無いので確かめられない。日時は出る
    assert uses["origin"] == "mempalace" and uses["actor"] == "import:mempalace"
    incoming = kg.query(con, "FTS5", direction="in")
    assert [f["subject"] for f in incoming["facts"]] == ["MemPalace"]
    assert kg.query(con, "FTS5", direction="out")["count"] == 0


@pytest.mark.parametrize("as_of, expected", [
    ("2026-03-01", {"FTS5", "old host"}),  # 古い構成が有効、制約はまだ無い
    ("2026-08-01", {"FTS5"}),  # 古い構成は終わり、制約はまだ無い
    ("2026-10-01", {"FTS5", "木・金リリース禁止"}),
    ("2025-12-31", set()),
])
def test_as_of_filters_by_validity(con, as_of, expected):
    objs = {f["object"] for f in kg.query(con, "MemPalace", as_of)["facts"] if f["predicate"] != "has_key"}
    assert objs == expected


def test_secret_values_are_masked(con):
    text = json.dumps(kg.query(con, "MemPalace"), ensure_ascii=False)
    assert FAKE_TOKEN not in text and MASK in text
