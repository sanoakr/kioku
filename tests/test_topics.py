"""会話の対象（kioku.topics、§5.6・段階 R2）の試験。LLM と埋め込みは偽物。"""
from __future__ import annotations

import json

import pytest

from kioku import episodes, topics
from kioku.models import Role, Session, Source, Turn
from kioku.store import connect, ingest_session


class FakeLLM:
    """取り出しは会話の題ごとに決めた対象を返す。まとめの判定は SAME の組だけ same。"""

    model = "fake"
    SAME = {frozenset({"Postgres", "PostgreSQL"})}

    def __init__(self, by_title: dict[str, list[dict]]):
        self.by_title = by_title
        self.calls: list[str] = []

    def chat_json(self, system, user, schema):
        self.calls.append(system)
        if system == topics.MERGE_SYSTEM:
            names = {line.split(": ", 1)[1].split("（")[0] for line in user.splitlines() if line.startswith("名前")}
            return {"relation": "same" if frozenset(names) in self.SAME else "different"}
        title = user.splitlines()[0].removeprefix("会話の題: ")
        return {"topics": self.by_title[title]}


class FakeEmbedder:
    model = "fake-embed"
    NEAR = {"Postgres": [1.0, 0.0, 0.0], "PostgreSQL": [0.99, 0.1, 0.0], "MySQL": [0.95, 0.0, 0.3]}

    def embed_documents(self, texts):
        return [self.NEAR.get(t, [0.0, 0.0, 1.0] if i % 2 else [0.0, 1.0, 0.0]) for i, t in enumerate(texts)]


def T(name, kind="software"):
    return {"name": name, "kind": kind}


TOPICS = {
    "題A": [T("myProj", "project"), T("Postgres")],
    "題B": [T("myproj", "project"), T("PostgreSQL"), T("MySQL")],
    "題C": [T("ｍｙＰｒｏｊ", "project"), T("homesrv", "machine")],
}


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "kioku.db")
    for i, title in enumerate(TOPICS):
        sid = f"s{i}"
        ts = f"2026-11-0{i + 1}T10:00:00"
        ingest_session(c, Session(id=sid, source=Source.CLAUDE_CODE, project="git-x", title=title,
                                  turns=[Turn(Role.USER, "a", ts, "L0"), Turn(Role.ASSISTANT, "b", ts, "L1")]), "blob")
        c.execute("INSERT INTO episode VALUES (?, 'g', 'k', ?, '一行', ?, ?, ?, 1, 1, 'now')",
                  (sid, title, json.dumps({k: [] for k in episodes.SECTIONS}), ts, ts))
    c.commit()
    yield c
    c.close()


def test_extract_merge_and_build_from_cache(con, tmp_path):
    cache = episodes.StepCache(tmp_path / "t.jsonl")
    llm = FakeLLM(TOPICS)
    stats = topics.run(con, llm, FakeEmbedder(), cache)
    assert stats.extracted == 3 and stats.errors == 0
    # 表記の差だけの名前（myProj / myproj / 全角）は判定なしでまとめ、似た名前は LLM が same と言ったものだけまとめる
    aj = topics.page(con, "myproj")
    assert aj["topic"]["sessions"] == 3 and aj["topic"]["kind"] == "project"
    assert [e["session_id"] for e in aj["timeline"]] == ["s2", "s1", "s0"]  # 新しい順
    pg = topics.find(con, "Postgres")
    assert pg is not None and pg["sessions"] == 2 and topics.find(con, "PostgreSQL")["id"] == pg["id"]
    assert topics.find(con, "MySQL")["id"] != pg["id"]
    assert stats.judged >= 2 and stats.merged_pairs == 1
    related = {r["name"] for r in aj["related"]}
    assert {"homesrv", "MySQL"} <= related
    assert {t["name"] for t in topics.for_sessions(con, ["s1"])["s1"]} >= {"MySQL"}
    # 2 回目は LLM を呼ばない
    again = FakeLLM(TOPICS)
    assert topics.run(con, again, FakeEmbedder(), cache).calls == 0 and again.calls == []
    # 表はキャッシュだけから作り直せる（LLM も埋め込みも使わない）
    before = topics.list_topics(con)
    con.execute("DELETE FROM topic")
    con.execute("DELETE FROM episode_topic")
    assert topics.build(con, episodes.StepCache(tmp_path / "t.jsonl"), "fake") == len(before)
    assert [(t["name"], t["sessions"]) for t in topics.list_topics(con)] == [(t["name"], t["sessions"]) for t in before]


def test_summary_change_re_extracts_only_that_session(con, tmp_path):
    cache = episodes.StepCache(tmp_path / "t.jsonl")
    topics.run(con, FakeLLM(TOPICS), None, cache)
    con.execute("UPDATE episode SET one_line = '変わった' WHERE session_id = 's0'")
    llm = FakeLLM(TOPICS)
    assert topics.run(con, llm, None, cache).extracted == 1 and len(llm.calls) == 1


def test_normalize_topics_drops_bad_names():
    out = topics.normalize_topics({"topics": [T("  Ollama  "), T("ollama"), T("x" * 50), T("a@example.com"),
                                              {"name": "Qwen", "kind": "変な種類"}, "not a dict"]})
    assert out == [T("Ollama"), T("Qwen", "concept")]
    assert topics.normalize_topics({"no": "topics"}) is None


def test_name_key_ignores_width_case_and_punctuation():
    assert topics.name_key("ＭＹ Proj") == topics.name_key("my-proj") == topics.name_key("myProj")
    assert topics.name_key("qwen3.8") != topics.name_key("qwen3.6")


def test_long_sessions_get_a_higher_limit_and_the_limit_is_in_the_prompt():
    assert topics.topics_limit(1) == topics.TOPICS_MAX and topics.topics_limit(topics.LONG_PARTS) == topics.TOPICS_MAX_LONG
    assert f"多くても {topics.TOPICS_MAX} 件" in topics.system_prompt_for(topics.TOPICS_MAX)
    many = {"topics": [T(f"名前{i}") for i in range(10)]}
    assert len(topics.normalize_topics(many, 5)) == 5
