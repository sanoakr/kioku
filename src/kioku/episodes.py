"""会話ごとの要約（episode、docs/design.md §5.6、段階 R1）。

正本（会話）から作る派生物。LLM の出力は正本に書かず、版つきのキャッシュ（`derived/episode-steps.jsonl`）に置き、
索引の `episode` 表はそこから作る（`kioku rebuild` でも LLM を呼ばずに戻る）。

長い会話は 2.4 万字ごとの部分に分け、前から順に「これまでの要約」を更新していく（後の部分で変わったこと・片付いたことを
最後の状態にするため）。各段の結果は (生成器, 前の段の鍵, 部分の本文) のハッシュを鍵にしてキャッシュするので、
会話が伸びても、変わっていない前の部分は呼び直さない。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .batch.llm import ChatLLM, LLMError
from .mask import mask
from .transcript import chunk_lines, render_turns, text_turns

# 生成器（プロンプト）の版。プロンプトや分け方を変えたら上げる（キャッシュの鍵に入るので、上げた分だけ作り直す）
# v1: 続きの部分ごとに要約全体を書き直させた → 長い会話で前の部分の項目が消えた（§9.5.1）。
# v2・v3: 続きの部分では増えた項目と閉じる番号だけを返させ、積み上げはコード、大きくなったら整理 → 整理で前半か後半に偏った。
# v4: 部分ごとに要約を作り（前の部分の未解決と決定を見せて、片付いた・取り消したものの番号も返させる）、
#     閉じた項目をコードが前の部分から外してから、部分ごとの要約を順に並べて 1 つにまとめる
# v5: 記述（R3）の評価で、要約の誤りがそのまま記述の誤りになった（アシスタントの既定の値や自分で選んだやり方をオーナーの決定にする、
#     申し出を未解決にする、報告を細かく分ける、調べ物の中身を learned にする）。規則を足した（分け方とまとめ方は v4 と同じ）
GENERATOR = "episode-v5"
SOURCES = ("claude_code", "claude_ai")
MIN_TURNS = 2  # これより短い会話は要約しない
DEFAULT_QUIET_MINUTES = 120  # 最後の発話からこの時間たっていない会話は、まだ続いているかもしれないので待つ
NUM_CTX = 32768
SECTION_MAX = 8
# 長い会話のまとめで、1 部分増えるごとに足せる項目の数と、その上限
FINAL_EXTRA_PER_PART = 1
FINAL_SECTION_MAX = 14
# 続きの部分に見せる、前の部分の未解決・決定の数の上限（新しい方から。入力が num_ctx に収まるように）
CONTEXT_ITEMS_MAX = 40
TITLE_MAX = 60
ONE_LINE_MAX = 160
ITEM_MAX = 300
SECTIONS = ("done", "decisions", "learned", "open")
SECTION_LABELS = {"done": "やったこと", "decisions": "決めたこと", "learned": "分かったこと", "open": "未解決・次にやること"}
CACHE_FILE = "episode-steps.jsonl"
PII_PATTERNS = (
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),  # メールアドレス
    re.compile(r"(?<![\d-])\d{2,4}-\d{2,4}-\d{3,4}(?![\d-])"),  # 電話番号
)
PII_MARK = "[個人情報]"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS episode(
    session_id TEXT PRIMARY KEY, generator TEXT NOT NULL, input_key TEXT NOT NULL,
    title TEXT, one_line TEXT, sections TEXT NOT NULL,  -- JSON: {done, decisions, learned, open}
    first_ts TEXT, last_ts TEXT, last_turn_id INTEGER, parts INTEGER, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS episode_last ON episode(last_ts);
"""

_RULES = """規則:
- 会話に書かれていることだけを書く。推測で補わない
- decisions は、オーナー（user）が決めた・選んだ・指示した・同意したことだけ。アシスタントの提案や推奨は、オーナーが受け入れたと
  会話から分かる場合だけ決定にする。受け入れが分からない提案は done に「〜を提案した」と書くか、open に「〜を決める」と書く
- オーナーが答えなかったためにアシスタントが既定の値で進めたこと、アシスタントが自分で選んだやり方（直接 main に push した、
  ファイル名を決めたなど）は、オーナーの決定にしない。必要なら done に「既定の〜で進めた」と書く
- 仮定や質問（「〜を追加したら」「〜できる？」「どちらがいい？」）を、実際の状態や決定として書かない
- オーナーとアシスタントを取り違えない。オーナーの環境・持ち物・所属は、オーナーが述べたものか、実際に確かめたものだけ
- 会話の途中で変えた・取り消した・やり直したことは、最後の状態だけを書く。片付いた未解決は open に残さない
- open は、オーナーかエージェントがこのあとやること・決めることだけ。アシスタントの申し出（「必要でしたら〜します」「〜も作れます」）は書かない
- done は成果を書く。報告や確認の手順を 1 つずつ並べず、同じ作業はまとめて多くても 5 項目
- 一般知識（どこでも通じる説明）、調べ物やニュースの中身、製品の仕様や価格は learned に書かない。オーナーの環境・プロジェクトについて
  分かったことだけを書く。調べ物だけの会話なら learned は空でよい
- 長く変わらない事実を優先する（公開か非公開か、どこに何があるか、どのマシンで何が動くか、守る制約、決まった手順）。
  その場かぎりの確認結果（ログの件数・一時的な状態・その時点の版の番号）は書かない
- 固有名詞（ホスト名・モデル名・ツール名・ファイル名・コマンド）は原文のまま正確に書く。検索の手がかりになる
- 秘密情報（トークン・パスワード・鍵・cookie）と、第三者の個人情報（氏名・メールアドレス・電話番号・学籍番号）は書かない。役割（「学生」など）で書く
- 日本語で書く。各配列は多くても 8 項目、1 項目 1 文。項目が無ければ空の配列
- 出力は JSON の値 1 つだけ"""

_SHAPE = """出力の形:
{"title": "会話の題（40 字以内）",
 "one_line": "何の会話で、どうなったかを 1 文で（80 字以内）",
 "done": ["やったこと"],
 "decisions": ["決めたこと（理由があれば含める）"],
 "learned": ["分かったこと（オーナーの環境・道具・プロジェクトについて、次に役立つもの）"],
 "open": ["未解決のこと・次にやること"]}"""

FIRST_SYSTEM = f"""あなたは、オーナー（user）と AI エージェント（assistant）の会話ログから、後で読み返すための要約を作る。

{_SHAPE}

{_RULES}"""

NEXT_SYSTEM = f"""あなたは、オーナー（user）と AI エージェント（assistant）の長い会話を、部分ごとに要約している。
前の部分までの「未解決」と「決定」（番号つき）と、続きの部分の会話ログが渡される。

- 続きの部分の要約を作る（done / decisions / learned / open は、この部分で起きたこと・分かったこと・残ったこと）
- closed: 前の部分までの未解決（O の番号）のうち、この部分で片付いた・不要になった・やらないことにしたもの
- revoked: 前の部分までの決定（D の番号）のうち、この部分で変えた・取り消したもの。変えた後の決定は decisions に書く
- 番号は渡されたものだけを使う。迷ったら閉じない
- title と one_line は、この部分の内容を表す

出力の形:
{{"title": "この部分の題（40 字以内）", "one_line": "この部分を 1 文で（80 字以内）",
 "done": [], "decisions": [], "learned": [], "open": [], "closed": ["O1"], "revoked": ["D2"]}}

{_RULES}"""

REDUCE_SYSTEM = f"""次は、オーナー（user）と AI エージェント（assistant）の 1 つの長い会話を、前から順に部分ごとに要約したものの列である。
片付いた未解決と取り消した決定は、すでに取り除いてある。これを会話全体の 1 つの要約にまとめる。

- どの部分の大事なことも残す（前半にも後半にも偏らない）。重複はまとめる
- 後の部分で変わったことは、後の部分の状態にする。後の部分で片付いた未解決は open に残さない
- 細かい手順や途中経過は、成果がわかる 1 項目にまとめる
- title と one_line は会話全体を表す
- 各配列は多くても {{limit}} 項目

{_SHAPE}

{_RULES}"""

# 続きの部分で閉じる・取り消す項目を指す番号の頭文字
ID_PREFIX = {"decisions": "D", "open": "O"}
DELTA_KEYS = ("closed", "revoked")

DELTA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"}, "one_line": {"type": "string"},
        **{k: {"type": "array", "items": {"type": "string"}} for k in (*SECTIONS, *DELTA_KEYS)},
    },
    "required": ["title", "one_line", *SECTIONS, *DELTA_KEYS],
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"}, "one_line": {"type": "string"},
        **{k: {"type": "array", "items": {"type": "string"}} for k in SECTIONS},
    },
    "required": ["title", "one_line", *SECTIONS],
}


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA_SQL)


def generator_id(model: str) -> str:
    return f"{GENERATOR}/{model}"


def step_key(generator: str, prev_key: str | None, chunk: str, title: str | None = None) -> str:
    """段の鍵。プロンプトに入るもの（生成器・前の段・会話の題・部分の本文）が同じなら同じ鍵になる。"""
    h = hashlib.sha256()
    for part in (generator, prev_key or "", title or "", chunk):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def chain_keys(generator: str, chunks: list[str], title: str | None = None) -> list[str]:
    keys: list[str] = []
    for c in chunks:
        keys.append(step_key(generator, keys[-1] if keys else None, c, title))
    return keys


class StepCache:
    """各段の結果の追記専用のキャッシュ（1 行 1 段）。同じ鍵が複数あれば最後の行を使う。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._rows: dict[str, dict[str, Any]] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue  # 書きかけの最後の行など
                if isinstance(row, dict) and row.get("key"):
                    self._rows[row["key"]] = row

    def get(self, key: str) -> dict[str, Any] | None:
        row = self._rows.get(key)
        return row["output"] if row else None

    def row(self, key: str) -> dict[str, Any] | None:
        return self._rows.get(key)

    def put(self, row: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._rows[row["key"]] = row

    def rows(self) -> list[dict[str, Any]]:
        return list(self._rows.values())

    def __len__(self) -> int:
        return len(self._rows)


def _flatten(value: Any) -> list[str]:
    """文字列の配列にそろえる（入れ子の配列や、項目が辞書で返ることがある）。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [" ".join(str(v) for v in value.values())]
    if isinstance(value, list):
        return [s for v in value for s in _flatten(v)]
    return [str(value)]


def normalize_output(value: Any, limit: int = SECTION_MAX) -> dict[str, Any] | None:
    """LLM の出力を決まった形にする（各欄 limit 項目まで）。形が違えば None。"""
    if not isinstance(value, dict) or not isinstance(value.get("title"), str):
        return None
    out: dict[str, Any] = {"title": value["title"].strip(), "one_line": str(value.get("one_line") or "").strip()}
    for k in SECTIONS:
        items = [s.strip() for s in _flatten(value.get(k)) if s and s.strip()]
        out[k] = list(dict.fromkeys(items))[:limit]
    return out


def scrub(text: str) -> str:
    """機械的に見つかる個人情報（メールアドレス・電話番号）と秘密情報を伏せる。"""
    text = mask(text)
    for pat in PII_PATTERNS:
        text = pat.sub(PII_MARK, text)
    return text


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _user_first(chunk: str, part: int, parts: int, title: str | None) -> str:
    head = f"会話の題: {title or '（無題）'}\n"
    if parts > 1:
        head += f"これは長い会話の第 {part}/{parts} 部分（最初の部分）。\n"
    return head + "\n会話ログ（[番号 話し手] 本文）:\n" + chunk


def active_items(parts: list[dict[str, Any]]) -> dict[str, list[tuple[int, int, str]]]:
    """前の部分までの、閉じられる項目（未解決・決定）に通し番号を付ける。{欄: [(部分の位置, 欄の中の位置, 文)]}（番号は 1 から）。"""
    out: dict[str, list[tuple[int, int, str]]] = {k: [] for k in ID_PREFIX}
    for pi, part in enumerate(parts):
        for k in ID_PREFIX:
            for ii, item in enumerate(part.get(k, [])):
                out[k].append((pi, ii, item))
    return out


def _user_next(parts: list[dict[str, Any]], chunk: str, part: int, total: int, title: str | None) -> str:
    items = active_items(parts)
    lines = []
    for k, label in (("open", "前の部分までの未解決"), ("decisions", "前の部分までの決定")):
        numbered = [(n, text) for n, (_, _, text) in enumerate(items[k], 1)][-CONTEXT_ITEMS_MAX:]
        lines.append(f"{label}:")
        lines += [f"  {ID_PREFIX[k]}{n}. {text}" for n, text in numbered] or ["  （なし）"]
    return (f"会話の題: {title or '（無題）'}\nこれは長い会話の第 {part}/{total} 部分。\n\n" + "\n".join(lines)
            + f"\n\n続きの部分の会話ログ（[番号 話し手] 本文）:\n{chunk}")


def normalize_delta(value: Any) -> dict[str, Any] | None:
    """続きの部分の出力（その部分の要約と、閉じる番号）を決まった形にする。形が違えば None。"""
    base = normalize_output(value)
    if base is None:
        return None
    for k in DELTA_KEYS:
        base[k] = [s.strip().upper() for s in _flatten(value.get(k)) if s and s.strip()]
    return base


def close_items(parts: list[dict[str, Any]], delta: dict[str, Any]) -> list[dict[str, Any]]:
    """前の部分の要約から、続きの部分で閉じた未解決・取り消した決定を外す（無い番号は無視する）。新しい列を返す。"""
    gone = set(delta.get("closed", [])) | set(delta.get("revoked", []))
    drop: set[tuple[str, int, int]] = set()
    for k, items in active_items(parts).items():
        for n, (pi, ii, _) in enumerate(items, 1):
            if f"{ID_PREFIX[k]}{n}" in gone:
                drop.add((k, pi, ii))
    out = []
    for pi, part in enumerate(parts):
        out.append({**part, **{k: [x for ii, x in enumerate(part.get(k, [])) if (k, pi, ii) not in drop] for k in ID_PREFIX}})
    return out


def final_limit(parts: int) -> int:
    return min(SECTION_MAX + FINAL_EXTRA_PER_PART * (parts - 1), FINAL_SECTION_MAX)


def _user_reduce(parts: list[dict[str, Any]], title: str | None) -> str:
    body = [{"部分": f"{i}/{len(parts)}", **{k: p.get(k, []) for k in ("title", *SECTIONS)}} for i, p in enumerate(parts, 1)]
    return f"会話の題: {title or '（無題）'}\n\n部分ごとの要約（前から順）:\n{json.dumps(body, ensure_ascii=False, indent=1)}"


@dataclass
class Stats:
    sessions: int = 0
    written: int = 0
    skipped_short: int = 0
    calls: int = 0
    cached_steps: int = 0
    errors: int = 0
    stopped_early: bool = False
    failed_sessions: list[str] = field(default_factory=list)
    seconds: float = 0.0


@dataclass
class Target:
    session_id: str
    title: str | None
    project: str | None
    last_turn_id: int
    last_ts: str | None


def pending(con: sqlite3.Connection, generator: str | tuple[str, ...], now: datetime, quiet_minutes: int = DEFAULT_QUIET_MINUTES,
            session_ids: list[str] | None = None, sources: tuple[str, ...] = SOURCES, min_turns: int = MIN_TURNS,
            exclude_projects: tuple[str, ...] = ()) -> list[Target]:
    """要約が無い・古い（会話が伸びた、生成器が変わった）会話を、新しい順に。続いているかもしれない会話は除く。

    generator は、作り終えたとみなす生成器（複数可。会話の種類で生成器を分けるとき）。
    """
    ensure_schema(con)
    generators = (generator,) if isinstance(generator, str) else generator
    cutoff = (now - timedelta(minutes=quiet_minutes)).replace(tzinfo=None).isoformat(timespec="seconds")
    where = [f"s.source IN ({','.join('?' * len(sources))})"]
    params: list[Any] = [*sources]
    if exclude_projects:
        where.append(f"coalesce(s.project, '') NOT IN ({','.join('?' * len(exclude_projects))})")
        params += exclude_projects
    if session_ids:
        where.append(f"s.id IN ({','.join('?' * len(session_ids))})")
        params += session_ids
    rows = con.execute(
        "SELECT s.id, s.title, s.project, MAX(t.id) AS last_id, MAX(t.ts) AS last_ts, COUNT(*) AS n,"
        " e.generator AS gen, e.last_turn_id AS done_id"
        " FROM session s JOIN turn t ON t.session_id = s.id AND t.sidechain = 0 AND t.role IN ('user', 'assistant', 'text')"
        " LEFT JOIN episode e ON e.session_id = s.id"
        f" WHERE {' AND '.join(where)} GROUP BY s.id ORDER BY last_ts DESC", params).fetchall()
    out = []
    for r in rows:
        if r["n"] < min_turns:
            continue
        if r["last_ts"] and r["last_ts"] > cutoff and not session_ids:
            continue
        if r["gen"] in generators and r["done_id"] is not None and r["done_id"] >= r["last_id"]:
            continue
        out.append(Target(r["id"], r["title"], r["project"], r["last_id"], r["last_ts"]))
    return out


def _store(con: sqlite3.Connection, session_id: str, generator: str, key: str, output: dict[str, Any], turns: list[sqlite3.Row],
           parts: int, created_at: str) -> None:
    sections = {k: [_clip(scrub(x), ITEM_MAX) for x in output.get(k, [])] for k in SECTIONS}
    con.execute(
        "INSERT INTO episode VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET"
        " generator = excluded.generator, input_key = excluded.input_key, title = excluded.title, one_line = excluded.one_line,"
        " sections = excluded.sections, first_ts = excluded.first_ts, last_ts = excluded.last_ts,"
        " last_turn_id = excluded.last_turn_id, parts = excluded.parts, created_at = excluded.created_at",
        (session_id, generator, key, _clip(scrub(output.get("title") or ""), TITLE_MAX), _clip(scrub(output.get("one_line") or ""), ONE_LINE_MAX),
         json.dumps(sections, ensure_ascii=False), turns[0]["ts"], turns[-1]["ts"], max(t["id"] for t in turns), parts, created_at))
    con.commit()


def _ask(llm: ChatLLM, system: str, user: str, schema: dict[str, Any], normalize: Callable[[Any], Any], stats: Stats, what: str) -> Any:
    for _ in range(2):  # 形が崩れたら 1 回だけやり直す
        stats.calls += 1
        out = normalize(llm.chat_json(system, user, schema))
        if out is not None:
            return out
    raise LLMError(f"要約の形が崩れた（{what}）")


def reduce_key(generator: str, last_key: str, title: str | None) -> str:
    return step_key(generator, last_key, "reduce", title)


def summarize(con: sqlite3.Connection, llm: ChatLLM, cache: StepCache, target: Target, generator: str, stats: Stats,
              now: Callable[[], datetime]) -> dict[str, Any] | None:
    """1 つの会話を要約する（キャッシュにある段は呼ばない）。できた要約を返す。LLM が失敗したら LLMError。"""
    turns = text_turns(con, target.session_id)
    chunks = chunk_lines(render_turns(turns))
    if len(turns) < MIN_TURNS or not chunks:
        stats.skipped_short += 1
        return None
    keys = chain_keys(generator, chunks, target.title)
    parts: list[dict[str, Any]] = []
    for i, (chunk, key) in enumerate(zip(chunks, keys)):
        cached = cache.get(key)
        if cached is not None:
            parts = cached["parts"]
            stats.cached_steps += 1
            continue
        t0 = time.monotonic()
        what = f"{target.session_id} の第 {i + 1} 部分"
        row: dict[str, Any] = {"key": key, "generator": generator, "session_id": target.session_id, "part": i + 1, "parts": len(chunks)}
        if not parts:
            out = _ask(llm, FIRST_SYSTEM, _user_first(chunk, i + 1, len(chunks), target.title), SCHEMA, normalize_output, stats, what)
            parts = [out]
        else:
            delta = _ask(llm, NEXT_SYSTEM, _user_next(parts, chunk, i + 1, len(chunks), target.title), DELTA_SCHEMA, normalize_delta,
                         stats, what)
            parts = [*close_items(parts, delta), {k: delta[k] for k in ("title", "one_line", *SECTIONS)}]
            row["closed"] = delta["closed"] + delta["revoked"]  # どの項目を閉じたかを、あとで確かめられるように残す
        cache.put(row | {"output": {"parts": parts}, "seconds": round(time.monotonic() - t0, 1),
                         "created_at": now().isoformat(timespec="seconds")})
    if len(parts) == 1:
        final, key = parts[0], keys[-1]
    else:
        key = reduce_key(generator, keys[-1], target.title)
        final = cache.get(key)
        if final is None:
            t0 = time.monotonic()
            limit = final_limit(len(parts))
            final = _ask(llm, REDUCE_SYSTEM.replace("{limit}", str(limit)), _user_reduce(parts, target.title), SCHEMA,
                         lambda v: normalize_output(v, limit), stats, f"{target.session_id} のまとめ")
            cache.put({"key": key, "generator": generator, "session_id": target.session_id, "part": "reduce", "parts": len(chunks),
                       "output": final, "seconds": round(time.monotonic() - t0, 1), "created_at": now().isoformat(timespec="seconds")})
        else:
            stats.cached_steps += 1
    _store(con, target.session_id, generator, key, final, turns, len(chunks), now().isoformat(timespec="seconds"))
    return final


def run(con: sqlite3.Connection, llm: ChatLLM, cache: StepCache, now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        quiet_minutes: int = DEFAULT_QUIET_MINUTES, limit: int | None = None, max_seconds: float | None = None,
        session_ids: list[str] | None = None, on_done: Callable[[Target, dict[str, Any]], None] | None = None) -> Stats:
    """要約が要る会話を新しい順に処理する。max_seconds を過ぎたら、次の会話に入らずに止める（続きは次の実行で）。"""
    generator = generator_id(llm.model)
    stats = Stats()
    started = time.monotonic()
    targets = pending(con, generator, now(), quiet_minutes, session_ids)
    for target in targets[:limit] if limit else targets:
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            stats.stopped_early = True
            break
        stats.sessions += 1
        try:
            out = summarize(con, llm, cache, target, generator, stats, now)
        except LLMError:
            stats.errors += 1
            stats.failed_sessions.append(target.session_id)
            continue
        if out is not None:
            stats.written += 1
            if on_done:
                on_done(target, out)
    stats.seconds = round(time.monotonic() - started, 1)
    return stats


def restore(con: sqlite3.Connection, cache: StepCache, model: str) -> int:
    """キャッシュから episode 表を作り直す（LLM は呼ばない）。全部の段がキャッシュにある会話だけ戻る。"""
    ensure_schema(con)
    generator = generator_id(model)
    restored = 0
    rows = con.execute(f"SELECT id, title FROM session WHERE source IN ({','.join('?' * len(SOURCES))})", SOURCES).fetchall()
    for sid, title in rows:
        turns = text_turns(con, sid)
        chunks = chunk_lines(render_turns(turns))
        if len(turns) < MIN_TURNS or not chunks:
            continue
        keys = chain_keys(generator, chunks, title)
        key = keys[-1] if len(chunks) == 1 else reduce_key(generator, keys[-1], title)
        row = cache.row(key)
        if row is None:
            continue
        output = row["output"]["parts"][0] if len(chunks) == 1 else row["output"]
        _store(con, sid, generator, key, output, turns, len(chunks), row.get("created_at") or "")
        restored += 1
    return restored


# ---- 読み出し（検索結果・セッションの画面・引き継ぎ・ホーム） ----

def _row_dict(r: sqlite3.Row) -> dict[str, Any]:
    sections = json.loads(r["sections"] or "{}")
    return {"session_id": r["session_id"], "title": r["title"], "one_line": r["one_line"], "generator": r["generator"],
            "first_ts": r["first_ts"], "last_ts": r["last_ts"], "created_at": r["created_at"], "parts": r["parts"],
            **{k: sections.get(k, []) for k in SECTIONS}}


def for_sessions(con: sqlite3.Connection, session_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not session_ids:
        return {}
    ensure_schema(con)
    rows = con.execute(f"SELECT * FROM episode WHERE session_id IN ({','.join('?' * len(session_ids))})", session_ids).fetchall()
    return {r["session_id"]: _row_dict(r) for r in rows}


def recent(con: sqlite3.Connection, project: str | None = None, limit: int = 10, since: str | None = None) -> list[dict[str, Any]]:
    """新しい順（最後の発話の時刻）。project を指定すればそのプロジェクトだけ。"""
    ensure_schema(con)
    where, params = ["1=1"], []
    if project:
        where.append("s.project = ?")
        params.append(project)
    if since:
        where.append("e.last_ts >= ?")
        params.append(since)
    rows = con.execute(
        f"SELECT e.*, s.project AS project FROM episode e JOIN session s ON s.id = e.session_id WHERE {' AND '.join(where)}"
        " ORDER BY e.last_ts DESC LIMIT ?", (*params, limit)).fetchall()
    return [_row_dict(r) | {"project": r["project"]} for r in rows]


def counts(con: sqlite3.Connection) -> dict[str, Any]:
    ensure_schema(con)
    total = con.execute(
        f"SELECT COUNT(*) FROM session WHERE source IN ({','.join('?' * len(SOURCES))})", SOURCES).fetchone()[0]
    by_gen = dict(con.execute("SELECT generator, COUNT(*) FROM episode GROUP BY 1").fetchall())
    return {"sessions": total, "episodes": sum(by_gen.values()), "by_generator": by_gen}
