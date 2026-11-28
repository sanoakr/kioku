"""Ollama の /api/chat で JSON を返させる小さなクライアント。"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from typing import Any, Protocol

DEFAULT_CHAT_MODEL = "qwen3.8:27b"
REQUEST_TIMEOUT_S = 900
MAX_RETRIES = 3
BACKOFF_BASE_S = 5.0
DEFAULT_NUM_CTX = 32768  # Ollama の既定（OLLAMA_CONTEXT_LENGTH）とそろえる
SEED = 42
NO_STRUCTURED_STATUS = 501
NO_STRUCTURED_MARKER = "structured output is unavailable"


class LLMError(RuntimeError):
    """LLM に届かない、または JSON の応答が得られない。"""


class ChatLLM(Protocol):
    model: str

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> Any: ...


_CLOSER = {"{": "}", "[": "]"}


def repair_brackets(text: str) -> str:
    """閉じ括弧の種類の取り違え（`["x"}]` のような）を、開いた括弧に合うものに置き換える。文字列の中は触らない。"""
    out: list[str] = []
    stack: list[str] = []
    in_str = escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in _CLOSER:
            stack.append(_CLOSER[ch])
        elif ch in "}]" and stack:
            ch = stack.pop()
        out.append(ch)
    return "".join(out)


def _decode_first(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
        if start < 0:
            raise
        value, _ = json.JSONDecoder().raw_decode(text[start:])
        return value


def parse_json_lenient(content: str) -> Any:
    """コードフェンスや前後の文が付いていても、最初の JSON を取り出す。閉じ括弧の取り違えは直して読む。"""
    text = content.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return _decode_first(text)
    except json.JSONDecodeError:
        repaired = repair_brackets(text)
        if repaired == text:
            raise
        return _decode_first(repaired)


class OllamaChat:
    def __init__(self, url: str, model: str = DEFAULT_CHAT_MODEL, num_ctx: int = DEFAULT_NUM_CTX,
                 keep_alive: str = "10m", sleep=time.sleep) -> None:
        self.url, self.model, self.num_ctx, self.keep_alive, self._sleep = url.rstrip("/"), model, num_ctx, keep_alive, sleep
        self.structured = True  # モデルが format（structured output）を受け付けないとわかったら False にする

    def _payload(self, system: str, user: str, schema: dict[str, Any], attempt: int = 0) -> dict[str, Any]:
        if not self.structured:
            system += "\n\n出力は次の JSON スキーマに合う JSON の値 1 つだけ。前後に文やコードフェンスを付けない。\n" + json.dumps(schema, ensure_ascii=False)
        payload: dict[str, Any] = {
            "model": self.model, "stream": False, "think": False, "keep_alive": self.keep_alive,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            # やり直しでは種を変える（同じ種では、崩れた JSON を毎回同じに返す）
            "options": {"temperature": 0.1, "num_ctx": self.num_ctx, "seed": SEED + attempt},
        }
        if self.structured:
            payload["format"] = schema
        return payload

    def _post(self, payload: dict[str, Any]) -> Any:
        req = urllib.request.Request(f"{self.url}/api/chat", json.dumps(payload).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as res:
            return parse_json_lenient(json.load(res)["message"]["content"])

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> Any:
        last: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                try:
                    return self._post(self._payload(system, user, schema, attempt))
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", "replace").lower()
                    if exc.code != NO_STRUCTURED_STATUS or NO_STRUCTURED_MARKER not in body or not self.structured:
                        raise
                    self.structured = False  # 以後は format を付けず、プロンプトで JSON を指示する
                    return self._post(self._payload(system, user, schema, attempt))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
                last = exc
                self._sleep(BACKOFF_BASE_S * 2**attempt)
        raise LLMError(f"chat に {MAX_RETRIES + 1} 回失敗: {last}")


OPENAI_MAX_TOKENS = 8192


class OpenAIChat:
    """OpenAI 形式の /v1/chat/completions（ds4-server など、Ollama 以外のローカルのサーバー）で JSON を返させる。
    JSON はプロンプトで指示し（スキーマを system の末尾に付ける）、崩れた JSON は parse_json_lenient で直して読む。"""

    def __init__(self, url: str, model: str, sleep=time.sleep) -> None:
        self.url, self.model, self._sleep = url.rstrip("/"), model, sleep

    def _payload(self, system: str, user: str, schema: dict[str, Any], attempt: int) -> dict[str, Any]:
        system += "\n\n出力は次の JSON スキーマに合う JSON の値 1 つだけ。前後に文やコードフェンスを付けない。\n" + json.dumps(schema, ensure_ascii=False)
        return {"model": self.model, "stream": False, "think": False, "temperature": 0.1, "seed": SEED + attempt,
                "max_tokens": OPENAI_MAX_TOKENS, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> Any:
        last: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                req = urllib.request.Request(f"{self.url}/v1/chat/completions", json.dumps(self._payload(system, user, schema, attempt)).encode(),
                                             {"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as res:
                    return parse_json_lenient(json.load(res)["choices"][0]["message"].get("content") or "")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError) as exc:
                last = exc
                self._sleep(BACKOFF_BASE_S * 2**attempt)
        raise LLMError(f"chat に {MAX_RETRIES + 1} 回失敗: {last}")
