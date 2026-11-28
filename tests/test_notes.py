import json
from datetime import datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kioku import notes, tools
from kioku.archive import Archive
from kioku.config import Settings
from kioku.mask import MASK
from kioku.server import create_app
from kioku.store import connect
from test_mcp import HEADERS, _rpc

T0 = datetime(2026, 11, 18, 9, 0, 0)


@pytest.fixture()
def env(tmp_path: Path):
    s = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9")
    return s, connect(s.db_path), Archive(s.archive_dir)


def test_add_note_is_archived_indexed_and_searchable(env):
    s, con, archive = env
    out = notes.add_note(con, archive, "認証の方針", "トークンは追記専用に決めた", "decision", ["kioku"], "kioku", actor="claude", now=T0)
    assert out["id"].startswith("note-20261118090000-") and out["kind"] == "decision"
    assert [e["kind"] for e in archive.entries()] == ["note"]
    hit = tools.search_sessions(s, "追記専用", source="note")
    assert [x["session_id"] for x in hit["sessions"]] == [out["id"]]
    got = tools.get_session(s, out["id"])
    assert got["source"] == "note" and got["title"] == "認証の方針" and got["project"] == "kioku"
    assert "tags: kioku" in got["turns"][0]["text"]


def test_supersede_hides_the_old_note_but_keeps_it(env):
    s, con, archive = env
    old = notes.add_note(con, archive, "初版", "案 A", "decision", now=T0)
    new = notes.add_note(con, archive, "訂正", "案 B に変更", "decision", supersedes=old["id"], now=datetime(2026, 11, 18, 10, 0, 0))
    shown = [n["id"] for n in notes.recent_notes(con)["notes"]]
    assert shown == [new["id"]]
    assert {n["id"] for n in notes.recent_notes(con, include_superseded=True)["notes"]} == {old["id"], new["id"]}
    assert tools.get_session(s, old["id"])["turns"]  # 旧ノートは残っている
    assert notes.add_note(con, archive, "x", "y", supersedes="note-none")["error"]


def test_recent_notes_filters_and_order(env):
    _, con, archive = env
    notes.add_note(con, archive, "日誌 1", "a", "diary", project="p", now=T0)
    notes.add_note(con, archive, "メモ", "b", "memo", now=datetime(2026, 11, 19, 9, 0, 0))
    notes.add_note(con, archive, "日誌 2", "c", "diary", project="p", now=datetime(2026, 11, 20, 9, 0, 0))
    assert [n["title"] for n in notes.recent_notes(con)["notes"]] == ["日誌 2", "メモ", "日誌 1"]
    assert [n["title"] for n in notes.recent_notes(con, kind="diary")["notes"]] == ["日誌 2", "日誌 1"]
    assert [n["title"] for n in notes.recent_notes(con, project="p", since="2026-11-19")["notes"]] == ["日誌 2"]
    assert notes.recent_notes(con, limit=1)["count"] == 1


@pytest.mark.parametrize("kwargs", [
    {"title": "", "body": "b"}, {"title": "t", "body": " "}, {"title": "t", "body": "b", "kind": "other"},
    {"title": "t" * 201, "body": "b"}, {"title": "t", "body": "b" * 20001}, {"title": "t", "body": "b", "tags": ["a,b"]},
])
def test_invalid_input_is_rejected_without_writing(env, kwargs):
    _, con, archive = env
    assert "error" in notes.add_note(con, archive, **kwargs)
    assert archive.entries() == [] and con.execute("SELECT count(*) FROM note").fetchone()[0] == 0


def test_output_masks_secrets_but_archive_keeps_original(env):
    s, con, archive = env
    out = notes.add_note(con, archive, "鍵", "TOKEN=abcdefgh12345678 を使った", "memo", now=T0)
    assert "abcdefgh12345678" not in json.dumps(tools.recent_notes(s), ensure_ascii=False)
    assert MASK in json.dumps(tools.recent_notes(s), ensure_ascii=False)
    assert b"abcdefgh12345678" in archive.get(archive.entries()[0]["sha256"])
    assert out["id"]


def test_note_over_mcp(tmp_path: Path):
    s = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9")
    with TestClient(create_app(s)) as client:
        token = s.token_path.read_text().strip()
        _rpc(client, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        names = {t["name"] for t in _rpc(client, token, "tools/list").json()["result"]["tools"]}
        assert {"kioku_note", "kioku_recent_notes"} <= names
        add = _rpc(client, token, "tools/call", {"name": "kioku_note", "arguments": {"title": "t", "body": "本文", "kind": "diary"}})
        assert json.loads(add.json()["result"]["content"][0]["text"])["kind"] == "diary"
        rec = _rpc(client, token, "tools/call", {"name": "kioku_recent_notes", "arguments": {}})
        assert json.loads(rec.json()["result"]["content"][0]["text"])["count"] == 1
