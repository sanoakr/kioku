"""日誌を会話の要約として使う（検索結果・セッションの画面・ノートの画面）。"""
from datetime import datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kioku import notes, tools
from kioku.archive import Archive
from kioku.config import Settings
from kioku.models import Role, Session, Source, Turn
from kioku.rebuild import rebuild
from kioku.server import create_app
from kioku.store import connect, ingest_session

SID = "cc-summary-1"


def _session(con, sid: str = SID, text: str = "検索結果が表示されない不具合を直す") -> None:
    ingest_session(con, Session(id=sid, source=Source.CLAUDE_CODE, project="git-kioku", title="UI の検索",
                                turns=[Turn(Role.USER, text, "2026-11-19T09:00:00", "L0")]), "blob")
    con.commit()


def _diary(con, archive, sid: str = SID, title: str = "検索の修正", did=("接続をスレッドごとに開いた",), explicit: bool = True,
           when: str = "2026-11-20T10:00:00", supersedes: str | None = None) -> dict:
    body = notes.diary_body({"did": list(did), "decisions": ["語彙検索は残す"], "learned": ["sqlite3 はスレッドに縛られる"],
                    "open": ["回帰テストを足す"]}, sid)
    return notes.add_note(con, archive, f"git-kioku: {title}", body, "diary", ["auto-summarized"], "git-kioku",
                          supersedes=supersedes, now=datetime.fromisoformat(when), source_session=sid if explicit else None)


@pytest.fixture()
def env(tmp_path: Path):
    con = connect(tmp_path / "k.db")
    return con, Archive(tmp_path / "archive"), tmp_path


def test_source_session_is_recorded_or_read_from_the_body(env):
    con, archive, _ = env
    a = _diary(con, archive, "s-explicit")
    b = _diary(con, archive, "s-from-body", explicit=False)  # 項目が無い古い日誌は本文の「元の会話」から読む
    got = dict(con.execute("SELECT id, source_session FROM note").fetchall())
    assert got[a["id"]] == "s-explicit" and got[b["id"]] == "s-from-body"
    memo = notes.add_note(con, archive, "メモ", "元の会話: x とは関係ない", "memo")
    assert con.execute("SELECT source_session FROM note WHERE id = ?", (memo["id"],)).fetchone()[0] is None


def test_summary_uses_the_latest_uncorrected_diary(env):
    con, archive, _ = env
    old = _diary(con, archive, title="初版", when="2026-11-20T10:00:00")
    _diary(con, archive, title="訂正版", did=("直した内容",), when="2026-11-20T11:00:00", supersedes=old["id"])
    sm = notes.session_summaries(con, [SID, "missing"])
    assert list(sm) == [SID] and sm[SID]["title"] == "訂正版" and sm[SID]["did"] == ["直した内容"]
    assert sm[SID]["decisions"] == ["語彙検索は残す"] and sm[SID]["open"] == ["回帰テストを足す"]


def test_rebuild_reproduces_source_sessions(env):
    con, archive, tmp_path = env
    _diary(con, archive, "s-explicit")
    _diary(con, archive, "s-from-body", explicit=False)
    target = connect(tmp_path / "rebuilt.db")
    rebuild(archive, target)
    q = "SELECT id, source_session FROM note ORDER BY id"
    assert [tuple(r) for r in target.execute(q)] == [tuple(r) for r in con.execute(q)]


def test_search_results_carry_the_summary(tmp_path: Path):
    settings = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9")
    con = connect(settings.db_path)
    _session(con)
    _diary(con, Archive(settings.archive_dir))
    con.close()
    out = tools.search_sessions(settings, "不具合", mode="lex")
    hit = next(s for s in out["sessions"] if s["session_id"] == SID)
    assert hit["summary"]["title"] == "検索の修正" and hit["summary"]["did"] == ["接続をスレッドごとに開いた"]
    assert "learned" not in hit["summary"]  # 検索結果には、判断に要る項目だけ


def test_ui_shows_summaries_and_the_notes_page(tmp_path: Path):
    settings = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9", log_dir=tmp_path / "logs")
    con = connect(settings.db_path)
    _session(con)
    _diary(con, Archive(settings.archive_dir))
    notes.add_note(con, Archive(settings.archive_dir), "MemPalace を読み取り専用に", "理由はこう", "decision", None, "git-kioku")
    con.close()
    with TestClient(create_app(settings)) as c:
        token = settings.token_path.read_text().strip()
        c.post("/ui/login", content=f"token={token}", headers={"Content-Type": "application/x-www-form-urlencoded"})
        search = c.get("/ui/search", params={"q": "不具合", "mode": "lex"}).text
        assert "要約" in search and "検索の修正" in search
        page = c.get(f"/ui/sessions/{SID}").text
        assert "summary-card" in page and "sqlite3 はスレッドに縛られる" in page and "回帰テストを足す" in page
        notes_page = c.get("/ui/notes").text
        assert "検索の修正" in notes_page and "MemPalace を読み取り専用に" in notes_page and "元の会話を開く" in notes_page
        only = c.get("/ui/notes", params={"kind": "decision"}).text
        assert "MemPalace を読み取り専用に" in only and "検索の修正" not in only
