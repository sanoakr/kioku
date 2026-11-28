"""記述（kioku.claims、§5.6・段階 R3）の試験。記述は要約の項目・ノート・事実から作る（LLM は使わない）。"""
from __future__ import annotations

import json

import pytest

from kioku import claims, episodes, topics
from kioku.archive import Archive
from kioku.models import Role, Session, Source, Turn
from kioku.notes import add_note
from kioku.store import connect, ingest_session

T0, T1, T2 = "2026-11-20T10:00:00", "2026-11-20T10:05:00", "2026-11-20T11:00:00"


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "kioku.db")
    yield c
    c.close()


def _session(con, sid, texts, sections, times=None, source=Source.CLAUDE_CODE):
    times = times or [T0] * len(texts)
    turns = [Turn(Role.USER if i % 2 == 0 else Role.ASSISTANT, t, times[i], f"L{i}") for i, t in enumerate(texts)]
    ingest_session(con, Session(id=sid, source=source, project="git-kioku", title="題", turns=turns), "blob")
    episodes.ensure_schema(con)
    full = {k: sections.get(k, []) for k in episodes.SECTIONS}
    con.execute("INSERT OR REPLACE INTO episode VALUES (?, 'episode-v4/m', 'k', '題', '一行', ?, ?, ?, 1, 1, 'now')",
                (sid, json.dumps(full, ensure_ascii=False), times[0], times[-1]))
    con.commit()


def test_summary_items_become_claims_with_a_source_turn(con):
    _session(con, "s1", ["kioku の要約のモデルは qwen3.8:27b にしてください", "qwen3.8:27b に替えました。全件を作り直します", "評価はあとで"],
             {"decisions": ["kioku の要約のモデルを qwen3.8:27b にした"], "open": ["評価はあとでやる"], "done": ["全件を作り直した"],
              "learned": ["まったく関係のない話"]}, times=[T0, T1, T2])
    stats = claims.Stats()
    assert claims.build(con, stats) == 4
    got = {c["type"]: c for c in claims.for_session(con, "s1")}
    d = got["decision"]
    assert d["origin"] == "extracted" and d["seq"] == 0 and d["speaker"] == "user" and d["observed_at"] == T0
    assert "qwen3.8:27b" in d["quote"] and d["generator"] == f"{claims.GENERATOR}/episode-v4/m"
    assert got["event"]["seq"] == 1 and got["event"]["observed_at"] == T1
    assert got["open"]["observed_at"] == T2  # 未解決は会話の終わりの時点の状態
    assert got["learned"]["turn_id"] is None and stats.without_source_turn == 1  # 重なる発話が無ければ出典の発話なし
    # 作り直しても同じ
    assert claims.build(con) == 4 and len(claims.for_session(con, "s1")) == 4


def test_claims_link_to_session_topics_named_in_the_text_and_survive_topic_rebuild(con, tmp_path):
    _session(con, "s1", ["kioku の要約を作る", "はい"], {"decisions": ["Kioku の要約は毎晩作る"], "open": ["homesrv の設定を見直す"]})

    class TopicLLM:
        model = "fake"

        def chat_json(self, system, user, schema):
            return {"topics": [{"name": "kioku", "kind": "project"}, {"name": "example-host", "kind": "machine"}]}

    tcache = episodes.StepCache(tmp_path / "t.jsonl")
    topics.run(con, TopicLLM(), None, tcache)
    claims.build(con)
    tid = topics.find(con, "kioku")["id"]
    assert [c["text"] for c in claims.for_topic(con, tid)] == ["Kioku の要約は毎晩作る"]  # 表記の差は無視して名前を探す
    assert claims.for_topic(con, topics.find(con, "example-host")["id"]) == []  # 文に名前が無い対象には結ばない
    topics.build(con, tcache, "fake")  # 対象の番号が変わっても、つながりは付け直される
    assert len(claims.for_topic(con, topics.find(con, "kioku")["id"])) == 1


def test_memory_summaries_are_imported(con):
    _session(con, "claude-memory-x", ["メモリ 1", "メモリ 2"], {"learned": ["オーナーは fish を使う"]}, source=Source.CLAUDE_AI)
    claims.build(con)
    assert [c["origin"] for c in claims.for_session(con, "claude-memory-x")] == ["imported"]


def test_notes_become_explicit_claims_without_llm(con, tmp_path):
    archive = Archive(tmp_path / "archive")
    body = "2026-11-21 の決定。\n\n- 要約は qwen3.8:27b で作る\n  - 理由：要約の点が最も高い\n- 対象は会話の原本だけから作る\n"
    first = add_note(con, archive, "kioku のモデル", body, kind="decision", tags=["kioku"])
    old = add_note(con, archive, "古いメモ", "- 古い", kind="memo", tags=["kioku"])
    add_note(con, archive, "新しいメモ", "- 新しい", kind="memo", tags=["kioku"], supersedes=old["id"])
    got = [c for c in claims._explicit(con) if c["session_id"] == first["id"]]
    assert [c["text"] for c in got] == ["要約は qwen3.8:27b で作る。理由：要約の点が最も高い。", "対象は会話の原本だけから作る。"]
    assert all(c["origin"] == "explicit" and c["type"] == "decision" and c["names"] == ["kioku"] for c in got)
    texts = [c["text"] for c in claims._explicit(con)]
    assert "新しい。" in texts and "古い。" not in texts  # 置き換えられたノートは使わない


def test_best_source_prefers_the_later_turn_on_ties_and_snippet_finds_the_overlap():
    rows = [{"seq": i, "text": t} for i, t in enumerate(["A を B にする", "A を B にする"])]
    turns = [(r, claims.bigrams(r["text"])) for r in rows]
    best, score = claims.best_source("A を B にする", turns)
    assert best["seq"] == 1 and score == 1.0
    text = "前置き" * 50 + "kioku の要約は qwen3.8:27b にする" + "後ろ" * 50
    assert "qwen3.8:27b" in claims.snippet("kioku の要約は qwen3.8:27b", text, width=40)


def test_decision_sources_prefer_owner_turns():
    rows = [{"seq": 0, "role": "user", "text": "B 案で進めてください"},
            {"seq": 1, "role": "assistant", "text": "A 案と B 案があります。B 案で進める場合は設定を変えます。A 案なら何もしません"}]
    turns = [(r, claims.bigrams(r["text"])) for r in rows]
    assert claims.source_for("decision", "B 案で進める", turns)[0]["seq"] == 0
    assert claims.source_for("event", "B 案で進める場合は設定を変えます", turns)[0]["seq"] == 1
