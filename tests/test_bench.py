"""モデル選定の評価（kioku.bench）の試験。合成データのみ。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from kioku.bench import check, common, run
from kioku.bench.client import Reply


def test_chunk_lines_splits_on_turn_boundaries():
    lines = ["a" * 40, "b" * 40, "c" * 40]
    chunks = common.chunk_lines(lines, size=90)
    assert chunks == ["a" * 40 + "\n" + "b" * 40, "c" * 40]
    assert common.chunk_lines([]) == []


def test_render_turns_masks_and_clips():
    rows = [{"seq": 1, "role": "user", "text": "token sk-ant-api03-" + "x" * 40},
            {"seq": 2, "role": "assistant", "text": "y" * (common.TURN_MAX_CHARS + 50)},
            {"seq": 3, "role": "user", "text": "  "}]
    out = common.render_turns(rows)
    assert len(out) == 2
    assert "x" * 40 not in out[0]
    assert out[1].endswith("…") and len(out[1]) < common.TURN_MAX_CHARS + 20


def test_quote_found_ignores_spacing_and_width():
    src = "[3 user] homesrv の Ollama を ＭＬＸ 版に 切り替えた"
    assert common.quote_found("Ollama を MLX 版に切り替えた", src)
    assert common.quote_found("「Ollamaを MLX版に」", src)
    assert not common.quote_found("Ollama を CUDA 版に", src)
    assert not common.quote_found("", src)
    assert not common.quote_found(None, src)


def test_batch_window():
    jst = timezone.utc
    assert common.in_batch_window(datetime(2026, 11, 21, 3, 0, tzinfo=jst))
    assert not common.in_batch_window(datetime(2026, 11, 21, 3, 30, tzinfo=jst))
    slept: list[float] = []
    paused: list[bool] = []
    run.wait_window(now=lambda: datetime(2026, 11, 21, 3, 10, tzinfo=jst), sleep=slept.append, on_pause=lambda: paused.append(True))
    assert slept == [600.0] and paused == [True]
    run.wait_window(now=lambda: datetime(2026, 11, 21, 12, 0, tzinfo=jst), sleep=slept.append, on_pause=lambda: paused.append(True))
    assert slept == [600.0] and paused == [True]


class FakeClient:
    engine = "ollama"
    model = "fake"
    url = "http://fake"

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen: list[str] = []

    def chat(self, system, user):
        self.seen.append(user)
        return Reply(content=self.replies.pop(0), seconds=1.0, prompt_tokens=100, output_tokens=10, prompt_seconds=0.5, output_seconds=0.5)


@pytest.fixture
def no_window(monkeypatch):
    monkeypatch.setattr(run, "wait_window", lambda *a, **k: None)


SUMMARY = {"title": "t", "one_line": "o", "done": ["d"], "decisions": [], "learned": [], "open": ["x"]}


@pytest.mark.usefixtures("no_window")
def test_summary_map_reduce_and_format_retry():
    client = FakeClient(["oops, not json", json.dumps(SUMMARY), json.dumps(SUMMARY), json.dumps(SUMMARY | {"open": []})])
    rec = run.run_summary(client, {"id": "s1", "title": "T"}, ["part one", "part two"])
    assert rec["output"]["open"] == []
    assert len(rec["partials"]) == 2
    assert [c["format_ok"] for c in rec["calls"]] == [False, True, True, True]
    assert "第 1/2 部分" in client.seen[0]


@pytest.mark.usefixtures("no_window")
def test_claims_checks_quotes_against_the_chunk():
    claims = {"claims": [{"type": "state", "text": "kioku は homesrv で動く", "topics": ["kioku"], "quote": "homesrv で動かす"},
                         {"type": "decision", "text": "幻覚", "topics": [], "quote": "どこにも無い文"}]}
    client = FakeClient([json.dumps(claims)])
    rec = run.run_claims(client, {"id": "s1", "title": "T"}, ["[1 user] kioku は homesrv で動かす"])
    assert [c["quote_ok"] for c in rec["claims"]] == [True, False]
    assert rec["failed_parts"] == 0


@pytest.mark.usefixtures("no_window")
def test_pair_prompt_variants():
    pair = {"id": "p1", "gold": "conflict",
            "older": {"date": "2026-09-20", "type": "state", "text": "X は A で動く"},
            "newer": {"date": "2026-09-20", "type": "state", "text": "X は B で動く"}}
    reply = json.dumps({"relation": "conflict", "confidence": 0.8, "reason": "同じ日"})
    v1, v2 = FakeClient([reply]), FakeClient([reply])
    assert run.run_pair(v1, pair)["output"]["relation"] == "conflict"
    assert run.run_pair(v2, pair, "v2")["gold"] == "conflict"
    assert "state" not in v1.seen[0]
    assert "2026-09-20、state" in v2.seen[0]


@pytest.mark.usefixtures("no_window")
def test_main_reads_the_chosen_pairs_file(tmp_path, monkeypatch):
    monkeypatch.setenv("KIOKU_BENCH_DIR", str(tmp_path))
    ev = tmp_path / "evalset"
    ev.mkdir()
    (ev / "sessions.jsonl").write_text("")
    pair = {"id": "h01", "gold": "unrelated", "older": {"date": "2026-01-01", "text": "a"}, "newer": {"date": "2026-02-01", "text": "b"}}
    (ev / "pairs-holdout.jsonl").write_text(json.dumps(pair) + "\n")
    fake = FakeClient([json.dumps({"relation": "unrelated", "confidence": 0.9, "reason": "r"})])
    monkeypatch.setattr(run, "BenchClient", lambda *a, **k: fake)
    assert run.main("ollama", "http://fake", "fake", ["pairs"], None, None, "h", 1024, "v2", "pairs-holdout.jsonl") == 0
    rows = common.read_jsonl(tmp_path / "runs" / "h" / "pairs.jsonl")
    assert [r["pair_id"] for r in rows] == ["h01"]
    assert json.loads((tmp_path / "runs" / "h" / "meta.json").read_text())["pairs_file"] == "pairs-holdout.jsonl"


def test_pairs_stats_counts_wrong_closes():
    recs = [
        {"pair_id": "p1", "gold": "update", "output": {"relation": "update"}},
        {"pair_id": "p2", "gold": "unrelated", "output": {"relation": "update"}},
        {"pair_id": "p3", "gold": "resolve", "output": {"relation": "update"}},
        {"pair_id": "p4", "gold": "duplicate", "output": None},
    ]
    s = check.pairs_stats(recs)
    assert s["exact"] == 0.25
    assert s["close_decision"] == 0.75  # 閉じるかどうかは p1・p3・p4（出力なし = 閉じない）が正しく、p2 が誤り
    assert s["wrong_close"] == 1
    assert s["failed"] == 1


def test_client_think_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from kioku.bench import client as bc

    sent: list[dict] = []

    def fake_post(self, path: str, payload: dict) -> dict:  # type: ignore[no-untyped-def]
        sent.append(payload)
        return {"message": {"content": "ok", "thinking": "考えた"}}

    monkeypatch.setattr(bc.BenchClient, "_post", fake_post)
    assert bc.BenchClient("ollama", "http://x", "m").chat("s", "u").content == "ok"
    assert bc.BenchClient("ollama", "http://x", "m", think="high").chat("s", "u").content == "ok"
    assert sent[0]["think"] is False and sent[0]["options"]["num_predict"] == bc.MAX_OUTPUT_TOKENS
    assert sent[1]["think"] == "high" and sent[1]["options"]["num_predict"] == bc.THINK_MAX_OUTPUT_TOKENS
    with pytest.raises(ValueError):
        bc.BenchClient("openai", "http://x", "m", think="high")
