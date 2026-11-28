"""MCP の使われ方の記録・集計と、実際の問いからの評価の叩き台。"""
import json
from datetime import datetime, timedelta
from pathlib import Path

from conftest import FAKE_TOKEN
from starlette.testclient import TestClient
from test_notes import _rpc

from kioku import evaluation, usage
from kioku.config import Settings
from kioku.server import create_app

T0 = datetime(2026, 11, 21, 9, 0).astimezone()


def _row(minutes: int, tool: str, args: dict, count: int = 1, ids: list[str] | None = None) -> dict:
    r = {"ts": (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds"), "tool": tool, "ms": 10.0 + minutes,
         "args": args, "count": count, "error": False}
    if ids:
        r["result_ids"] = ids
    return r


ROWS = [
    _row(0, "kioku_search", {"query": "UI の検索が出ない"}, 2, ["s-a", "s-b"]),
    _row(2, "kioku_get_session", {"session_id": "s-b"}),                        # 結果を開いた
    _row(5, "kioku_search", {"query": "存在しない話"}, 0),                         # 0 件
    _row(6, "kioku_search", {"query": "バックアップ"}, 1, ["s-c"]),
    _row(50, "kioku_get_session", {"session_id": "s-c"}),                       # 30 分を過ぎてから: 開いたとみなさない
    _row(51, "context", {"project": "git-kioku"}, 300),
]


def test_summarize_counts_tools_opens_and_zero_results():
    s = usage.summarize(ROWS)
    assert s["calls"] == 6 and s["tools"]["kioku_search"]["calls"] == 3 and s["tools"]["context"]["calls"] == 1
    assert (s["searches"], s["searches_opened"]) == (3, 1)
    assert s["zero_result_queries"] == [("存在しない話", 1)]


def test_eval_candidates_need_review_before_eval(tmp_path: Path):
    cases = usage.eval_candidates(ROWS)
    assert [(c["query"], c["expect_session"], c["reviewed"]) for c in cases] == [("UI の検索が出ない", "s-b", False)]
    path = tmp_path / "cases.jsonl"
    reviewed = dict(cases[0], query="見直した問い", reviewed=True)
    path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in [cases[0], reviewed]))
    assert [c.query for c in evaluation.load_cases(path)] == ["見直した問い"]  # 見直していない行は使わない


def test_mcp_calls_and_context_are_logged_without_secrets(tmp_path: Path):
    s = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9")
    with TestClient(create_app(s)) as client:
        token = s.token_path.read_text().strip()
        _rpc(client, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        _rpc(client, token, "tools/call", {"name": "kioku_search", "arguments": {"query": f"鍵 {FAKE_TOKEN}", "mode": "lex"}})
        _rpc(client, token, "tools/call", {"name": "kioku_note", "arguments": {"title": "t", "body": "本文は記録しない", "kind": "memo"}})
        client.get("/v1/context", params={"cwd": "/Users/x/git/kioku"}, headers={"Authorization": f"Bearer {token}"})
    text = usage.usage_path(s).read_text()
    rows = [json.loads(line) for line in text.splitlines()]
    assert [r["tool"] for r in rows] == ["kioku_search", "kioku_note", "context"]
    assert FAKE_TOKEN not in text and "本文は記録しない" not in text  # 秘密は伏せ、ノートの本文は残さない
    assert rows[0]["args"]["mode"] == "lex" and rows[2]["args"] == {"project": "git-kioku"}
    assert all(r["ms"] >= 0 for r in rows)
