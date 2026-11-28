"""4 段目: ホーム（作業台）、カレンダー、ジョブの印。"""
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kioku import episodes, jobs
from kioku.config import Settings
from kioku.models import Role, Session, Source, Turn
from kioku.server import create_app
from kioku.store import connect, ingest_session
from kioku.web import views

POST_HEADERS = {"Content-Type": "application/x-www-form-urlencoded", "X-Kioku-UI": "1", "Origin": "http://testserver"}
FACT = {"subject": "kioku", "predicate": "decided_to_use", "object": "sqlite-vec", "quote": "sqlite-vec を使う",
        "session_id": "s-1", "ref": "L0"}


@pytest.fixture()
def app(tmp_path: Path):
    settings = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9", log_dir=tmp_path / "logs")
    with TestClient(create_app(settings), follow_redirects=False) as c:
        token = settings.token_path.read_text().strip()
        c.post("/ui/login", content=f"token={token}", headers={"Content-Type": "application/x-www-form-urlencoded"})
        yield c, settings


class _FakeLLM:
    model = "fake"

    def __init__(self, open_items):
        self.open_items = open_items

    def chat_json(self, system, user, schema):
        return {"title": "作業", "one_line": "作業した", "done": ["やった"], "decisions": [], "learned": [], "open": self.open_items}


def _episode(con, sid: str, project: str, open_items: list[str], when: datetime) -> None:
    ts = when.replace(microsecond=0).isoformat()
    ingest_session(con, Session(id=sid, source=Source.CLAUDE_CODE, project=project, title="題",
                                turns=[Turn(Role.USER, f"質問 {sid}", ts, "L0"), Turn(Role.ASSISTANT, "答え", ts, "L1")]), "blob")
    con.commit()
    target = episodes.Target(sid, "題", project, 0, ts)
    episodes.summarize(con, _FakeLLM(open_items), episodes.StepCache(Path(con.execute("PRAGMA database_list").fetchone()[2]).parent / "c.jsonl"),
                       target, "episode-test", episodes.Stats(), lambda: when)


def test_home_shows_episodes_and_open_items_per_project(app):
    c, settings = app
    con = connect(settings.db_path)
    now = datetime.now()
    _episode(con, "e-1", "kioku", ["古い宿題"], now - timedelta(days=2))
    _episode(con, "e-2", "kioku", ["新しい宿題"], now - timedelta(days=1))
    _episode(con, "e-3", "myproj", ["採点を見直す"], now - timedelta(hours=3))
    _episode(con, "e-4", "old", ["昔の宿題"], now - timedelta(days=40))  # 14 日より前は出さない
    items = views.open_items_by_project(con, 14, 6, 3)
    assert [(p["project"], p["open"]) for p in items] == [("myproj", ["採点を見直す"]), ("kioku", ["新しい宿題"])]
    con.close()
    home = c.get("/ui/").text
    assert "新しい宿題" in home and "古い宿題" not in home and "昔の宿題" not in home and "採点を見直す" in home
    assert "最近の会話の要約" in home and "作業した" in home


def test_calendar_counts_sessions_and_notes(app):
    c, settings = app
    con = connect(settings.db_path)
    for i in range(3):
        ingest_session(con, Session(id=f"cal-{i}", source=Source.CLAUDE_CODE, project="p", title="t",
                                    turns=[Turn(Role.USER, "x", "2026-11-05T10:00:00", "L0")]), "blob")
    con.commit()
    cal = views.month_calendar(con, date(2026, 11, 1))
    days = {d["date"]: d for w in cal["weeks"] for d in w if d}
    assert len(days) == 30 and days["2026-11-05"]["sessions"] == 3 and days["2026-11-05"]["level"] == 2
    assert cal["weeks"][0][:5] == [None] * 5  # 2026-11-01 は日曜
    assert (cal["prev"], cal["next"]) == ("2026-10", "2026-12")
    con.close()
    page = c.get("/ui/calendar", params={"month": "2026-11"})
    assert page.status_code == 200 and "2026 年 11 月" in page.text and "since=2026-11-05&until=2026-11-05" in page.text
    assert c.get("/ui/calendar", params={"month": "bad"}).status_code == 200


def test_nav_marks_failed_jobs(app, monkeypatch):
    c, settings = app
    monkeypatch.setattr(jobs, "launchctl_last_exit", lambda label: 1 if label == "org.kioku.backup" else 0)
    settings.log_dir.mkdir(exist_ok=True)
    (settings.log_dir / "backup.out.log").write_text("x\n")
    home = c.get("/ui/").text
    assert "nav-alert" in home and "バックアップ（失敗）" in home
