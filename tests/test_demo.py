"""公開用のデモデータ（kioku.demo）の試験。LLM も外部も使わない。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kioku import current, demo
from kioku.config import Settings
from kioku.server import create_app
from kioku.store import connect

NOW = datetime(2026, 11, 28, 12, 0)
PAGES = ("/ui/", "/ui/sessions", "/ui/search?q=pg_trgm", "/ui/topics", "/ui/topics/kotatsu", "/ui/overview", "/ui/notes",
         "/ui/calendar", "/ui/health")


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    s = Settings(home=tmp_path / "demo-home")
    demo.build(s, now=NOW)
    return s


def test_demo_has_the_story_the_screens_show(settings: Settings):
    con = connect(settings.db_path)
    closed = {r["closed_as"] for r in con.execute("SELECT closed_as FROM claim WHERE valid_to IS NOT NULL")}
    assert closed == {"update", "resolve", "review_resolved", "review_obsolete"}
    rows = current.status_rows(con, NOW)
    status = {r["name"]: r["status"] for k in ("project", "machine") for r in rows[k]}
    assert status["kotatsu"] == "active" and status["starlog"] == "stalled"  # 止まった対象には未解決が残る
    view = current.view(con, "kotatsu")
    assert any("10MB" in c["text"] for c in view["current"]) and not any("5MB まで" in c["text"] for c in view["current"])
    assert view["summary"]["what"].startswith("レシピ共有")
    assert len(current.graph_elements(con)) > 0  # 関係図に線が出る


def test_demo_refuses_a_non_empty_target_and_the_real_home(settings: Settings, tmp_path: Path):
    with pytest.raises(SystemExit):
        demo.build(settings, now=NOW)
    demo.build(settings, now=NOW, force=True)
    with pytest.raises(SystemExit):
        demo.build(Settings(home=Path.home() / ".kioku"), now=NOW)


def test_demo_screens_render(settings: Settings):
    with TestClient(create_app(settings)) as c:
        token = settings.token_path.read_text().strip()
        c.post("/ui/login", data={"token": token}, follow_redirects=False)
        for path in PAGES:
            r = c.get(path)
            assert r.status_code == 200, path
        assert "kotatsu" in c.get("/ui/overview").text


def test_demo_has_no_kg_and_screens_do_not_mention_it(settings: Settings):
    con = connect(settings.db_path)
    assert con.execute("SELECT count(*) FROM fact").fetchone()[0] == 0
    with TestClient(create_app(settings)) as c:
        token = settings.token_path.read_text().strip()
        c.post("/ui/login", data={"token": token}, follow_redirects=False)
        for path in ("/ui/", "/ui/overview", "/ui/sessions/demo-s04", "/ui/health"):
            assert "KG" not in c.get(path).text, path


def test_topic_page_graphs(settings: Settings):
    con = connect(settings.db_path)
    ego = current.topic_graph(con, "kotatsu")
    nodes = {e["data"]["label"]: e["data"] for e in ego if "source" not in e["data"]}
    assert nodes["kotatsu"]["center"] == 1 and {"nas-mini", "Caddy", "PostgreSQL"} <= set(nodes)
    assert all(e["data"]["count"] >= 1 for e in ego if "source" in e["data"])
    t = current.resolve(con, "kotatsu")[0]
    tl = current.change_chains(con, t["id"], now=NOW)
    firsts = [[r["text"] for r in c] for c in tl["chains"]]
    assert firsts[0][0].startswith("メール送信の本番設定") and firsts[1] == ["画像は 1 枚 5MB まで", "画像は 1 枚 10MB まで（スマホの写真が 5MB を超えるため）"]
    old, new = tl["chains"][1]
    assert old["how"] == "置き換わった" and not old["live"] and new["live"] and new["left"] + new["width"] == 100  # 今も有効なら右端まで
    assert old["left"] < new["left"] and abs(old["left"] + old["width"] - new["left"]) < 1  # 古い棒が終わった所から新しい棒が始まる
    assert tl["ticks"] and tl["end"] == NOW.strftime("%Y-%m-%d")
    nas = current.resolve(con, "nas-mini")[0]
    assert {r["how"] for c in current.change_chains(con, nas["id"], now=NOW)["chains"] for r in c if r["how"]} >= {"片付いた（整理）", "前提が無くなった（整理）"}
    assert current.topic_graph(con, "存在しない") is None


def test_topic_page_graph_apis(settings: Settings):
    with TestClient(create_app(settings)) as c:
        c.post("/ui/login", data={"token": settings.token_path.read_text().strip()}, follow_redirects=False)
        page = c.get("/ui/topics/kotatsu").text
        assert 'class="gantt"' in page and "画像は 1 枚 10MB" in page and "/ui/api/graph/topic/kotatsu" in page
        assert c.get("/ui/api/graph/topic/kotatsu").json()["elements"]
        assert c.get("/ui/api/graph/topic/nope").status_code == 404
        overview = c.get("/ui/overview").text
        assert overview.index("全体の関係図") < overview.index("プロジェクト（")  # 関係図はページの上部
