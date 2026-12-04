"""候補のモデル 1 つに、評価セットの作業をさせて記録する。

出力は `runs/<モデル>/<作業>.jsonl`（1 行 1 会話または 1 組）。途中で止めても、次は続きから進む。
夜間バッチ（3:00）の時間帯は呼び出しを止めて待つ。
"""
from __future__ import annotations

import json
import socket
import time
import urllib.request
from datetime import datetime
from typing import Any, Callable

from ..batch.llm import parse_json_lenient
from . import prompts
from .client import BenchClient, CallError, call
from .common import (append_jsonl, evalset_dir, in_batch_window, model_slug, quote_found, read_jsonl, runs_dir,
                     seconds_until_window_end)

TASKS = ("summary", "claims", "pairs")
# 形式が崩れたときに、同じ入力でやり直す回数
FORMAT_RETRIES = 1


def log(msg: str) -> None:
    print(f"{datetime.now().strftime('%H:%M:%S')} {msg}", flush=True)


def wait_window(now: Callable[[], datetime] = lambda: datetime.now().astimezone(), sleep=time.sleep,
                on_pause: Callable[[], None] | None = None) -> None:
    """夜間バッチの時間帯なら、モデルを降ろして（on_pause）時間帯の終わりまで待つ。"""
    t = now()
    if in_batch_window(t):
        wait = seconds_until_window_end(t)
        log(f"夜間バッチの時間帯なので {wait:.0f} 秒待つ")
        if on_pause:
            on_pause()
        sleep(wait)


def unload(client: BenchClient) -> None:
    """Ollama からモデルを降ろす（夜間バッチのモデルとメモリを取り合わないように）。OpenAI 形式のサーバーは対象外。"""
    if client.engine != "ollama":
        return
    try:
        req = urllib.request.Request(f"{client.url}/api/generate", json.dumps({"model": client.model, "keep_alive": 0}).encode(),
                                     {"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=60).close()
    except OSError as exc:
        log(f"モデルを降ろせなかった: {exc}")


def parse(content: str) -> Any:
    try:
        return parse_json_lenient(content)
    except (ValueError, json.JSONDecodeError):
        return None


def ask(client: BenchClient, system: str, user: str, valid: Callable[[Any], bool], calls: list[dict[str, Any]]) -> Any:
    """形式が正しい出力が得られるまで（FORMAT_RETRIES 回まで）やり直す。得られなければ None。"""
    content = ""
    for attempt in range(FORMAT_RETRIES + 1):
        wait_window(on_pause=lambda: unload(client))
        reply = call(client, system, user)
        content = reply.content
        value = parse(content)
        ok = valid(value)
        calls.append(reply.stats() | {"attempt": attempt, "format_ok": ok})
        if ok:
            return value
    calls[-1]["raw_tail"] = content[-500:]
    return None


def run_summary(client: BenchClient, session: dict[str, Any], chunks: list[str]) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []
    title = session.get("title")
    if len(chunks) == 1:
        output = ask(client, prompts.SUMMARY_SYSTEM, prompts.summary_user(chunks[0], 1, 1, title), prompts.valid_summary, calls)
        return {"session_id": session["id"], "output": output, "partials": None, "calls": calls}
    partials = [ask(client, prompts.SUMMARY_SYSTEM, prompts.summary_user(c, i + 1, len(chunks), title), prompts.valid_summary, calls)
                for i, c in enumerate(chunks)]
    usable = [p for p in partials if p]
    output = ask(client, prompts.REDUCE_SYSTEM, prompts.reduce_user(usable, title), prompts.valid_summary, calls) if usable else None
    return {"session_id": session["id"], "output": output, "partials": partials, "calls": calls}


def run_claims(client: BenchClient, session: dict[str, Any], chunks: list[str]) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []
    failed_parts = 0
    for i, chunk in enumerate(chunks):
        out = ask(client, prompts.CLAIMS_SYSTEM, prompts.claims_user(chunk, i + 1, len(chunks), session.get("title")),
                  prompts.valid_claims, calls)
        if out is None:
            failed_parts += 1
            continue
        for c in out["claims"]:
            claims.append(c | {"part": i + 1, "quote_ok": quote_found(c.get("quote"), chunk)})
    return {"session_id": session["id"], "claims": claims, "failed_parts": failed_parts, "calls": calls}


def run_pair(client: BenchClient, pair: dict[str, Any], variant: str = "v1") -> dict[str, Any]:
    calls: list[dict[str, Any]] = []
    system, build_user = prompts.PAIR_PROMPTS[variant]
    output = ask(client, system, build_user(pair), prompts.valid_pair, calls)
    return {"pair_id": pair["id"], "output": output, "gold": pair.get("gold"), "calls": calls}


def _ollama_memory(client: BenchClient) -> int | None:
    """Ollama が載せているこのモデルの大きさ（バイト）。"""
    if client.engine != "ollama":
        return None
    try:
        with urllib.request.urlopen(f"{client.url}/api/ps", timeout=10) as res:
            for m in json.load(res).get("models", []):
                if m.get("name") == client.model or m.get("model") == client.model:
                    return m.get("size")
    except OSError:
        return None
    return None


def main(engine: str, url: str, model: str, tasks: list[str], buckets: list[str] | None, limit: int | None,
         label: str | None, num_ctx: int, pair_prompt: str = "v1", pairs_file: str = "pairs.jsonl", think: str | None = None,
         max_output: int | None = None) -> int:
    client = BenchClient(engine, url, model, num_ctx=num_ctx, think=think, max_output=max_output)
    out_dir = runs_dir() / (label or model_slug(model))
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = out_dir / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    meta.update({"model": model, "engine": engine, "url": url, "num_ctx": num_ctx, "prompt_version": prompts.PROMPT_VERSION, "pair_prompt": pair_prompt, "pairs_file": pairs_file, "think": think, "max_output": getattr(client, "max_output", None),
                 "host": socket.gethostname(), "updated_at": datetime.now().astimezone().isoformat(timespec="seconds")})
    meta.setdefault("started_at", meta["updated_at"])
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1))

    sessions = read_jsonl(evalset_dir() / "sessions.jsonl")
    if buckets:
        sessions = [s for s in sessions if s["bucket"] in buckets]
    if limit:
        sessions = sessions[:limit]
    for task in tasks:
        path = out_dir / f"{task}.jsonl"
        if task == "pairs":
            done = {r["pair_id"] for r in read_jsonl(path)}
            for pair in read_jsonl(evalset_dir() / pairs_file):
                if pair["id"] in done:
                    continue
                try:
                    append_jsonl(path, run_pair(client, pair, pair_prompt))
                except CallError as exc:
                    log(f"pairs {pair['id']}: {exc}")
            log(f"{model} pairs 完了")
            continue
        done = {r["session_id"] for r in read_jsonl(path)}
        runner = run_summary if task == "summary" else run_claims
        for s in sessions:
            if s["id"] in done:
                continue
            chunks = json.loads((evalset_dir() / "chunks" / f"{s['id']}.json").read_text(encoding="utf-8"))
            t0 = time.monotonic()
            try:
                rec = runner(client, s, chunks)
            except CallError as exc:
                log(f"{task} {s['id']}: {exc}")
                continue
            rec["seconds"] = round(time.monotonic() - t0, 1)
            append_jsonl(path, rec)
            log(f"{model} {task} {s['bucket']} {s['id'][:8]} {rec['seconds']}s")
    memory = _ollama_memory(client)
    if memory:
        meta["loaded_bytes"] = memory
    meta["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    return 0
