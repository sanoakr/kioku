import json
from datetime import datetime
from pathlib import Path

import pytest
from conftest import SESSION_EXPORT
from test_semantic import FakeEmbedder

from kioku import notes
from kioku.ingest import ingest_claude_ai, ingest_claude_code, ingest_kg, ingest_mempalace
from kioku.rebuild import rebuild
from kioku.store import connect


def _snapshot(con) -> dict:
    return {
        "sessions": [tuple(r) for r in con.execute(
            "SELECT id, source, project, title, host, started_at, ended_at, turn_count FROM session ORDER BY id")],
        "turns": [tuple(r) for r in con.execute(
            "SELECT session_id, seq, role, ts, text, source, key, blob, ref, sidechain FROM turn ORDER BY session_id, seq")],
        "ingested": sorted(tuple(r) for r in con.execute("SELECT uri, sha256 FROM ingested")),
        "notes": [tuple(r) for r in con.execute("SELECT * FROM note ORDER BY id")],
        "fts": con.execute("SELECT count(*) FROM turn_fts").fetchone()[0],
        "kg": {t: sorted(tuple(r) for r in con.execute(f"SELECT * FROM {t}")) for t in ("entity", "entity_alias", "fact")},
    }


@pytest.fixture()
def live(kioku, cc_file: Path, ui_db: Path, entity_dict: Path, tmp_path: Path):
    con, archive = kioku
    ingest_mempalace(con, archive, ui_db)  # 先に mempalace、後から元データ（置き換えが起きる順）
    ingest_kg(con, archive, ui_db, [entity_dict])
    ingest_claude_code(con, archive, [cc_file])
    conv = {"uuid": SESSION_EXPORT, "name": "埋め込みの質問", "created_at": "2026-10-01T00:00:00Z",
            "updated_at": "2026-10-02T00:00:00Z", "account": {"uuid": "own"}, "chat_messages": [
                {"uuid": "m1", "sender": "human", "text": "", "created_at": "2026-10-01T00:00:01Z", "attachments": [],
                 "content": [{"type": "text", "text": "埋め込みとは何ですか"},
                             {"type": "tool_use", "name": "x", "input": {"b": 1, "a": 2}}]}]}
    f = tmp_path / "conv.json"
    f.write_text(json.dumps([conv], ensure_ascii=False), encoding="utf-8")
    ingest_claude_ai(con, archive, [f], "own")
    first = notes.add_note(con, archive, "初版", "決めたこと", "decision", ["a"], now=datetime(2026, 11, 18, 9, 0, 0))
    notes.add_note(con, archive, "訂正", "決め直した", "decision", supersedes=first["id"], now=datetime(2026, 11, 18, 10, 0, 0))
    con.commit()
    return con, archive


def test_rebuild_matches_the_live_index(live, tmp_path: Path):
    con, archive = live
    ledger_before = archive.ledger.read_bytes()
    target = connect(tmp_path / "rebuilt.db")
    stats = rebuild(archive, target)
    assert _snapshot(target) == _snapshot(con)
    assert _snapshot(target)["kg"]["fact"] and _snapshot(target)["kg"]["entity_alias"]  # KG と別名も作り直される
    # 保管庫は書き換えない
    assert archive.ledger.read_bytes() == ledger_before
    assert stats["mempalace"].ignored_sessions >= 1  # 元データのあるセッションは mempalace 由来を採らない


def test_rebuild_is_repeatable(live, tmp_path: Path):
    _, archive = live
    a, b = connect(tmp_path / "a.db"), connect(tmp_path / "b.db")
    rebuild(archive, a)
    rebuild(archive, b)
    assert _snapshot(a) == _snapshot(b)
    again = rebuild(archive, a)  # 同じ DB にもう一度流しても変わらない
    assert sum(s.turns_added for s in again.values()) == 0


def test_search_works_on_rebuilt_index(live, tmp_path: Path):
    from kioku.search import search

    _, archive = live
    target = connect(tmp_path / "rebuilt.db")
    rebuild(archive, target)
    assert search(target, "禁止") and search(target, "認証")


def test_rebuild_does_not_depend_on_ingest_order(kioku, cc_file: Path, ui_db: Path, tmp_path: Path):
    """元データを先に取り込んでも、mempalace を先に取り込んでも、題や発話は同じになる。"""
    con, archive = kioku
    ingest_claude_code(con, archive, [cc_file])
    ingest_mempalace(con, archive, ui_db)
    other = connect(tmp_path / "other.db")
    from kioku.archive import Archive

    other_archive = Archive(tmp_path / "other-archive")
    ingest_mempalace(other, other_archive, ui_db)
    ingest_claude_code(other, other_archive, [cc_file])
    a = {k: v for k, v in _snapshot(con).items() if k != "ingested"}
    b = {k: v for k, v in _snapshot(other).items() if k != "ingested"}
    assert a == b


def test_rebuild_update_adds_only_the_difference(live, tmp_path: Path, monkeypatch, capsys):
    """サーバーを移すとき：既にある索引（埋め込みつき）に、保管庫の差分だけを足す。"""
    import kioku
    from kioku import embed

    con, archive = live
    copy = tmp_path / "other-home"
    copy.mkdir()
    (copy / "archive").symlink_to(archive.root)  # 移行先から、コピーした保管庫が見える状態
    # 古い状態（まだ ui.db の KG を取り込む前）の索引を別の場所に作り、埋め込みを入れておく
    target = connect(copy / "kioku.db")
    rebuild(archive, target)
    embed.embed_pending(target, FakeEmbedder())
    chunks = target.execute("SELECT count(*) FROM chunk").fetchone()[0]
    assert chunks > 0
    target.close()
    # 保管庫に新しい会話と KG の事件が増える
    from kioku import kg
    from kioku.kgevents import EventLog

    kg.add_fact(con, EventLog(archive.root), "kioku", "decided_to_use", "homesrv", valid_from="2026-11-18")
    extra = tmp_path / "extra.jsonl"
    extra.write_text(json.dumps({"type": "user", "sessionId": "44444444-4444-4444-4444-444444444444", "cwd": "/x",
                                 "timestamp": "2026-11-18T00:00:00Z", "message": {"role": "user", "content": "新しい会話です"}}) + "\n")
    ingest_claude_code(con, archive, [extra])
    monkeypatch.setenv("KIOKU_HOME", str(copy))
    assert kioku.main(["rebuild", "--update"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["claude_code"]["turns_added"] == 1  # 新しい会話の分だけ
    again = connect(copy / "kioku.db")
    assert again.execute("SELECT count(*) FROM chunk").fetchone()[0] == chunks  # 埋め込みは残っている
    assert again.execute("SELECT count(*) FROM fact WHERE id LIKE 'k_%'").fetchone()[0] == 1  # KG の新しい事件も入った
    # --update は既にある索引にだけ使える。無ければ断り、--update なしで既にあれば断る
    monkeypatch.setenv("KIOKU_HOME", str(tmp_path / "empty"))
    with pytest.raises(SystemExit, match="--update"):
        kioku.main(["rebuild", "--update"])
    monkeypatch.setenv("KIOKU_HOME", str(copy))
    with pytest.raises(SystemExit, match="既にある"):
        kioku.main(["rebuild", "--into", str(copy / "kioku.db")])
