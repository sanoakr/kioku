"""候補のモデルを同じ条件で呼ぶクライアント（Ollama の /api/chat と、OpenAI 形式の /v1/chat/completions）。

どちらも、考える過程（thinking）を切り、温度を低く固定し、JSON はプロンプトで指示する（エンジンによって
構造化出力の対応が違うので、形式の失敗も測る対象にする）。時間とトークン数を毎回記録する。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any

REQUEST_TIMEOUT_S = 3600
TEMPERATURE = 0.1
SEED = 42
MAX_OUTPUT_TOKENS = 4096
DEFAULT_NUM_CTX = 32768
# 思考あり（Ollama の think に深さを渡す）は、思考の分も出力に数えるので上限を広げ、Qwen の推奨のサンプリングにする
THINK_MAX_OUTPUT_TOKENS = 32768
THINK_OPTIONS = {"temperature": 1.0, "top_p": 0.95, "top_k": 20}
THINK_LEVELS = ("low", "medium", "high", "xhigh", "max")
NS_PER_S = 1e9


@dataclass
class Reply:
    content: str
    seconds: float
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    prompt_seconds: float | None = None
    output_seconds: float | None = None
    load_seconds: float | None = None

    def stats(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("content")
        return d


class BenchClient:
    def __init__(self, engine: str, url: str, model: str, num_ctx: int = DEFAULT_NUM_CTX, think: str | None = None,
                 max_output: int | None = None) -> None:
        if engine not in ("ollama", "openai"):
            raise ValueError("engine は ollama か openai")
        if think is not None and (engine != "ollama" or think not in THINK_LEVELS):
            raise ValueError(f"think は ollama でだけ、{THINK_LEVELS} のどれか")
        self.engine, self.url, self.model, self.num_ctx, self.think = engine, url.rstrip("/"), model, num_ctx, think
        # 指定が無ければ、思考ありは広い上限、思考なしは今までの上限（いつも考えるモデルは広げて測る）
        self.max_output = max_output or (THINK_MAX_OUTPUT_TOKENS if think else MAX_OUTPUT_TOKENS)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(f"{self.url}{path}", json.dumps(payload).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as res:
            return json.load(res)

    def chat(self, system: str, user: str) -> Reply:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        start = time.monotonic()
        if self.engine == "ollama":
            if self.think:
                options = {**THINK_OPTIONS, "seed": SEED, "num_ctx": self.num_ctx, "num_predict": self.max_output}
            else:
                options = {"temperature": TEMPERATURE, "seed": SEED, "num_ctx": self.num_ctx, "num_predict": self.max_output}
            body = self._post("/api/chat", {
                "model": self.model, "stream": False, "think": self.think or False, "keep_alive": "30m", "messages": messages,
                "options": options,
            })
            return Reply(
                content=body["message"]["content"], seconds=time.monotonic() - start,
                prompt_tokens=body.get("prompt_eval_count"), output_tokens=body.get("eval_count"),
                prompt_seconds=(body.get("prompt_eval_duration") or 0) / NS_PER_S or None,
                output_seconds=(body.get("eval_duration") or 0) / NS_PER_S or None,
                load_seconds=(body.get("load_duration") or 0) / NS_PER_S or None,
            )
        body = self._post("/v1/chat/completions", {
            # Splash などは think を見ず、reasoning_effort で思考を切る
            "model": self.model, "stream": False, "think": False, "reasoning_effort": "none", "messages": messages,
            "temperature": TEMPERATURE, "seed": SEED, "max_tokens": MAX_OUTPUT_TOKENS,
        })
        usage = body.get("usage") or {}
        return Reply(content=body["choices"][0]["message"].get("content") or "", seconds=time.monotonic() - start,
                     prompt_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"))


class CallError(RuntimeError):
    pass


def call(client: BenchClient, system: str, user: str, retries: int = 2) -> Reply:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return client.chat(system, user)
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
            last = exc
            time.sleep(10 * (attempt + 1))
    raise CallError(str(last))
