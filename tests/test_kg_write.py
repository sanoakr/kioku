import json
import os
from pathlib import Path

import pytest
from conftest import SESSION_HOOK

from kioku import kg
from kioku.ingest import ingest_kg, ingest_mempalace
from kioku.kgevents import EventLog
from kioku.rebuild import rebuild
from kioku.store import connect


@pytest.fixture()
def env(kioku, ui_db: Path, entity_dict: Path):
    con, archive = kioku
    ingest_mempalace(con, archive, ui_db)
    ingest_kg(con, archive, ui_db, [entity_dict])
    return con, EventLog(archive.root), archive


def _facts(con) -> dict:
    return {r["id"]: dict(r) for r in con.execute("SELECT * FROM fact")}


# ---- 追記ログ


def test_event_log_appends_reads_and_survives_a_torn_line(tmp_path: Path):
    log = EventLog(tmp_path)
    with log.lock():
        a = log.append("entity", "t", {"id": "x", "name": "X"}, raw={"orig": 1})
    assert oct(log.path.stat().st_mode & 0o777) == "0o600" and a["raw"] == {"orig": 1}
    with log.path.open("ab") as f:
        f.write(b'{"v":1,"id":"torn"')  # 書き込みの途中で切れた行（改行なし）
    with log.lock():
        log.append("entity", "t", {"id": "y", "name": "Y"})
    events = list(log.read())
    assert [i for i, _ in events] == [0, 1, 2] and events[1][1] is None  # 壊れた行は残したまま、行番号を保つ
    assert events[2][1]["payload"]["id"] == "y" and log.count() == 3
    with pytest.raises(ValueError):
        log.append("bogus", "t", {})


# ---- 追加


def test_add_creates_pending_entities_and_keeps_raw_values(env):
    con, log, _ = env
    out = kg.add_fact(con, log, "Mac mini", "Has GPU", "M4 Pro", valid_from="2026-11-01", session_id=SESSION_HOOK,
                      ref="h1", quote="禁止事項を確認して", actor="claude-code")
    assert out["duplicate"] is False and out["new_predicate"] == "has_gpu"
    assert {e["id"] for e in out["created_entities"]} == {"mac_mini", "m4_pro"}
    f = _facts(con)[out["fact_id"]]
    assert (f["subject"], f["predicate"], f["object"]) == ("mac_mini", "has_gpu", "m4_pro")
    assert (f["subject_raw"], f["predicate_raw"], f["object_raw"]) == ("Mac mini", "Has GPU", "M4 Pro")  # 書かれたまま
    assert (f["origin"], f["actor"], f["valid_from"], f["quote"]) == ("write", "claude-code", "2026-11-01", "禁止事項を確認して")
    assert con.execute("SELECT pending FROM entity WHERE id = 'mac_mini'").fetchone()[0] == 1
    ev = [e for _, e in log.read()][-1]
    assert ev["type"] == "assert" and ev["raw"]["subject"] == "Mac mini" and ev["raw"]["predicate"] == "Has GPU"  # 要求そのまま
    assert {e["id"] for e in kg.pending(con)["entities"]} == {"mac_mini", "m4_pro"}


def test_add_is_idempotent_and_does_not_write_duplicates(env):
    con, log, _ = env
    n = log.count()
    first = kg.add_fact(con, log, "MemPalace", "uses", "FTS5")  # 既に有効な事実と同じ
    assert first == {"fact_id": "t1", "duplicate": True} and log.count() == n
    a = kg.add_fact(con, log, "mempalace", "tested_with", "fts5", valid_from="2026-11-01")
    b = kg.add_fact(con, log, "MemPalace", "tested_with", "FTS5", valid_from="2026-11-05")  # 開始日が違っても重複
    assert b["duplicate"] is True and b["fact_id"] == a["fact_id"] and log.count() == n + 1


def test_add_resolves_aliases_and_refuses_to_guess(env):
    con, log, _ = env
    ok = kg.add_fact(con, log, "メムパレス", "runs_on", "example-host")  # 別名は正準の entity に解決される
    assert _facts(con)[ok["fact_id"]]["subject"] == "mempalace" and _facts(con)[ok["fact_id"]]["subject_raw"] == "メムパレス"
    amb = kg.add_fact(con, log, "共通", "uses", "x")  # 別名が 2 つの entity に付いている
    assert amb["error"] == "ambiguous" and {c["id"] for c in amb["candidates"]} == {"mempalace", "fts5"}
    n = log.count()
    sim = kg.add_fact(con, log, "FTS", "is_a", "index")  # 部分一致は採らず、新しい entity として作り、似た名前を知らせる
    assert sim["similar_entities"]["FTS"][0]["id"] == "fts5" and log.count() == n + 1
    assert kg.add_fact(con, log, "x", "y", "z", valid_from="昨日")["error"] == "bad-date"
    assert kg.add_fact(con, log, "", "y", "z")["error"] == "empty-name"
    assert log.count() == n + 1  # 断ったものはログに書かない


def test_add_without_source_is_accepted_and_flagged(env):
    con, log, _ = env
    out = kg.add_fact(con, log, "a", "b", "c")
    assert out["source"] == "none"
    fact = next(f for f in kg.query(con, "a")["facts"])
    assert fact["source"] is None


# ---- 終了・取り消し・置き換え


def test_close_by_id_and_by_triple(env):
    con, log, _ = env
    by_triple = kg.close_fact(con, log, subject="MemPalace", predicate="uses", object_="FTS5", valid_to="2026-11-10", reason="廃止")
    assert by_triple == {"fact_id": "t1", "valid_to": "2026-11-10", "event_id": by_triple["event_id"]}
    f = _facts(con)["t1"]
    assert (f["valid_to"], f["close_reason"], f["status"]) == ("2026-11-10", "廃止", "active")
    assert kg.close_fact(con, log, "t1")["error"] == "already-closed"
    assert kg.close_fact(con, log, "nope")["error"] == "fact-not-found"
    assert kg.close_fact(con, log)["error"] == "need-fact"
    assert kg.query(con, "MemPalace", as_of="2026-11-10")["count"] >= 1
    assert "FTS5" not in {x["object"] for x in kg.query(con, "MemPalace", as_of="2026-11-11")["facts"]}


def test_retract_keeps_the_fact_but_hides_it(env):
    con, log, _ = env
    assert kg.retract_fact(con, log, "t1", "")["error"] == "reason-required"
    out = kg.retract_fact(con, log, "t1", "幻覚だった", actor="admin:sano")
    assert out["retracted"] is True
    assert "t1" in _facts(con) and _facts(con)["t1"]["status"] == "retracted"  # 消えていない
    assert "FTS5" not in {f["object"] for f in kg.query(con, "MemPalace")["facts"]}
    shown = {f["fact_id"]: f for f in kg.query(con, "MemPalace", include_retracted=True)["facts"]}
    assert shown["t1"]["status"] == "retracted" and shown["t1"]["retract_reason"] == "幻覚だった"
    assert kg.retract_fact(con, log, "t1", "again")["error"] == "already-retracted"
    assert kg.close_fact(con, log, "t1")["error"] == "already-retracted"
    # 取り消した事実を再び主張すると、別の ID の新しい行になる。取り消した行は理由つきで残る
    again = kg.add_fact(con, log, "MemPalace", "uses", "FTS5", valid_from="2026-01-01")
    assert again["fact_id"] != "t1" and again["duplicate"] is False
    assert _facts(con)["t1"]["status"] == "retracted" and _facts(con)[again["fact_id"]]["status"] == "active"
    assert kg.retract_fact(con, log, again["fact_id"], "やはり誤り")["retracted"] is True
    third = kg.add_fact(con, log, "MemPalace", "uses", "FTS5", valid_from="2026-01-01")
    fourth = kg.add_fact(con, log, "mempalace", "uses", "fts5", valid_from="2026-01-01")
    assert fourth == {"fact_id": third["fact_id"], "duplicate": True}
    assert third["fact_id"] not in {"t1", again["fact_id"]}


def test_reasserting_a_retracted_native_fact_gets_a_new_generation(env):
    con, log, _ = env
    first = kg.add_fact(con, log, "a", "b", "c", valid_from="2026-11-01")["fact_id"]
    kg.retract_fact(con, log, first, "誤り")
    second = kg.add_fact(con, log, "a", "b", "c", valid_from="2026-11-01")["fact_id"]
    kg.retract_fact(con, log, second, "また誤り")
    third = kg.add_fact(con, log, "a", "b", "c", valid_from="2026-11-01")["fact_id"]
    assert (second, third) == (first + "_r1", first + "_r2")
    assert [_facts(con)[i]["status"] for i in (first, second, third)] == ["retracted", "retracted", "active"]


def test_supersede_closes_the_old_and_links_the_new(env):
    con, log, _ = env
    out = kg.supersede_fact(con, log, "t2", "new host", valid_from="2026-07-10", reason="移転")
    # t2 は元から終了済み。開いている事実だけが置き換えられる
    assert out["error"] == "not-open"
    out = kg.supersede_fact(con, log, "t1", "SQLite FTS5 trigram", valid_from="2026-11-10", reason="方式変更")
    f = _facts(con)
    assert f["t1"]["valid_to"] == "2026-11-09" and f["t1"]["superseded_by"] == out["fact_id"]
    new = f[out["fact_id"]]
    assert (new["supersedes"], new["valid_from"], new["predicate"], new["subject"]) == ("t1", "2026-11-10", "uses", "mempalace")
    assert kg.supersede_fact(con, log, "t1", "x")["error"] == "not-open"
    ev = [e for _, e in log.read()][-1]
    assert ev["type"] == "supersede" and ev["raw"]["reason"] == "方式変更"


# ---- 出典の状態


def test_source_status_is_computed_when_queried(env):
    con, log, _ = env
    sid = SESSION_HOOK
    for obj, kw in [("v", dict(session_id=sid, ref="h1", quote="禁止事項を確認して")), ("u", dict(session_id=sid, ref="h1")),
                    ("w", dict(session_id="not-yet-uploaded", quote="x")), ("n", {})]:
        kg.add_fact(con, log, "s", "p", obj, **kw)
    by_obj = {f["object"]: f for f in kg.query(con, "s")["facts"]}
    assert by_obj["v"]["source"]["status"] == "verified" and by_obj["v"]["source"]["observed_at"]
    assert by_obj["u"]["source"]["status"] == "unchecked"
    assert by_obj["w"]["source"]["status"] == "unverified" and by_obj["w"]["source"]["observed_at"] is None
    assert by_obj["n"]["source"] is None
    # 会話があとから届いて引用が見つかれば、検証済みになる
    con.execute("INSERT INTO session(id, source, started_at) VALUES ('not-yet-uploaded', 'claude_code', '2026-11-18T09:00:00')")
    con.execute("INSERT INTO turn(session_id, seq, role, text, source, key) VALUES ('not-yet-uploaded', 0, 'user', 'x を確認', 'claude_code', 'k0')")
    assert {f["object"]: f for f in kg.query(con, "s")["facts"]}["w"]["source"]["status"] == "verified"


# ---- 復旧と移行の保護


def test_pending_events_are_applied_after_a_crash(env):
    con, log, _ = env
    # ログに追記したが表に反映する前に落ちた状態
    with log.lock():
        log.append("assert", "agent", {"id": "k_crash", "subject": "mempalace", "predicate": "uses", "object": "fts5",
                                       "valid_from": "2026-11-11", "origin": "write", "entities": []})
    assert "k_crash" not in _facts(con)
    kg.add_fact(con, log, "a", "b", "c")  # 次の書き込みの前に、取りこぼした事件が反映される
    assert "k_crash" in _facts(con)


def test_legacy_table_without_log_is_not_wiped(kioku, ui_db: Path, entity_dict: Path):
    con, archive = kioku
    log = EventLog(archive.root)
    # ログを使い始める前の版が作った表（kg_applied が無い）
    con.execute("INSERT INTO entity(id, name) VALUES ('old', 'Old')")
    con.execute("INSERT INTO fact(id, subject, predicate, object) VALUES ('legacy', 'old', 'is', 'old')")
    con.commit()
    assert kg.add_fact(con, log, "a", "b", "c")["error"] == "kg-not-bootstrapped"
    assert "legacy" in _facts(con) and log.count() == 0  # 何も消えず、何も書かれない
    ingest_mempalace(con, archive, ui_db)
    out = ingest_kg(con, archive, ui_db, [entity_dict])  # 取り込みがスナップショットからログを作り、表を作り直す
    assert out["kg"]["facts"] == 4 and "legacy" not in _facts(con) and log.count() == 5 + 4


# ---- 取り込みの差分

def test_import_adds_only_the_difference_and_keeps_native_facts(env, ui_db: Path, entity_dict: Path):
    import sqlite3

    con, log, archive = env
    native = kg.add_fact(con, log, "MemPalace", "decided_to_use", "kioku", valid_from="2026-11-17")["fact_id"]
    before = log.count()
    ui = sqlite3.connect(ui_db)
    ui.execute("INSERT INTO entity VALUES ('new_e', 'New E', 'unknown', '{}', NULL)")
    ui.execute("INSERT INTO triple VALUES ('t5', 'mempalace', 'uses', 'new_e', '2026-11-01', NULL, 1.0, NULL, NULL, NULL, '2026-11-02')")
    ui.execute("UPDATE triple SET valid_to = '2026-11-15' WHERE id = 't1'")
    ui.commit()
    ui.close()
    out = ingest_kg(con, archive, ui_db, [entity_dict])
    assert out["kg"] == {"entities": 1, "facts": 1, "closed": 1}
    assert log.count() == before + 3
    f = _facts(con)
    assert native in f and f["t1"]["valid_to"] == "2026-11-15" and f["t5"]["object"] == "new_e"
    assert ingest_kg(con, archive, ui_db, [entity_dict]) == {"kg": False, "aliases": False}


# ---- 作り直し


def test_rebuild_replays_writes_exactly(env, tmp_path: Path):
    con, log, archive = env
    kg.add_fact(con, log, "Mac mini", "Has GPU", "M4 Pro", session_id=SESSION_HOOK, ref="h1", actor="claude-code")
    kg.close_fact(con, log, "t3", valid_to="2026-11-10", reason="解除")
    kg.retract_fact(con, log, "t4", "秘密を含む誤り")
    kg.supersede_fact(con, log, "t1", "trigram", valid_from="2026-11-12")
    target = connect(tmp_path / "rebuilt.db")
    rebuild(archive, target)
    snap = lambda c: {t: sorted(tuple(r) for r in c.execute(f"SELECT * FROM {t}")) for t in ("entity", "entity_alias", "fact")}
    assert snap(target) == snap(con)
    assert target.execute("SELECT value FROM meta WHERE key = 'kg_applied'").fetchone()[0] == str(log.count())


# ---- 管理用 CLI（サーバーの PC で直接操作する）


def test_admin_cli_only_reads_the_kg(env, tmp_path: Path, monkeypatch, capsys):
    """KG は移行の記録。CLI は読むだけで、書き込みの操作は無い（design §5.4）。"""
    import kioku

    con, log, archive = env
    monkeypatch.setenv("KIOKU_HOME", str(archive.root.parent))
    assert kioku.main(["kg", "events", "-n", "1"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert kioku.main(["kg", "pending"]) == 0
    capsys.readouterr()
    for write in ("add", "close", "retract", "supersede"):
        with pytest.raises(SystemExit):
            kioku.main(["kg", write, "--id", "t4"])


def test_coverage_checks_mempalace_facts_against_claims_of_the_source_session(tmp_path: Path):
    from kioku import claims

    con = connect(tmp_path / "k.db")
    claims.ensure_schema(con)
    con.executemany("INSERT INTO entity(id, name, origin) VALUES (?, ?, 'mempalace')",
                    [("gpu-box", "gpu-box"), ("cuda_13", "CUDA 13"), ("gpu-box2", "gpu-box2"), ("rtx", "RTX 4090")])
    con.execute("INSERT INTO entity_alias(entity_id, alias) VALUES ('cuda_13', 'CUDA13')")
    rows = [("f1", "gpu-box", "uses", "cuda_13", "s1"), ("f2", "gpu-box", "has_gpu", "rtx", "s1"),
            ("f3", "gpu-box2", "uses", "cuda_13", "s2"), ("f4", "gpu-box2", "has_gpu", "rtx", None)]
    con.executemany("INSERT INTO fact(id, subject, predicate, object, source_session, origin) VALUES (?, ?, ?, ?, ?, 'mempalace')", rows)
    con.execute("INSERT INTO fact(id, subject, predicate, object, source_session, origin) VALUES ('w1', 'gpu-box2', 'uses', 'rtx', 's1', 'write')")
    con.execute("INSERT INTO claim(session_id, origin, type, text, quote, names, generator) VALUES"
                " ('s1', 'extracted', 'state', 'gpu-box に CUDA13 を入れた', '', '[]', 'g')")
    out = kg.coverage(con)
    assert out["counts"] == {"covered": 1, "partial": 1, "no_claims": 1, "no_source": 1}  # mempalace の事実だけを数える
    assert {m["id"]: m["status"] for m in out["missing"]} == {"f2": "partial", "f3": "no_claims", "f4": "no_source"}
