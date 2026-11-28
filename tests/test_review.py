"""対象ごとの整理（kioku.review、§5.9 の R7）の試験。Claude は偽物。"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from kioku import claims, episodes, links, review, topics
from kioku.store import connect

NOW = datetime(2026, 11, 28, 12, 0).astimezone()


class FakeBackend:
    model = "claude-test"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[str] = []

    def complete(self, system, user):
        self.calls.append(user)
        r = self.replies.pop(0)
        return (r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)), {}


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "k.db")
    episodes.ensure_schema(c)
    topics.ensure_schema(c)
    links.ensure_schema(c)
    review.ensure_schema(c)
    c.execute("INSERT INTO topic(id, name, key, kind, sessions) VALUES (1, 'hibi', 'hibi', 'project', 5)")
    for i, day in enumerate(["2026-09-01", "2026-10-01", "2026-11-01", "2026-11-20", "2026-11-27"], start=1):
        c.execute("INSERT INTO episode(session_id, generator, input_key, title, one_line, sections, first_ts, last_ts, parts, created_at)"
                  " VALUES (?, 'g', 'k', ?, '一行', '{}', ?, ?, 1, ?)", (f"s{i}", f"会話 {i}", day, day, day))
        c.execute("INSERT INTO episode_topic VALUES (?, 1)", (f"s{i}",))
    rows = [  # 古い順に c1〜c5
        ("k-open", "s1", "extracted", "open", "Teams の取り込みは保留", "2026-09-01T10:00:00"),
        ("k-old", "s2", "extracted", "decision", "通知はメールで送る", "2026-10-01T10:00:00"),
        ("k-explicit", "s2", "explicit", "constraint", "秘密は書かない", "2026-10-01T11:00:00"),
        ("k-new", "s4", "extracted", "decision", "通知は Slack で送る", "2026-11-20T10:00:00"),
        ("k-event", "s5", "extracted", "event", "Teams の取り込みを作った", "2026-11-27T10:00:00"),
    ]
    for key, sid, origin, kind, text, at in rows:
        cur = c.execute("INSERT INTO claim(session_id, origin, type, text, observed_at, names, generator, key)"
                        " VALUES (?, ?, ?, ?, ?, '[]', 'g', ?)", (sid, origin, kind, text, at, key))
        c.execute("INSERT INTO claim_topic VALUES (?, 1)", (cur.lastrowid,))
    c.commit()
    yield c
    c.close()


def _reply(close):
    now = [{"text": "通知は Slack", "from": ["c4"]}, {"text": "出典なし", "from": []}, {"text": "閉じる記述から", "from": ["c2"]},
           {"text": "範囲外", "from": ["c99"]}]
    return {"close": close, "summary": {"what": {"text": "メールとカレンダーのアシスタント", "from": ["c3"]}, "now": now}}


GOOD = [
    {"id": "c1", "as": "resolved", "by": "c5", "confidence": 0.9, "reason": "作った"},
    {"id": "c2", "as": "superseded", "by": "c4", "confidence": 0.95, "reason": "Slack に変えた"},
]


def test_review_proposes_checked_closures_and_applies_them_only_when_enabled(con, tmp_path, monkeypatch):
    cache = episodes.StepCache(tmp_path / "r.jsonl")
    bad = [
        {"id": "c4", "as": "superseded", "by": "c2", "confidence": 0.9, "reason": "根拠が前"},
        {"id": "c3", "as": "obsolete", "by": "s1", "confidence": 0.9, "reason": "明示の記述を会話で閉じる"},
        {"id": "c5", "as": "obsolete", "by": "s1", "confidence": 0.9, "reason": "出来事は閉じない"},
        {"id": "c9", "as": "obsolete", "by": "c1", "confidence": 0.9, "reason": "番号が範囲外"},
    ]
    backend = FakeBackend(["壊れた", _reply(GOOD + bad)])  # 形が崩れたら 1 回だけやり直す
    stats = review.run(con, backend, cache, now=lambda: NOW)
    assert (stats.reviewed, stats.calls, stats.proposed) == (1, 2, 5)  # 範囲外の番号は形の段階で落ちる
    assert "[c1] 2026-09-01 open: Teams の取り込みは保留（会話: 会話 1）" in backend.calls[0]
    pstats = review.Stats()
    props = review.proposals(con, cache, "claude-test", pstats)
    assert {p["key"]: p["apply"] for p in props} == {"k-open": True, "k-old": True, "k-explicit": False}
    assert pstats.rejected == {"evidence_not_later": 1, "not_closable": 1, "low_confidence_or_authority": 1}

    link_cache = episodes.StepCache(tmp_path / "l.jsonl")
    monkeypatch.setattr(review, "ENABLED", False)
    monkeypatch.setattr(review, "DEFAULT_MODEL", "claude-test")
    links.apply(con, link_cache, "claude-test", review_cache=cache)
    assert con.execute("SELECT count(*) FROM claim WHERE valid_to IS NOT NULL").fetchone()[0] == 0  # ENABLED でなければ当てない

    monkeypatch.setattr(review, "ENABLED", True)
    monkeypatch.setattr(review, "DEFAULT_MODEL", "claude-test")
    links.apply(con, link_cache, "claude-test", review_cache=cache)
    closed = {r["key"]: (r["closed_as"], r["closed_by"], r["valid_to"]) for r in con.execute("SELECT * FROM claim WHERE valid_to IS NOT NULL")}
    assert closed == {"k-open": ("review_resolved", "k-event", "2026-11-27T10:00:00"),
                      "k-old": ("review_superseded", "k-new", "2026-11-20T10:00:00")}
    assert review.summary_for(con, "hibi") is not None  # この試験では全部の記述が閉じる案に入るので、まとめの文は残らない
    # 作り直しても同じ閉じになり、整理で閉じた記述も入力に残るので、呼び直さない
    links.apply(con, link_cache, "claude-test", review_cache=cache)
    assert review.run(con, FakeBackend([]), cache, now=lambda: NOW).cached == 1


def test_owner_confirmed_claims_are_not_closed_by_review(con, tmp_path, monkeypatch):
    cache = episodes.StepCache(tmp_path / "r.jsonl")
    review.run(con, FakeBackend([_reply(GOOD)]), cache, now=lambda: NOW)
    con.execute("CREATE TABLE IF NOT EXISTS correction(note_id TEXT PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL,"
                " target_type TEXT, target_text TEXT, target_names TEXT, text TEXT, created_at TEXT NOT NULL)")
    con.execute("INSERT INTO correction VALUES ('n1', 'k-old', 'confirmed', 'decision', '', '[]', NULL, '2026-11-25T00:00:00')")
    monkeypatch.setattr(review, "ENABLED", True)
    monkeypatch.setattr(review, "DEFAULT_MODEL", "claude-test")
    stats = review.apply_cached(con, cache)
    assert stats.closed == 1 and stats.rejected.get("owner_confirmed") == 1
    assert con.execute("SELECT valid_to FROM claim WHERE key = 'k-old'").fetchone()[0] is None


def test_summary_keeps_only_cited_sentences():
    out = review.normalize(_reply(GOOD), 5, 5)
    assert out["summary"]["now"] == ["通知は Slack"]  # 出典なし・閉じる記述・範囲外の文は捨てる
    assert out["summary"]["what"] == "メールとカレンダーのアシスタント"
