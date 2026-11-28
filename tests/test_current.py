"""対象のいま（kioku.current、§5.9 の R5）の試験。"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from kioku import claims, current, episodes, topics
from kioku.store import connect

NOW = datetime(2026, 11, 28, 12, 0)


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "k.db")
    episodes.ensure_schema(c)
    topics.ensure_schema(c)
    claims.ensure_schema(c)
    c.execute("INSERT INTO topic(id, name, key, kind, sessions, first_ts, last_ts) VALUES (1, 'hibi', 'hibi', 'project', 5, '2026-08-01', '2026-11-27')")
    c.execute("INSERT INTO topic(id, name, key, kind, sessions, first_ts, last_ts) VALUES (2, 'home-server', 'home-server', 'machine', 3, '2026-08-01', '2026-11-27')")
    c.executemany("INSERT INTO topic_name VALUES (?, ?, ?)", [("hibi", 1, 5), ("ひび", 1, 1), ("home-server", 2, 3)])
    # 会話 s1〜s5（s5 が新しい）。直近 3 会話は s3〜s5
    for i, day in enumerate(["2026-08-01", "2026-08-10", "2026-09-01", "2026-09-10", "2026-11-27"], start=1):
        c.execute("INSERT INTO episode(session_id, generator, input_key, title, one_line, sections, first_ts, last_ts, parts, created_at)"
                  " VALUES (?, 'g', 'k', ?, '一行', '{}', ?, ?, 1, ?)", (f"s{i}", f"会話 {i}", day, day, day))
        c.execute("INSERT INTO episode_topic VALUES (?, 1)", (f"s{i}",))
        c.execute("INSERT INTO session(id, source, project, title, started_at) VALUES (?, 'claude_code', 'dev-hibi', ?, ?)", (f"s{i}", f"会話 {i}", day))
    c.execute("INSERT INTO episode_topic VALUES ('s5', 2)")
    rows = [  # (鍵, 会話, 種類, 文, 日付, 閉じた日)
        ("old-decision", "s1", "decision", "古い決定", "2026-08-01", None),
        ("old-constraint", "s1", "constraint", "古い制約", "2026-08-01", None),
        ("old-open", "s2", "open", "古い未解決", "2026-08-10", None),
        ("recent-session", "s3", "state", "直近の会話の状態", "2026-09-01", None),
        ("fresh-open", "s5", "open", "新しい未解決", "2026-11-27", None),
        ("closed", "s5", "decision", "閉じた決定", "2026-11-27", "2026-11-27"),
    ]
    for key, sid, kind, text, day, closed in rows:
        cur = c.execute("INSERT INTO claim(session_id, origin, type, text, observed_at, names, generator, key, valid_to)"
                        " VALUES (?, 'extracted', ?, ?, ?, '[]', 'g', ?, ?)", (sid, kind, text, day, key, closed))
        c.execute("INSERT INTO claim_topic VALUES (?, 1)", (cur.lastrowid,))
    c.commit()
    yield c
    c.close()


def test_view_shows_live_claims_and_counts_old_ones(con):
    v = current.view(con, "ひび", now=NOW)  # 別名でも引ける
    assert v["topic"]["name"] == "hibi" and v["topic"]["aliases"] == ["ひび"]
    assert [c["key"] for c in v["current"]] == ["old-constraint", "recent-session"]  # 制約は古くても出す。種類の順
    assert [c["key"] for c in v["open"]] == ["fresh-open"]
    assert v["hidden_old"] == 2  # 古い決定と古い未解決（閉じた記述は数えない）
    assert v["recent_sessions"][0]["session_id"] == "s5" and v["related"][0]["name"] == "home-server"
    full = current.view(con, "hibi", include_old=True, now=NOW)
    assert {c["key"] for c in full["current"] + full["open"]} == {"old-decision", "old-constraint", "old-open", "recent-session", "fresh-open"}
    assert full["hidden_old"] == 0


def test_view_returns_candidates_instead_of_guessing(con):
    v = current.view(con, "hib", now=NOW)
    assert "error" in v and [c["name"] for c in v["candidates"]] == ["hibi"]
    assert "candidates" not in current.view(con, "存在しない", now=NOW)


def test_view_limits_each_section(con, monkeypatch):
    monkeypatch.setattr(current, "ITEM_LIMIT", 1)
    v = current.view(con, "hibi", include_old=True, now=NOW)
    assert len(v["current"]) == 1 and v["more"]["current"] == 2
    json.dumps(v, ensure_ascii=False)  # MCP で返せる形
