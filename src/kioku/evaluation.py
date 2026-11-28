"""検索の評価（docs/design.md §9 Phase 2）。問いと正解のセッションから、検索方式ごとの再現率を測る。

問いは JSONL（1 行 1 問）。正解は次のどれかで指定する。
  {"query": "...", "expect_session": "<id>" または ["<id>", ...]}
  {"query": "...", "expect_title": "題に含まれる語" または [...]}   # 題の部分一致で正解のセッションを探す
任意で project / since / until（絞り込み）と note を付けられる。
"""
from __future__ import annotations

import json
import random
import sqlite3
import statistics
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import embed
from .config import Settings
from .search import Filters, hybrid_search, search, semantic_search

KS = (1, 5, 10)
RANK_DEPTH = 10
# 問いを作るときに会話から取る抜粋の長さ
EXCERPT_CHARS = 1800  # 冒頭と途中から半分ずつ取る
MIN_SESSION_CHARS = 800
MIN_SESSION_TURNS = 6
GEN_SOURCES = ("claude_code", "claude_ai")
GENERATE_TIMEOUT_S = 300

SENTENCE_PROMPT = """\
次の会話は、過去に AI エージェントとした会話の一部です。この会話を後で探すとき、人が検索ボックスに打ち込みそうな
質問や言葉を 1 つだけ日本語で書いてください。

規則:
- 会話の題や、会話の中の特徴的な語をそのまま写さず、自分の言葉で言い換える
- 会話を読んだことのない人が、うろ覚えで思い出す程度の具体性にする（固有名詞は 1 つまで）
- 1 文、40 字以内
- 出力は問いの文だけ。説明や引用符は付けない

会話:
{excerpt}
"""

KEYWORD_PROMPT = """\
次の会話は、過去に AI エージェントとした会話の一部です。この会話を後で探すとき、人が検索ボックスに打ち込みそうな
キーワードを、日本語（固有名詞や英単語は可）で 2〜4 語、空白で区切って書いてください。

規則:
- 会話の題の言葉をそのまま並べない。内容を表す別の言い方の語を混ぜる
- 「設定」「方法」「確認」のような一般的すぎる語だけにしない。この会話に特有の語を 1 つは入れる
- 出力はキーワードだけ（1 行）。説明や引用符は付けない

会話:
{excerpt}
"""

PROMPTS = {"sentence": SENTENCE_PROMPT, "keyword": KEYWORD_PROMPT}
QUERY_MIN_CHARS = 3
QUERY_MAX_CHARS = 80


@dataclass
class Case:
    query: str
    expect_sessions: set[str] = field(default_factory=set)
    expect_titles: list[str] = field(default_factory=list)
    filters: Filters = Filters()
    note: str | None = None
    style: str | None = None  # sentence（うろ覚えの文）/ keyword（キーワード）など。種類別に集計する


def _as_list(value) -> list[str]:
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)


def load_cases(path: Path) -> list[Case]:
    cases = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{n}: JSON として読めない: {exc}") from exc
        if d.get("reviewed") is False:
            continue  # 使われ方から作った叩き台（kioku usage --eval-out）は、人が見直して reviewed を true にしたものだけ使う
        sessions, titles = set(_as_list(d.get("expect_session"))), _as_list(d.get("expect_title"))
        if not d.get("query") or not (sessions or titles):
            raise ValueError(f"{path}:{n}: query と、expect_session か expect_title が要る")
        cases.append(Case(d["query"], sessions, titles, Filters(d.get("project"), None, None, d.get("since"), d.get("until")),
                          d.get("note"), d.get("style")))
    return cases


def expected_sessions(con: sqlite3.Connection, case: Case) -> set[str]:
    out = set(case.expect_sessions)
    for t in case.expect_titles:
        out |= {r[0] for r in con.execute("SELECT id FROM session WHERE instr(lower(title), ?) > 0", (t.lower(),))}
    return out


System = Callable[[Case], list[str]]


def kioku_system(con: sqlite3.Connection, settings: Settings, mode: str) -> System:
    embedder = embed.OllamaEmbedder(settings.ollama_url, settings.embed_model)

    def run(case: Case) -> list[str]:
        if mode == "lex":
            results = search(con, case.query, case.filters, RANK_DEPTH)
        else:
            results = (semantic_search if mode == "sem" else hybrid_search)(con, embedder, case.query, case.filters, RANK_DEPTH)
        return [r.session_id for r in results]

    return run


def _mcp_post(url: str, headers: dict[str, str], tool: str, arguments: dict) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **headers})
    with urllib.request.urlopen(req, timeout=120) as res:
        raw = res.read().decode("utf-8")
    if raw.lstrip().startswith("event:"):  # SSE で返ってきたときは data 行を取る
        raw = next(line[5:] for line in raw.splitlines() if line.startswith("data:"))
    return json.loads(json.loads(raw)["result"]["content"][0]["text"])


def mempalace_endpoint(claude_json: Path | None = None) -> tuple[str, dict[str, str]]:
    """Claude Code の設定から mempalace の MCP の URL と認証ヘッダを読む。値は表示しない。"""
    cfg = json.loads((claude_json or Path.home() / ".claude.json").read_text(encoding="utf-8"))
    server = cfg["mcpServers"]["mempalace"]
    return server["url"], dict(server.get("headers") or {})


def mempalace_system(
    ui_db: Path, post: Callable[[str, dict], dict] | None = None, limit: int = 30,
) -> System:
    """mempalace の検索（drawer 単位）を、セッション単位の順位に直す。ui.db で drawer → セッションを引く。"""
    if post is None:
        url, headers = mempalace_endpoint()

        def post(tool: str, arguments: dict) -> dict:
            return _mcp_post(url, headers, tool, arguments)

    ui = sqlite3.connect(f"file:{ui_db}?mode=ro", uri=True)

    def run(case: Case) -> list[str]:
        args = {"query": case.query, "limit": limit, "candidate_strategy": "union"}
        if case.filters.since:
            args["since"] = case.filters.since
        out: list[str] = []
        for r in post("mempalace_search", args).get("results", []):
            # 検索結果の ID は、chunk の ID のことも、分割された保存の親の ID のこともある（親は drawer.id には無く parent_id に載る）
            row = ui.execute(
                "SELECT session_key, COALESCE(parent_id, id) FROM drawer WHERE id = ? OR parent_id = ? ORDER BY id = ? DESC LIMIT 1",
                (r["drawer_id"], r["drawer_id"], r["drawer_id"])).fetchone()
            if row is None:
                continue
            sid = row[0] or f"diary-{row[1]}"
            if sid not in out:
                out.append(sid)
        return out[:RANK_DEPTH]

    return run


def mempalace_sessions(ui_db: Path) -> set[str]:
    """mempalace に保存されているセッションの ID（ui.db から）。diary は擬似セッションの ID。"""
    ui = sqlite3.connect(f"file:{ui_db}?mode=ro", uri=True)
    try:
        ids = {r[0] for r in ui.execute("SELECT DISTINCT session_key FROM drawer WHERE session_key IS NOT NULL")}
        ids |= {f"diary-{r[0]}" for r in ui.execute("SELECT DISTINCT COALESCE(parent_id, id) FROM drawer WHERE source_kind = 'diary'")}
        return ids
    finally:
        ui.close()


def _metrics(ranks: list[int | None]) -> dict:
    n = len(ranks)
    return {"n": n, **{f"recall@{k}": round(sum(1 for r in ranks if r and r <= k) / n, 3) for k in KS},
            "mrr@10": round(sum(1 / r for r in ranks if r) / n, 3)}


def evaluate(
    systems: dict[str, System], cases: list[Case], expected: Callable[[Case], set[str]],
    applicable: dict[str, Callable[[set[str]], bool]] | None = None,
) -> dict:
    """applicable: 方式ごとに「この正解の問いを測ってよいか」。mempalace に無い会話の問いは mempalace では測れない。"""
    report: dict[str, dict] = {}
    for name, system in systems.items():
        ranks, latencies, misses = [], [], []
        measured = [c for c in cases if (applicable or {}).get(name, lambda _: True)(expected(c))]
        styles: dict[str, list] = {}
        for case in measured:
            want = expected(case)
            started = time.monotonic()
            got = system(case)
            latencies.append((time.monotonic() - started) * 1000)
            rank = next((i for i, sid in enumerate(got, start=1) if sid in want), None)
            ranks.append(rank)
            styles.setdefault(case.style or "-", []).append(rank)
            if rank is None:
                misses.append(case.query)
        n = len(measured)
        if n == 0:
            report[name] = {"n": 0, "skipped": len(cases), "recall@1": 0.0, "recall@5": 0.0, "recall@10": 0.0,
                            "mrr@10": 0.0, "median_ms": 0, "ranks": [], "misses": []}
            continue
        report[name] = {
            "n": n, "skipped": len(cases) - n,
            **{f"recall@{k}": round(sum(1 for r in ranks if r and r <= k) / n, 3) for k in KS},
            "mrr@10": round(sum(1 / r for r in ranks if r) / n, 3),
            "median_ms": round(statistics.median(latencies)),
            "by_style": {k: _metrics(v) for k, v in sorted(styles.items()) if k != "-" or len(styles) > 1},
            "ranks": ranks, "misses": misses,
        }
    return report


class OllamaChat:
    def __init__(self, url: str, model: str) -> None:
        self.url, self.model = url.rstrip("/"), model

    def __call__(self, prompt: str) -> str:
        body = json.dumps({"model": self.model, "stream": False, "think": False,
                           "messages": [{"role": "user", "content": prompt}],
                           "options": {"temperature": 0.7}}).encode()
        req = urllib.request.Request(f"{self.url}/api/chat", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=GENERATE_TIMEOUT_S) as res:
            return json.load(res)["message"]["content"]


def _excerpt(text: str) -> str:
    """会話の冒頭と途中から半分ずつ取る（冒頭の話題に偏らないように）。"""
    half = EXCERPT_CHARS // 2
    if len(text) <= EXCERPT_CHARS:
        return text
    mid = len(text) // 2
    return text[:half] + "\n…（中略）…\n" + text[mid:mid + half]


def _round_robin(groups: dict, rng: random.Random) -> list:
    """グループの順番をランダムにして、各グループから 1 件ずつ順に取る。"""
    for g in groups.values():
        rng.shuffle(g)
    order = list(groups)
    rng.shuffle(order)
    out = []
    while any(groups.values()):
        for key in order:
            if groups[key]:
                out.append(groups[key].pop())
    return out


def _stratified(rows: list[sqlite3.Row], rng: random.Random) -> list[sqlite3.Row]:
    """ソース（Claude Code / claude.ai）を交互に、各ソースの中ではプロジェクトを順番に取る。

    プロジェクト単位だけで取ると、プロジェクトが 1 つしかないソース（claude.ai）の重みが小さくなる。
    """
    by_source: dict[str, dict[str, list]] = {}
    for r in rows:
        by_source.setdefault(r["source"], {}).setdefault(r["project"], []).append(r)
    lists = [_round_robin(projects, rng) for projects in by_source.values()]
    order = list(range(len(lists)))
    rng.shuffle(order)
    out = []
    while any(lists):
        for i in order:
            if lists[i]:
                out.append(lists[i].pop(0))
    return out


def generate_cases(con: sqlite3.Connection, llm: Callable[[str], str], counts: dict[str, int], seed: int = 1) -> list[dict]:
    """会話を標本にして、LLM に「後で探すときの問い」を書かせ、評価の叩き台にする。

    counts は種類ごとの問いの数（{"sentence": 30, "keyword": 20}）。標本はソースを交互に、各ソースの中ではプロジェクトを順番に取り、
    1 つの会話からは 1 問だけ作る。LLM が会話の語を写すと語彙検索に有利になるので、プロンプトで言い換えさせているが、
    偏りは残る。叩き台として人が見直してから使うこと（generated: true を付けてある）。
    """
    rows = con.execute(
        f"SELECT s.id, s.title, s.source, s.project FROM session s WHERE s.source IN ({','.join('?' * len(GEN_SOURCES))})"
        " AND s.turn_count >= ? ORDER BY s.id", (*GEN_SOURCES, MIN_SESSION_TURNS)).fetchall()
    rng = random.Random(seed)
    # 種類の割り当ては、標本の順番（ソースの交互など）と連動しないよう、先にシャッフルした列にしておく。
    # 問いが採用されたときだけ先頭を使い、捨てられたときは同じ種類で次の会話に進む
    queue = [style for style, n in counts.items() for _ in range(n)]
    rng.shuffle(queue)
    cases: list[dict] = []
    seen_queries: set[str] = set()
    for s in _stratified(rows, rng):
        if not queue:
            break
        style = queue[0]
        text = "\n".join(
            f"{'USER' if r['role'] == 'user' else 'ASSISTANT'}: {r['text']}" for r in con.execute(
                "SELECT role, text FROM turn WHERE session_id = ? AND role IN ('user', 'assistant') ORDER BY seq", (s["id"],)))
        if len(text) < MIN_SESSION_CHARS:
            continue
        lines = llm(PROMPTS[style].format(excerpt=_excerpt(text))).strip().splitlines()
        # 余計な行が付いたときのために 1 行目だけを取り、かぎ括弧や引用符を外す
        query = lines[0].strip().strip("「」\"'").strip() if lines else ""
        if not (QUERY_MIN_CHARS <= len(query) <= QUERY_MAX_CHARS) or query in seen_queries or query == (s["title"] or "").strip():
            continue
        seen_queries.add(query)
        queue.pop(0)
        cases.append({"query": query, "expect_session": s["id"], "style": style, "title": s["title"],
                      "source": s["source"], "project": s["project"], "generated": True})
    return cases


def format_report(report: dict) -> str:
    lines = ["| 方式 | 問い | recall@1 | recall@5 | recall@10 | MRR@10 | 中央値 (ms) |", "|---|---|---|---|---|---|---|"]
    for name, r in report.items():
        lines.append(f"| {name} | {r['n']}{f'（除外 {r['skipped']}）' if r.get('skipped') else ''} | {r['recall@1']:.0%} | {r['recall@5']:.0%} | {r['recall@10']:.0%} | {r['mrr@10']:.3f} | {r['median_ms']} |")
        for style, m in r.get("by_style", {}).items():
            lines.append(f"| 　{name} / {style} | {m['n']} | {m['recall@1']:.0%} | {m['recall@5']:.0%} | {m['recall@10']:.0%} | {m['mrr@10']:.3f} | |")
    return "\n".join(lines)
