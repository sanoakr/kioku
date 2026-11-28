"""Ollama と OpenAI 形式のサーバーの JSON クライアント（kioku.batch.llm）の試験。"""
import json

import pytest


def test_ollama_chat_falls_back_when_structured_output_is_unavailable(monkeypatch):
    import io
    import urllib.error

    from kioku.batch import llm as llm_mod

    sent: list[dict] = []

    class Res(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data)
        sent.append(body)
        if "format" in body:
            raise urllib.error.HTTPError(req.full_url, 501, "x", {}, io.BytesIO(b'{"error":"structured output is unavailable"}'))
        return Res(json.dumps({"message": {"content": '```json\n{"facts": []}\n```'}}).encode())

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    chat = llm_mod.OllamaChat("http://x", sleep=lambda s: None)
    assert chat.chat_json("系", "利", {"type": "object"}) == {"facts": []}
    assert "format" in sent[0] and "format" not in sent[1] and "JSON スキーマ" in sent[1]["messages"][0]["content"]
    chat.chat_json("系", "利", {"type": "object"})
    assert "format" not in sent[2]  # 一度わかったら、最初から付けない


def test_chat_json_retries_broken_json_with_another_seed(monkeypatch):
    import io

    from kioku.batch import llm as llm_mod

    seeds: list[int] = []

    class Res(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=0):
        seed = json.loads(req.data)["options"]["seed"]
        seeds.append(seed)
        content = '{"open": ["x" "y"]}' if seed == llm_mod.SEED else '{"open": ["x"]}'  # 同じ種では同じ崩れ方をする
        return Res(json.dumps({"message": {"content": content}}).encode())

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    chat = llm_mod.OllamaChat("http://x", sleep=lambda s: None)
    assert chat.chat_json("系", "利", {"type": "object"}) == {"open": ["x"]}
    assert seeds == [llm_mod.SEED, llm_mod.SEED + 1]


def test_parse_json_lenient():
    from kioku.batch.llm import parse_json_lenient

    assert parse_json_lenient('前置き {"a": 1} 後ろ') == {"a": 1}
    assert parse_json_lenient("```\n[1, 2]\n```") == [1, 2]
    with pytest.raises(ValueError):
        parse_json_lenient("JSON ではない")
    # 閉じ括弧の取り違えは直す（文字列の中の括弧やエスケープした引用符は触らない）
    assert parse_json_lenient('{"open": ["a}\\"]", "b"}]') == {"open": ['a}"]', "b"]}


def test_openai_chat_reads_json_and_retries_with_another_seed(monkeypatch):
    import io

    from kioku.batch import llm as llm_mod

    sent: list[dict] = []

    class Res(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data)
        sent.append(body)
        content = "壊れた" if body["seed"] == llm_mod.SEED else '```json\n{"ok": true}\n```'
        return Res(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    chat = llm_mod.OpenAIChat("http://x/", "m", sleep=lambda s: None)
    assert chat.chat_json("系", "利", {"type": "object"}) == {"ok": True}
    assert [b["seed"] for b in sent] == [llm_mod.SEED, llm_mod.SEED + 1] and "JSON スキーマ" in sent[0]["messages"][0]["content"]
