"""会話ごとの要約（kioku.episodes、§5.6・段階 R1）の試験。LLM は偽物。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from kioku import context, episodes, notes
from kioku.models import Role, Session, Source, Turn
from kioku.store import connect, ingest_session
from kioku.transcript import CHUNK_CHARS

NOW = datetime(2026, 11, 21, 12, 0).astimezone()
OLD = (NOW - timedelta(days=1)).replace(tzinfo=None).isoformat(timespec="seconds")


class FakeLLM:
    model = "fake"

    def __init__(self, replies=None):
        self.calls: list[tuple[str, str]] = []
        self.replies = list(replies or [])

    def chat_json(self, system, user, schema):
        self.calls.append((system, user))
        if self.replies:
            return self.replies.pop(0)
        n = len(self.calls)
        return {"title": f"題 {n}", "one_line": f"一行 {n}", "done": [f"やった {n}"], "decisions": [["入れ子", "の配列"]],
                "learned": [], "open": [f"未解決 {n}"]}


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "kioku.db")
    yield c
    c.close()


def _session(con, sid: str, texts: list[str], ts: str = OLD, project: str = "git-kioku", source=Source.CLAUDE_CODE) -> None:
    turns = [Turn(Role.USER if i % 2 == 0 else Role.ASSISTANT, t, ts, f"L{i}") for i, t in enumerate(texts)]
    ingest_session(con, Session(id=sid, source=source, project=project, title="題", turns=turns), "blob")
    con.commit()


def _run(con, llm, cache, **kw):
    return episodes.run(con, llm, cache, now=lambda: NOW, **kw)


def test_short_session_is_summarized_and_shown_in_search_and_handoff(con, tmp_path):
    _session(con, "s1", ["kioku の要約を作る", "作りました"])
    cache = episodes.StepCache(tmp_path / "steps.jsonl")
    stats = _run(con, FakeLLM(), cache)
    assert (stats.written, stats.calls, stats.errors) == (1, 1, 0)
    e = episodes.for_sessions(con, ["s1"])["s1"]
    assert e["title"] == "題 1" and e["decisions"] == ["入れ子", "の配列"]  # 入れ子の配列は平らにする
    assert e["generator"] == f"{episodes.GENERATOR}/fake"
    sm = notes.session_summaries(con, ["s1"])["s1"]
    assert sm["kind"] == "episode" and sm["did"] == ["やった 1"] and sm["note_id"] is None
    text = context.build(con, "/Users/x/git/kioku")
    assert "直近の会話の要約" in text and "題 1" in text and "未解決: 未解決 1" in text
    # 2 回目は何もしない
    assert _run(con, FakeLLM(), cache).sessions == 0


def test_long_session_maps_parts_then_reduces_and_reuses_cached_steps(con, tmp_path):
    big = "あ" * (episodes.ITEM_MAX * 10)
    texts = [f"{i} {big}" for i in range(2 * CHUNK_CHARS // len(big) + 2)]
    _session(con, "long", texts)
    cache = episodes.StepCache(tmp_path / "steps.jsonl")
    llm = FakeLLM()
    _run(con, llm, cache)
    e = episodes.for_sessions(con, ["long"])["long"]
    parts = e["parts"]
    assert parts >= 3 and len(llm.calls) == parts + 1  # 部分ごと + まとめ
    assert llm.calls[0][0] == episodes.FIRST_SYSTEM and llm.calls[1][0] == episodes.NEXT_SYSTEM
    assert "前の部分までの未解決" in llm.calls[1][1] and "O1. 未解決 1" in llm.calls[1][1]  # 前の部分の未解決を番号つきで渡す
    assert llm.calls[-1][0].startswith("次は、") and f"1/{parts}" in llm.calls[-1][1]  # まとめは部分ごとの要約の列を渡す
    assert e["title"] == f"題 {parts + 1}"
    # 会話が伸びたら、変わっていない前の部分は呼び直さない（最後の部分とまとめだけ）
    ingest_session(con, Session(id="long", source=Source.CLAUDE_CODE, project="git-kioku", title="題",
                                turns=[Turn(Role.USER, "続き", OLD, f"L{len(texts)}")]), "blob2")
    con.commit()
    again = FakeLLM()
    stats = _run(con, again, cache)
    assert stats.written == 1 and stats.cached_steps == parts - 1 and len(again.calls) == 2
    # キャッシュから表を作り直せる（LLM を呼ばない）
    con.execute("DELETE FROM episode")
    assert episodes.restore(con, episodes.StepCache(tmp_path / "steps.jsonl"), "fake") == 1
    assert episodes.for_sessions(con, ["long"])["long"]["parts"] == parts


def test_pending_skips_active_short_and_other_sources(con, tmp_path):
    _session(con, "active", ["a", "b"], ts=(NOW - timedelta(minutes=5)).replace(tzinfo=None).isoformat(timespec="seconds"))
    _session(con, "short", ["ひとこと"])
    _session(con, "mp", ["a", "b"], source=Source.MEMPALACE)
    _session(con, "ok", ["a", "b"])
    assert [t.session_id for t in episodes.pending(con, "g", NOW)] == ["ok"]
    # 指定した会話は、続いていても対象にする
    assert [t.session_id for t in episodes.pending(con, "g", NOW, session_ids=["active"])] == ["active"]
    _run(con, FakeLLM(), episodes.StepCache(tmp_path / "s.jsonl"))
    # 生成器が変われば作り直す
    assert [t.session_id for t in episodes.pending(con, "episode-v99/fake", NOW)] == ["ok"]


def test_bad_output_is_retried_once_then_counted_as_error(con, tmp_path):
    _session(con, "s1", ["a", "b"])
    llm = FakeLLM(replies=[{"no": "title"}, ["not", "a", "dict"]])
    stats = _run(con, llm, episodes.StepCache(tmp_path / "s.jsonl"))
    assert (stats.errors, stats.written, stats.calls) == (1, 0, 2) and stats.failed_sessions == ["s1"]
    assert episodes.for_sessions(con, ["s1"]) == {}


def test_output_is_scrubbed_and_cache_keeps_steps(con, tmp_path):
    _session(con, "s1", ["a", "b"])
    reply = {"title": "連絡先 taro@example.com", "one_line": "x", "done": ["電話 090-1234-5678 に連絡"], "decisions": [], "learned": [], "open": []}
    _run(con, FakeLLM(replies=[reply]), episodes.StepCache(tmp_path / "s.jsonl"))
    e = episodes.for_sessions(con, ["s1"])["s1"]
    assert "taro@example.com" not in e["title"] and "090-1234-5678" not in e["done"][0]
    rows = [json.loads(line) for line in (tmp_path / "s.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["generator"] == f"{episodes.GENERATOR}/fake" and rows[0]["session_id"] == "s1"


def test_max_seconds_stops_before_the_next_session(con, tmp_path):
    for i in range(3):
        _session(con, f"s{i}", ["a", f"b{i}"])
    stats = _run(con, FakeLLM(), episodes.StepCache(tmp_path / "s.jsonl"), max_seconds=-1)
    assert stats.stopped_early and stats.sessions == 0
    assert _run(con, FakeLLM(), episodes.StepCache(tmp_path / "s.jsonl"), limit=2).written == 2


def test_close_items_removes_closed_open_and_revoked_decisions_from_earlier_parts():
    parts = [{"title": "1", "one_line": "", "done": ["A"], "decisions": ["X にする"], "learned": [], "open": ["B を決める", "C を試す"]},
             {"title": "2", "one_line": "", "done": [], "decisions": ["Y を使う"], "learned": [], "open": ["D を確かめる"]}]
    delta = episodes.normalize_delta({"title": "3", "one_line": "", "done": [], "decisions": [], "learned": [], "open": [],
                                      "closed": ["o1", "O3"], "revoked": ["D2", "O9"]})
    out = episodes.close_items(parts, delta)
    assert out[0]["open"] == ["C を試す"] and out[1]["open"] == []  # 通し番号 O1・O3 を外し、無い O9 は無視
    assert out[0]["decisions"] == ["X にする"] and out[1]["decisions"] == []
    assert parts[0]["open"] == ["B を決める", "C を試す"]  # 元の列は変えない
    assert out[0]["done"] == ["A"]


def test_long_session_closes_open_items_before_the_reduce(con, tmp_path):
    big = "い" * (episodes.ITEM_MAX * 10)
    _session(con, "roll", [f"{i} {big}" for i in range(2 * CHUNK_CHARS // len(big) + 2)])
    first = {"title": "t", "one_line": "o", "done": ["前半をやった"], "decisions": [], "learned": [], "open": ["後で直す"]}
    nxt = {"title": "t", "one_line": "o", "done": ["直した"], "decisions": [], "learned": [], "open": [], "closed": ["O1"], "revoked": []}
    final = {"title": "全体", "one_line": "o", "done": ["前半をやった", "直した"], "decisions": [], "learned": [], "open": []}
    llm = FakeLLM(replies=[first, nxt, dict(nxt, done=[], closed=[]), final])
    _run(con, llm, episodes.StepCache(tmp_path / "s.jsonl"))
    assert "後で直す" not in llm.calls[-1][1]  # まとめには、閉じた未解決を渡さない
    assert episodes.for_sessions(con, ["roll"])["roll"]["title"] == "全体"
    rows = [json.loads(line) for line in (tmp_path / "s.jsonl").read_text().splitlines()]
    assert rows[1]["closed"] == ["O1"] and "closed" not in rows[0] and rows[-1]["part"] == "reduce"


def test_final_limit_grows_with_parts():
    assert episodes.final_limit(1) == episodes.SECTION_MAX
    assert episodes.final_limit(3) == episodes.SECTION_MAX + 2 * episodes.FINAL_EXTRA_PER_PART
    assert episodes.final_limit(100) == episodes.FINAL_SECTION_MAX
