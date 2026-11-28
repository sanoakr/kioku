from datetime import datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kioku import context, kg, notes
from kioku.archive import Archive
from kioku.config import Settings
from kioku.kgevents import EventLog
from kioku.models import Role, Session, Source, Turn
from kioku.server import create_app
from kioku.store import connect, ingest_session

CWD = "/Users/someone/git/kioku"
PROJECT = "git-kioku"


@pytest.fixture()
def env(tmp_path: Path):
    con = connect(tmp_path / "k.db")
    return con, Archive(tmp_path / "archive"), EventLog(tmp_path / "archive")


def _diary(con, archive, title: str, when: str, decisions: list[str], open_items: list[str], project: str = PROJECT) -> None:
    body = notes.diary_body({"did": ["検索を直した"], "decisions": decisions, "learned": ["学び"], "open": open_items}, "s-1")
    notes.add_note(con, archive, f"{project}: {title}", body, "diary", ["auto-summarized"], project, now=datetime.fromisoformat(when))


def test_project_for_cwd_matches_the_claude_code_log_directory():
    assert context.project_for_cwd(CWD) == PROJECT
    assert context.project_for_cwd("/Users/someone") == "~"


def test_build_collects_diaries_decisions_and_sessions_but_not_kg_facts(env):
    con, archive, log = env
    _diary(con, archive, "古い日誌", "2026-11-18T10:00:00", ["古い決定"], ["古い宿題"])
    _diary(con, archive, "新しい日誌", "2026-11-20T10:00:00", ["スレッドごとに接続を開く"], ["日誌の本稼働を確かめる"])
    _diary(con, archive, "別のプロジェクト", "2026-11-20T11:00:00", ["関係ない決定"], [], project="other")
    notes.add_note(con, archive, "MemPalace を読み取り専用にした", "理由", "decision", None, PROJECT, now=datetime(2026, 11, 20, 12))
    kg.add_fact(con, log, "kioku", "decided_to_use", "sqlite-vec")
    kg.add_fact(con, log, "kioku", "runs_on", "homesrv")
    ingest_session(con, Session(id="cc-1", source=Source.CLAUDE_CODE, project=PROJECT, title="UI の検索を直す",
                                turns=[Turn(Role.USER, "検索", "2026-11-19T09:00:00", "L0"),
                                       Turn(Role.ASSISTANT, "直します", "2026-11-19T09:00:01", "L1")]), "blob")
    con.commit()
    text = context.build(con, CWD)
    assert text.startswith("## kioku の引き継ぎ（プロジェクト: git-kioku）")
    # 新しい日誌が先。決めたこと・未解決を取り出す
    assert text.index("新しい日誌") < text.index("古い日誌")
    assert "決めたこと: スレッドごとに接続を開く" in text and "未解決: 日誌の本稼働を確かめる" in text
    assert "関係ない決定" not in text  # 他のプロジェクトは入れない
    assert "MemPalace を読み取り専用にした" in text
    # mempalace から移した KG は引き継ぎに入れない（対象が無くても）
    assert "KG の事実" not in text and "sqlite-vec" not in text
    assert "UI の検索を直す（cc-1）" in text
    assert len(text) <= context.CONTEXT_MAX_CHARS


def test_build_is_empty_without_material_and_stays_within_the_limit(env, monkeypatch):
    con, archive, _ = env
    assert context.build(con, "/Users/someone/nothing") == ""
    for i in range(6):
        _diary(con, archive, f"日誌 {i}", f"2026-11-1{i}T10:00:00", ["長い決定" * 40] * 3, ["長い宿題" * 40] * 3)
    monkeypatch.setattr(context, "CONTEXT_MAX_CHARS", 400)
    assert len(context.build(con, CWD)) <= 400


def test_context_endpoint_requires_token_and_absolute_cwd(tmp_path: Path):
    settings = Settings(home=tmp_path / "home")
    with TestClient(create_app(settings)) as c:
        token = settings.token_path.read_text().strip()
        h = {"Authorization": f"Bearer {token}"}
        assert c.get("/v1/context", params={"cwd": CWD}).status_code == 401
        assert c.get("/v1/context", params={"cwd": "relative/path"}, headers=h).status_code == 400
        r = c.get("/v1/context", params={"cwd": CWD}, headers=h)
        assert r.status_code == 200 and r.text == ""  # 材料が無ければ空


def test_untitled_sessions_use_the_summary_title(env):
    con, _, _ = env
    ingest_session(con, Session(id="cc-2", source=Source.CLAUDE_CODE, project=PROJECT, title=None,
                                turns=[Turn(Role.USER, "x", "2026-11-19T09:00:00", "L0"),
                                       Turn(Role.ASSISTANT, "y", "2026-11-19T09:00:01", "L1")]), "blob")
    ingest_session(con, Session(id="cc-empty", source=Source.CLAUDE_CODE, project=PROJECT, title=None,
                                turns=[Turn(Role.USER, "<command-name>/clear</command-name>", "2026-11-21T09:00:00", "L0")]), "blob2")
    con.execute("INSERT INTO episode VALUES ('cc-2', 'g', 'k', '要約の題', '一行', '{}', NULL, NULL, NULL, 1, '2026-11-20')")
    con.commit()
    text = context.build(con, CWD)
    assert "要約の題（cc-2）" in text and "cc-empty" not in text  # 中身の無い会話は出さない


def test_build_uses_the_project_topic_instead_of_kg(env):
    from kioku import claims, topics

    con, archive, log = env
    kg.add_fact(con, log, "kioku", "runs_on", "homesrv")
    topics.ensure_schema(con)
    claims.ensure_schema(con)
    con.execute("INSERT INTO topic(id, name, key, kind, sessions) VALUES (1, 'kioku', 'kioku', 'project', 3)")
    con.execute("INSERT INTO topic_name VALUES ('kioku', 1, 3)")
    today = datetime.now().strftime("%Y-%m-%d")
    for i, (kind, text) in enumerate([("state", "サーバーは home-server で動く"), ("constraint", "秘密情報は書かない"), ("open", "未解決は出さない")]):
        cur = con.execute("INSERT INTO claim(session_id, origin, type, text, observed_at, names, generator, key)"
                          " VALUES ('cc-1', 'extracted', ?, ?, ?, '[]', 'g', ?)", (kind, text, today, f"k{i}"))
        con.execute("INSERT INTO claim_topic VALUES (?, 1)", (cur.lastrowid,))
    con.commit()
    text = context.build(con, CWD)
    assert "### 対象の現在（kioku）" in text and "KG の事実" not in text and "homesrv" not in text
    assert text.index("制約: 秘密情報は書かない") < text.index("状態: サーバーは home-server で動く")  # 制約を先に
    assert "未解決は出さない" not in text
