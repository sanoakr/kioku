"""日ごとのまとめ（docs/design.md §5.7）。その日の要約と記述から、Claude が 1 日分のまとめを作る。

まとめは 3 つの欄と、未解決の分類からなる。
- やったこと：テーマごとに 1 行（その日の要約の題・一行・やったこと・対象から）
- 返事待ち：オーナーが答えるか、自分の手で操作すると進む未解決（最大 5 件、1 テーマ 2 件まで）
- 確認したい決定：その日の決定から、後で効く重いもの（最大 3 件。食い違いの注記があるものを優先）
- 未解決の分類：その日の未解決すべてを reply / action / check / other に分ける

決定と未解決は記述（claim）から取る。記述の鍵（claim_key）は作り直しても変わらないので、まとめの項目から記述を指せる
（訂正の対象を指すため）。閉じた記述（置き換え・解決済み）は入れない。片付いたかどうかと食い違いの判断はこの段ではせず、
links（置き換えの判定）の結果をそのまま使う。

- LLM の出力は正本に書かない。`derived/daily-steps.jsonl`（追記のみ）に (生成器, モデル, 入力の本文) のハッシュを鍵に置き、
  索引の daily 表はそこから作る（`kioku daily --restore`、`kioku rebuild`）。入力が変わった日（遅れて届いた会話、閉じた記述）だけ作り直す
- 呼び方は digest と同じ（cli: claude -p をサブスクのトークンで / gateway: LiteLLM 経由の API）
- 除外する会話：`~/.kioku/daily-exclude`（1 行 1 つの、project の fnmatch のパターン）に合う会話は、件数だけ数えて中身を渡さない
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import episodes
from .batch.llm import LLMError, parse_json_lenient
from .digest import Backend
from .mask import mask

# 生成器（プロンプト）の版。プロンプトや入力の作り方を変えたら上げる
# v1: 要約と記述（決定・未解決）から、やったこと・返事待ち・確認したい決定・未解決の分類を 1 回で返す
GENERATOR = "daily-v1"
DEFAULT_MODEL = "claude-sonnet-5-5"
CACHE_FILE = "daily-steps.jsonl"
# 既定で作る日数（昨日から遡る）。遅れて届いた会話や、閉じた記述で入力が変わった日を作り直すため
DEFAULT_DAYS = 3
# 欄ごとの上限
DONE_MAX = 6
PENDING_MAX = 5
PENDING_PER_THEME_MAX = 2
DECISIONS_MAX = 3
# 入力の 1 会話あたりの「やったこと」の数
DONE_PER_SESSION = 4
# 溜まっている未解決を数える日数
BACKLOG_DAYS = 14
TEXT_MAX = 200
THEME_MAX = 40
KINDS = ("reply", "action", "check", "other")
PENDING_KINDS = ("reply", "action")
MAX_REASON_CHARS = 400

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily(
    day TEXT PRIMARY KEY, generator TEXT NOT NULL, input_key TEXT NOT NULL,
    output TEXT NOT NULL,      -- JSON: {done, pending, decisions, kinds}（記述の鍵に直したもの）
    sessions INTEGER NOT NULL, excluded INTEGER NOT NULL, created_at TEXT NOT NULL
);
"""

SYSTEM = """あなたは、オーナー（大学教員）の毎朝のブリーフィングに載せる「前日の AI との作業のまとめ」を書く。
入力は、その日の AI との会話ごとの要約（別のモデルが会話を読んで作ったもの）と、会話から取り出した決定（D 番号）と未解決（O 番号）。
注記が付いた項目がある（「食い違いの可能性」は、別の日の記述と食い違っているかもしれないもの）。

出力は JSON の値 1 つだけ:
{"done": [{"theme": "テーマ名", "text": "やったこと 1 行", "sessions": [会話番号]}],
 "pending": [{"item": "O番号", "theme": "テーマ名", "text": "1 行"}],
 "decisions": [{"item": "D番号", "theme": "テーマ名", "text": "1 行"}],
 "kinds": {"O1": "reply", "O2": "check"}}

欄:
- done: その日やったことを、テーマ（プロジェクト・作業の対象）ごとに 1 行。重い作業から順に 3〜5 行。同じテーマの会話は 1 行にまとめる。
  細かい会話や短い会話は、最後の 1 行（theme は「その他」）に名前だけ並べる。会話の順に並べない
- kinds: 入力の未解決（O 番号）を 1 件も漏らさずに分類する
  - reply: オーナーの判断・承認・回答を待っている（「〜するか」「〜してよいか」「未回答」「承認待ち」「了承待ち」）
  - action: オーナーが自分の手で行う操作で、アシスタントにはできないもの（現地での GUI 操作、別の PC での実行、設定画面での変更など）
  - check: 動作や反映の確認、未確認の事項、調査が残っているもの（アシスタントでもできうるもの）
  - other: 上のどれでもないもの（アシスタントでもできる片付け、すでに済んだと分かるもの）
- pending: kinds が reply か action の未解決から、オーナーにとって重要なものを最大 5 件。重要な順。同じテーマは 2 件まで（テーマが偏らないように）
- decisions: その日の決定（D 番号）から、後で効く重いものを最大 3 件。「食い違いの可能性」の注記があるものを優先する

規則:
- 1 行に 1 件だけ書く。複数の項目を 1 行に詰め込まない
- 入力に無いことを書かない。推測で補わない。数値・識別子・コマンド・ファイル名は入力のまま
- 文は短く、です・ます調にしない。テーマ名は 15 字以内
- item には入力の番号（D1、O3 など）をそのまま入れる"""

TAIL = "\n\n---\n上の入力から、規則に従ってまとめを作り、JSON で返す。"


@dataclass
class _Item:
    ref: str           # 入力での番号（D1 / O1）
    key: str           # 記述の鍵（claim_key）
    session_id: str
    type: str
    text: str
    flags: list[str]


@dataclass
class DayInput:
    day: str
    sessions: list[dict[str, Any]]
    items: list[_Item]
    excluded: int
    text: str
    key: str


@dataclass
class Stats:
    days: int = 0
    written: int = 0
    cached: int = 0
    empty: int = 0
    calls: int = 0
    errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    failure_reasons: dict[str, str] = field(default_factory=dict)  # 日付 → 理由（秘密情報を伏せて短くしたもの）
    seconds: float = 0.0


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA_SQL)


def generator_id(model: str) -> str:
    return f"{GENERATOR}/{model}"


def read_excludes(path: Path) -> list[str]:
    """除外する会話の project のパターン（fnmatch）。ファイルが無ければ除外しない。"""
    if not path.exists():
        return []
    lines = (x.strip() for x in path.read_text(encoding="utf-8").splitlines())
    return [x for x in lines if x and not x.startswith("#")]


def _excluded(project: str | None, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(project or "", p) for p in patterns)


def _flag_note(flags: list[str]) -> str:
    notes = []
    if any(f.startswith("conflict:") for f in flags):
        notes.append("食い違いの可能性")
    if any(f.startswith("maybe_") for f in flags):
        notes.append("置き換えの可能性")
    return f"（注記: {'・'.join(notes)}）" if notes else ""


def build_input(con: sqlite3.Connection, day: str, generator: str, excludes: list[str]) -> DayInput:
    """その日（要約の最後の発話の日付）の要約と、現役の決定・未解決から、Claude に渡す本文を作る。"""
    rows = con.execute(
        "SELECT s.id, s.project, e.title, e.one_line, e.sections FROM episode e JOIN session s ON s.id = e.session_id"
        " WHERE substr(e.last_ts, 1, 10) = ? ORDER BY e.last_ts, s.id", (day,)).fetchall()
    sessions, excluded = [], 0
    for r in rows:
        if _excluded(r["project"], excludes):
            excluded += 1
            continue
        topics = [t[0] for t in con.execute(
            "SELECT t.name FROM episode_topic et JOIN topic t ON t.id = et.topic_id WHERE et.session_id = ? ORDER BY t.name", (r["id"],))]
        sections = json.loads(r["sections"] or "{}")
        sessions.append({"id": r["id"], "project": r["project"], "title": r["title"] or "", "one_line": r["one_line"] or "",
                         "topics": topics, "done": list(sections.get("done", []))[:DONE_PER_SESSION]})
    items: list[_Item] = []
    counters = {"decision": 0, "open": 0}
    lines = [f"日付: {day}", ""]
    for i, s in enumerate(sessions, 1):
        lines.append(f"[会話 {i}] 題: {s['title']}（作業フォルダ: {s['project']}、対象: {', '.join(s['topics'])}）")
        lines.append(f"  一行: {s['one_line']}")
        for x in s["done"]:
            lines.append(f"  やったこと: {x}")
        claims = con.execute(
            "SELECT key, type, text, flags FROM claim WHERE session_id = ? AND type IN ('decision', 'open') AND valid_to IS NULL"
            " ORDER BY type, id", (s["id"],)).fetchall()
        for c in claims:
            counters[c["type"]] += 1
            ref = f"{'D' if c['type'] == 'decision' else 'O'}{counters[c['type']]}"
            flags = json.loads(c["flags"]) if c["flags"] else []
            items.append(_Item(ref, c["key"], s["id"], c["type"], c["text"], flags))
            label = "決定" if c["type"] == "decision" else "未解決"
            lines.append(f"  {label} {ref}: {c['text']}{_flag_note(flags)}")
        lines.append("")
    text = mask("\n".join(lines))
    h = hashlib.sha256()
    for part in (generator, text):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return DayInput(day, sessions, items, excluded, text, h.hexdigest()[:32])


def _clip(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def normalize(raw: Any, inp: DayInput) -> dict[str, Any] | None:
    """出力を検査して、記述の鍵に直す。入力に無い番号・種類の違う番号は捨て、欄の上限をコードで守る。形が崩れていたら None。"""
    if not isinstance(raw, dict):
        return None
    by_ref = {it.ref: it for it in inp.items}
    n_sessions = len(inp.sessions)
    done = []
    for d in raw.get("done") or []:
        if not isinstance(d, dict) or not str(d.get("text") or "").strip():
            continue
        idx = [n for n in (d.get("sessions") or []) if isinstance(n, int) and 1 <= n <= n_sessions]
        done.append({"theme": _clip(d.get("theme"), THEME_MAX), "text": _clip(d.get("text"), TEXT_MAX),
                     "sessions": [inp.sessions[n - 1]["id"] for n in idx]})
    kinds_raw = raw.get("kinds") or {}
    if not isinstance(kinds_raw, dict):
        return None
    kinds = {by_ref[r].key: k for r, k in kinds_raw.items() if r in by_ref and by_ref[r].type == "open" and k in KINDS}

    def pick(section: str, want_type: str, limit: int, per_theme: int | None, allowed_kinds: tuple[str, ...] | None) -> list[dict]:
        out, seen, themes = [], set(), {}
        for p in raw.get(section) or []:
            if not isinstance(p, dict):
                continue
            it = by_ref.get(str(p.get("item") or "").strip())
            if it is None or it.type != want_type or it.key in seen:
                continue
            if allowed_kinds is not None and kinds.get(it.key) not in allowed_kinds:
                continue
            theme = _clip(p.get("theme"), THEME_MAX)
            if per_theme is not None and themes.get(theme, 0) >= per_theme:
                continue
            seen.add(it.key)
            themes[theme] = themes.get(theme, 0) + 1
            out.append({"key": it.key, "session_id": it.session_id, "theme": theme,
                        "text": _clip(p.get("text") or it.text, TEXT_MAX), "claim_text": it.text, "flags": it.flags})
            if len(out) >= limit:
                break
        return out

    return {"done": done[:DONE_MAX],
            "pending": pick("pending", "open", PENDING_MAX, PENDING_PER_THEME_MAX, PENDING_KINDS),
            "decisions": pick("decisions", "decision", DECISIONS_MAX, None, None),
            "kinds": kinds}


class _AskError(LLMError):
    def __init__(self, message: str, calls: int) -> None:
        super().__init__(message)
        self.calls = calls


def _ask(backend: Backend, inp: DayInput) -> tuple[dict[str, Any], dict[str, Any], int]:
    """1 日分を呼ぶ（形が崩れたら 1 回だけやり直す）。(出力, 使用量, 呼んだ回数)。失敗は呼んだ回数つきの _AskError。"""
    usage: dict[str, Any] = {}
    for attempt in range(2):
        try:
            text, usage = backend.complete(SYSTEM, inp.text + TAIL)
        except LLMError as exc:
            raise _AskError(str(exc), attempt + 1) from exc
        try:
            out = normalize(parse_json_lenient(text), inp)
        except ValueError:
            out = None
        if out is not None:
            return out, usage, attempt + 1
    raise _AskError(f"{inp.day}: 出力の形が崩れた", 2)


def _store(con: sqlite3.Connection, inp: DayInput, generator: str, output: dict[str, Any], created_at: str) -> None:
    con.execute(
        "INSERT INTO daily VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET generator = excluded.generator,"
        " input_key = excluded.input_key, output = excluded.output, sessions = excluded.sessions, excluded = excluded.excluded,"
        " created_at = excluded.created_at",
        (inp.day, generator, inp.key, json.dumps(output, ensure_ascii=False), len(inp.sessions), inp.excluded, created_at))


def default_days(today: date, n: int = DEFAULT_DAYS) -> list[str]:
    """昨日から n 日遡った日付（新しい順）。今日はまだ終わっていないので作らない。"""
    return [(today - timedelta(days=i)).isoformat() for i in range(1, n + 1)]


def run(con: sqlite3.Connection, backend: Backend, cache: episodes.StepCache, days: list[str], excludes: list[str],
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(), max_seconds: float | None = None,
        on_done: Callable[[str, dict[str, Any]], None] | None = None) -> Stats:
    """日ごとのまとめを作る。入力が同じならキャッシュから戻し、変わった日だけ呼ぶ。会話の無い日は作らない。"""
    ensure_schema(con)
    generator = generator_id(backend.model)
    stats = Stats()
    started = time.monotonic()
    for day in days:
        inp = build_input(con, day, generator, excludes)
        if not inp.sessions:
            stats.empty += 1
            continue
        stats.days += 1
        row = cache.row(inp.key)
        if row is not None:
            stats.cached += 1
            _store(con, inp, generator, row["output"], row.get("created_at") or "")
            continue
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            break
        try:
            out, usage, calls = _ask(backend, inp)
        except _AskError as exc:
            stats.calls += exc.calls
            stats.errors += 1
            stats.failure_reasons[day] = mask(str(exc))[:MAX_REASON_CHARS]
            continue
        stats.calls += calls
        created_at = now().isoformat(timespec="seconds")
        cache.put({"key": inp.key, "generator": generator, "day": day, "output": out, "usage": usage, "created_at": created_at})
        _store(con, inp, generator, out, created_at)
        con.commit()
        stats.input_tokens += (usage or {}).get("input_tokens") or 0
        stats.output_tokens += (usage or {}).get("output_tokens") or 0
        stats.written += 1
        if on_done:
            on_done(day, out)
    con.commit()
    stats.seconds = round(time.monotonic() - started, 1)
    return stats


def restore(con: sqlite3.Connection, cache: episodes.StepCache, excludes: list[str], model: str = DEFAULT_MODEL) -> int:
    """キャッシュから daily 表を作り直す（LLM は呼ばない）。日ごとに、その生成器でいちばん新しく作った行を戻す。
    入力の鍵では照らさない：作ったあとで記述が閉じると鍵が変わるが、閉じた項目は読み出し（get）で外すので、古い出力のままでよい。"""
    ensure_schema(con)
    generator = generator_id(model)
    latest: dict[str, dict[str, Any]] = {}
    for row in cache.rows():
        if row.get("generator") != generator or not row.get("day"):
            continue
        prev = latest.get(row["day"])
        if prev is None or (row.get("created_at") or "") >= (prev.get("created_at") or ""):
            latest[row["day"]] = row  # いちばん新しく作ったもの
    for day, row in latest.items():
        inp = build_input(con, day, generator, excludes)
        con.execute(
            "INSERT INTO daily VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET generator = excluded.generator,"
            " input_key = excluded.input_key, output = excluded.output, sessions = excluded.sessions, excluded = excluded.excluded,"
            " created_at = excluded.created_at",
            (day, generator, row["key"], json.dumps(row["output"], ensure_ascii=False), len(inp.sessions), inp.excluded,
             row.get("created_at") or ""))
    con.commit()
    return len(latest)


def get(con: sqlite3.Connection, day: str, excludes: list[str] | None = None) -> dict[str, Any] | None:
    """1 日分のまとめ。項目は、いまも現役の記述だけを返す（作ったあとで閉じた記述は外す）。溜まっている未解決の件数を添える
    （除外する会話の未解決は数えない）。"""
    ensure_schema(con)
    from .claims import ensure_columns  # claims は daily より重いので、使うときに読む

    ensure_columns(con)  # confirmed_at は後から足した列（夜の処理より先に読まれても困らないように）
    r = con.execute("SELECT * FROM daily WHERE day = ?", (day,)).fetchone()
    if r is None:
        return None
    out = json.loads(r["output"])
    # 閉じた記述と、オーナーが確かめた記述（合っている）は出さない
    active = {k for (k,) in con.execute(
        "SELECT key FROM claim WHERE valid_to IS NULL AND confirmed_at IS NULL AND type IN ('decision', 'open')")}
    since = (date.fromisoformat(day) - timedelta(days=BACKLOG_DAYS - 1)).isoformat()
    backlog = sum(1 for (project,) in con.execute(
        "SELECT s.project FROM claim c JOIN session s ON s.id = c.session_id WHERE c.type = 'open' AND c.valid_to IS NULL"
        " AND substr(c.observed_at, 1, 10) BETWEEN ? AND ?", (since, day)) if not _excluded(project, excludes or []))
    return {"day": day, "generator": r["generator"], "created_at": r["created_at"], "sessions": r["sessions"], "excluded": r["excluded"],
            "done": out.get("done", []),
            "pending": [p for p in out.get("pending", []) if p["key"] in active],
            "decisions": [d for d in out.get("decisions", []) if d["key"] in active],
            "kinds": {k: v for k, v in out.get("kinds", {}).items() if k in active},
            "backlog": {"days": BACKLOG_DAYS, "open": backlog}}
