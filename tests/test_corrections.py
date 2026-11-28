"""オーナーの訂正（kioku.corrections、§5.8）と受け口（POST /v1/corrections）の試験。合成データのみ。"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kioku import claims, corrections, daily, episodes, links, notes, tokens
from kioku.archive import Archive
from kioku.claims import claim_key
from kioku.config import Settings
from kioku.rebuild import rebuild
from kioku.server import create_app
from kioku.store import connect
from test_daily import DAY, FakeBackend, _claim, _session

NOW = datetime(2026, 11, 26, 9, 0).astimezone()


def _setup(con) -> None:
    episodes.ensure_schema(con)
    claims.ensure_schema(con)
    _session(con, "s1", "workspace-math", "Drive の整理")
    _claim(con, "s1", "decision", "gws は npm 版で導入する", "kd1")
    _claim(con, "s1", "open", "空フォルダの削除方法を承認するか", "ko1")
    con.execute("UPDATE claim SET names = ? WHERE key = 'kd1'", (json.dumps(["gws"]),))
    con.commit()


@pytest.fixture
def env(tmp_path):
    s = Settings(home=tmp_path / "home")
    con = connect(s.db_path)
    _setup(con)
    yield s, con, Archive(s.archive_dir)
    con.close()


def _closed(con, key):
    return con.execute("SELECT valid_to, closed_by, closed_as FROM claim WHERE key = ?", (key,)).fetchone()


def test_resolved_closes_open_and_is_kept_as_a_note(env):
    s, con, archive = env
    out = corrections.add_correction(con, archive, "ko1", "resolved", reason="済んだ", actor="hibi", now=NOW)
    assert out["duplicate"] is False and out["id"].startswith("note-")
    row = _closed(con, "ko1")
    assert row["closed_as"] == "owner_resolved" and row["closed_by"] == out["id"] and row["valid_to"]
    note = con.execute("SELECT kind FROM note WHERE id = ?", (out["id"],)).fetchone()
    assert note["kind"] == "correction"
    body = con.execute("SELECT text FROM turn WHERE session_id = ?", (out["id"],)).fetchone()["text"]
    assert "操作: 片付いた" in body and "理由: 済んだ" in body
    # 二度押しは同じ訂正を返す
    again = corrections.add_correction(con, archive, "ko1", "resolved", now=NOW)
    assert again == {"id": out["id"], "created_at": out["created_at"], "duplicate": True}
    assert con.execute("SELECT COUNT(*) FROM correction").fetchone()[0] == 1


@pytest.mark.parametrize("key,action,text,err", [
    ("kd1", "resolved", None, "未解決"), ("ko1", "proposal", None, "決定"), ("ko1", "changed", "x", "open"),
    ("kd1", "changed", None, "正しい文"), ("kd1", "wrong", "x", "changed のときだけ"), ("nope", "wrong", None, "対象の記述が無い"),
    ("kd1", "delete", None, "action"), ("kd1", "changed", "x" * 301, "300"),
])
def test_invalid_corrections_are_refused(env, key, action, text, err):
    s, con, archive = env
    out = corrections.add_correction(con, archive, key, action, text)
    assert "error" in out and con.execute("SELECT COUNT(*) FROM correction").fetchone()[0] == 0
    labels = {"未解決": "open", "決定": "decision"}
    assert labels.get(err, err) in json.dumps(out, ensure_ascii=False)


def test_changed_adds_an_explicit_claim_and_closes_the_old_one(env):
    s, con, archive = env
    out = corrections.add_correction(con, archive, "kd1", "changed", "gws は Homebrew 版にする", now=NOW)
    new_key = claim_key(out["id"], "decision", "gws は Homebrew 版にする")
    assert _closed(con, "kd1")["closed_by"] == new_key and _closed(con, "kd1")["closed_as"] == "owner_changed"
    [c] = corrections.explicit_claims(con)
    assert (c["type"], c["text"], c["origin"], c["names"], c["session_id"]) == ("decision", "gws は Homebrew 版にする", "explicit", ["gws"], out["id"])


def test_links_apply_reapplies_corrections_after_reset(env, tmp_path):
    s, con, archive = env
    corrections.add_correction(con, archive, "kd1", "proposal", now=NOW)
    links.apply(con, episodes.StepCache(tmp_path / "links.jsonl"))  # 置き換えを当て直しても、訂正は消えない
    assert _closed(con, "kd1")["closed_as"] == "owner_proposal"


def test_daily_hides_corrected_items(env, tmp_path):
    s, con, archive = env
    reply = {"done": [], "kinds": {"O1": "reply"}, "pending": [{"item": "O1", "theme": "Drive", "text": "承認"}],
             "decisions": [{"item": "D1", "theme": "Drive", "text": "npm 版"}]}
    daily.run(con, FakeBackend([reply]), episodes.StepCache(tmp_path / "d.jsonl"), [DAY], [])
    corrections.add_correction(con, archive, "ko1", "resolved", now=NOW)
    corrections.add_correction(con, archive, "kd1", "wrong", now=NOW)
    got = daily.get(con, DAY)
    assert got["pending"] == [] and got["decisions"] == []


def test_confirmed_keeps_the_claim_open_and_done_closes_it(env, tmp_path):
    s, con, archive = env
    _claim(con, "s1", "decision", "サーバーを再起動する", "kd2")
    con.commit()
    reply = {"done": [], "kinds": {}, "pending": [],
             "decisions": [{"item": "D1", "theme": "Drive", "text": "npm 版"}, {"item": "D2", "theme": "home-server", "text": "再起動"}]}
    daily.run(con, FakeBackend([reply]), episodes.StepCache(tmp_path / "d.jsonl"), [DAY], [])
    assert {d["key"] for d in daily.get(con, DAY)["decisions"]} == {"kd1", "kd2"}
    corrections.add_correction(con, archive, "kd1", "confirmed", now=NOW)
    corrections.add_correction(con, archive, "kd2", "done", now=NOW)
    kd1 = con.execute("SELECT valid_to, confirmed_at FROM claim WHERE key = 'kd1'").fetchone()
    assert kd1["valid_to"] is None and kd1["confirmed_at"]  # 合っている：閉じずに印だけ
    kd2 = con.execute("SELECT closed_as, confirmed_at FROM claim WHERE key = 'kd2'").fetchone()
    assert kd2["closed_as"] == "owner_done" and kd2["confirmed_at"]  # 済んだ：印を付けて閉じる
    assert daily.get(con, DAY)["decisions"] == []  # どちらも日ごとのまとめに出ない
    # 置き換えを当て直しても残る
    links.apply(con, episodes.StepCache(tmp_path / "links.jsonl"))
    assert con.execute("SELECT confirmed_at FROM claim WHERE key = 'kd1'").fetchone()["confirmed_at"]
    assert _closed(con, "kd2")["closed_as"] == "owner_done"
    # 済んだは決定だけ、合っているは未解決には使えない
    assert "error" in corrections.add_correction(con, archive, "ko1", "done", now=NOW)
    assert "error" in corrections.add_correction(con, archive, "ko1", "confirmed", now=NOW)


def test_later_wrong_overrides_confirmed(env):
    s, con, archive = env
    corrections.add_correction(con, archive, "kd1", "confirmed", now=NOW)
    corrections.add_correction(con, archive, "kd1", "wrong", now=datetime(2026, 11, 27, 9, 0).astimezone())
    row = con.execute("SELECT closed_as, confirmed_at FROM claim WHERE key = 'kd1'").fetchone()
    assert row["closed_as"] == "owner_wrong" and row["confirmed_at"] is None


def test_old_claim_table_without_confirmed_at_still_works(env, tmp_path):
    s, con, archive = env
    reply = {"done": [], "kinds": {}, "pending": [], "decisions": [{"item": "D1", "theme": "Drive", "text": "npm 版"}]}
    daily.run(con, FakeBackend([reply]), episodes.StepCache(tmp_path / "d.jsonl"), [DAY], [])
    con.execute("ALTER TABLE claim DROP COLUMN confirmed_at")  # 列を足す前の本番の表
    con.commit()
    assert [d["key"] for d in daily.get(con, DAY)["decisions"]] == ["kd1"]
    con.execute("ALTER TABLE claim DROP COLUMN confirmed_at")
    con.commit()
    assert corrections.add_correction(con, archive, "kd1", "confirmed", now=NOW)["duplicate"] is False
    assert daily.get(con, DAY)["decisions"] == []


def test_corrections_survive_rebuild(env, tmp_path):
    s, con, archive = env
    out = corrections.add_correction(con, archive, "kd1", "changed", "gws は Homebrew 版にする", now=NOW)
    fresh = connect(tmp_path / "rebuilt.db")
    rebuild(Archive(s.archive_dir), fresh)
    row = fresh.execute("SELECT target, action, target_type, text FROM correction").fetchone()
    assert tuple(row) == ("kd1", "changed", "decision", "gws は Homebrew 版にする")
    assert fresh.execute("SELECT kind FROM note WHERE id = ?", (out["id"],)).fetchone()["kind"] == "correction"
    fresh.close()


def test_generic_note_path_cannot_write_corrections(env):
    s, con, archive = env
    out = notes.add_note(con, archive, "t", "b", kind="correction")
    assert "訂正の受け口" in out["error"]


def test_correction_endpoint_needs_correct_scope(tmp_path):
    settings = Settings(home=tmp_path / "home")
    client = TestClient(create_app(settings))
    main = settings.token_path.read_text().strip()
    con = connect(settings.db_path)
    _setup(con)
    con.close()
    tokens.create(settings.tokens_dir, "hibi", ["read", "correct"], tmp_path / "hibi-token")
    tokens.create(settings.tokens_dir, "reader", ["read"], tmp_path / "reader-token")
    hibi = (tmp_path / "hibi-token").read_text().strip()
    reader = (tmp_path / "reader-token").read_text().strip()

    def post(token, payload, raw=None):
        return client.post("/v1/corrections", content=raw if raw is not None else json.dumps(payload),
                           headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

    r = post(hibi, {"key": "ko1", "action": "resolved", "actor": "hibi"})
    assert r.status_code == 200 and r.json()["duplicate"] is False
    assert post(main, {"key": "kd1", "action": "proposal"}).status_code == 200
    assert post(reader, {"key": "kd1", "action": "wrong"}).status_code == 401
    assert client.post("/v1/corrections", json={"key": "kd1", "action": "wrong"}).status_code == 401
    assert post(hibi, None, raw="not json").status_code == 400
    assert post(hibi, {"key": 1, "action": "wrong"}).status_code == 400
    assert post(hibi, {"key": "kd1", "action": "resolved"}).status_code == 400  # 決定に「片付いた」は使えない
    assert post(hibi, None, raw="x" * 9000).status_code == 413
    con = connect(settings.db_path)
    assert {r["closed_as"] for r in con.execute("SELECT closed_as FROM claim")} == {"owner_resolved", "owner_proposal"}
    con.close()
