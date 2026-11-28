"""記述どうしの関連と置き換え（docs/design.md §5.6、段階 R4）。

新しい記述が古い記述を置き換える（古い方を閉じる）。何も消さない。
- 対象：「いまの値」を持つ記述（決定・状態・制約・好み・未解決）。出来事は新しい側にだけなる（未解決を片付けることがある）。
  分かったこと（learned）は入れない（2026-11-22 の決定）
- 候補：新しい記述ごとに、別の会話の、発言の時刻が前の対象の記述から、文の埋め込みが近い順に NEIGHBORS 件まで（類似度 MIN_SIMILARITY 以上）
- 判定：Claude が組を BATCH 件ずつまとめて、duplicate / update / resolve / conflict / unrelated と確信度を返す。
  記述の文だけでなく、会話の題・一行要約・出どころの発話の抜粋（秘密は伏せる）を渡す。呼び方は digest と同じ
  （gateway: 全件の作り直し、cli: 毎晩の分をサブスクで）
- 反映：update と resolve は、確信度が CLOSE_MIN_CONFIDENCE 以上で、新しい方の権限が古い方と同じか上のときだけ古い方を閉じる
  （valid_to = 新しい方の発言の時刻）。届かない判定と conflict は両方に注記を付けて残す。duplicate は裏付けの注記
- 判定は (判定器の版, 2 つの記述の種類・日付・文) のハッシュを鍵に `derived/link-steps.jsonl`（追記のみ）に置き、
  関連の表（claim_link）と記述の valid_to 以下の列は、毎回キャッシュから作り直す（LLM も埋め込みも使わない。`kioku links --apply`）
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import claims, episodes
from .batch.llm import LLMError, parse_json_lenient
from .mask import mask

# 判定器の版。プロンプトや渡す文脈を変えたら上げる
# v1: ローカルの LLM（qwen3.8:27b）が記述の文だけで 1 組ずつ判定。閉じた判定の正しさ 38%（判定役の評価）で使わない
# v2: Claude が組をまとめて、会話の題・一行要約・出どころの発話の抜粋つきで判定。Opus 5.5 で閉じた判定の正しさ 96%
GENERATOR = "link-v2"
DEFAULT_MODEL = "claude-opus-5-5"
CACHE_FILE = "link-steps.jsonl"
SUPERSEDABLE = ("decision", "state", "constraint", "preference", "open")  # 閉じられる側（いまの値を持つ）
NEWER_TYPES = (*SUPERSEDABLE, "event")  # 閉じる側。出来事は未解決を片付けることがある
RELATIONS = ("duplicate", "update", "resolve", "conflict", "unrelated")
ORIGIN_RANK = {"explicit": 0, "extracted": 1, "imported": 2}  # 小さいほど権限が高い
NEIGHBORS = 5
SEARCH_K = 40  # 近い順にこの数を見て、条件に合うものから NEIGHBORS 件を取る
MIN_SIMILARITY = 0.70
CLOSE_MIN_CONFIDENCE = 0.7
EMBED_BATCH = 64
BATCH = 15  # 1 回の呼び出しで判定する組の数
TURN_CHARS = 600  # 出どころの発話の抜粋の長さ

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS claim_link(
    older TEXT NOT NULL, newer TEXT NOT NULL, relation TEXT NOT NULL, confidence REAL, reason TEXT, applied TEXT, generator TEXT NOT NULL,
    PRIMARY KEY(older, newer)
);
CREATE INDEX IF NOT EXISTS claim_link_newer ON claim_link(newer);
"""

SYSTEM = """オーナーと AI エージェントの過去の会話から取り出した記述（claim）の組を判定する。各組は、古い方と新しい方の記述で、
それぞれ型・発言の日付・記述の文・その会話の題と一行要約・記述の出どころの発話（抜粋）が付く。

目的: 新しい方が出たあと、古い方を「もう現在のことではない」として隠してよいかを決める。隠すのは確かなときだけ。

relation:
- update: 同じ対象の同じ項目について値が変わり、古い方はもう正しくない
- resolve: 古い方の未解決のこと・予定（open）が、新しい方で済んだ・片付いた
- duplicate: 同じ内容か、新しい方が詳しく言い直しただけ。古い方はいまも正しい
- conflict: 同じ項目で食い違うが、どちらが現在か決められない
- unrelated: 別の対象・別の項目・別のプロジェクトやマシン、または両方同時に成り立つ

規則:
- 主語や語が似ていても、プロジェクト・マシン・リポジトリ・範囲が違えば unrelated
- 新しい値が加わっただけ（複数の値を同時に持てる項目）は unrelated
- 新しい方が古い方を詳しくしただけ・同じ方針の続きは duplicate（update にしない）
- 文脈（会話の題・抜粋）から、同じものについての話だと分かる場合だけ update / resolve にする。迷ったら update / resolve にしない
- confidence は、古い方を隠してよいことへの確信（0〜1）

出力は JSON の配列 1 つだけ: [{"id": "...", "relation": "...", "confidence": 0.0, "reason": "1 文"}]。全部の組に答える。"""


def ensure_schema(con: sqlite3.Connection) -> None:
    claims.ensure_schema(con)
    con.executescript(SCHEMA_SQL)


def generator_id(model: str) -> str:
    return f"{GENERATOR}/{model}"


def _date(c: dict[str, Any]) -> str:
    return (c.get("observed_at") or "")[:10] or "不明"


def pair_key(generator: str, older: dict[str, Any], newer: dict[str, Any]) -> str:
    """判定の鍵。判定器と 2 つの記述の種類・日付・文が同じなら同じ鍵になる（文脈が少し変わっても判定し直さない）。"""
    h = hashlib.sha256()
    for part in (generator, older["type"], _date(older), older["text"], newer["type"], _date(newer), newer["text"]):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def normalize(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("relation") not in RELATIONS:
        return None
    try:
        conf = float(value.get("confidence"))
    except (TypeError, ValueError):
        conf = 0.5
    return {"relation": value["relation"], "confidence": max(0.0, min(1.0, conf)), "reason": str(value.get("reason") or "")[:300]}


def _claims(con: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """いまの記述（鍵 → 記述）。同じ鍵が重なれば最初のもの。"""
    out: dict[str, dict[str, Any]] = {}
    for r in con.execute("SELECT key, session_id, origin, type, text, observed_at, turn_id FROM claim WHERE key IS NOT NULL ORDER BY observed_at, id"):
        out.setdefault(r["key"], dict(r))
    return out


@dataclass
class Stats:
    claims: int = 0
    candidates: int = 0
    judged: int = 0
    cached: int = 0
    calls: int = 0
    errors: int = 0
    stopped_early: bool = False
    closed: int = 0
    flagged: int = 0
    seconds: float = 0.0
    by_relation: dict[str, int] = field(default_factory=dict)


def candidates(con: sqlite3.Connection, embedder: Any) -> list[tuple[str, str]]:
    """判定する組の候補（古い方の鍵, 新しい方の鍵）。新しい方は新しい順に並べる。"""
    import sqlite_vec

    from .embed import load_vec

    rows = [c for c in _claims(con).values() if c["type"] in NEWER_TYPES and c["observed_at"]]
    if len(rows) < 2:
        return []
    texts = [c["text"] for c in rows]
    vectors: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        vectors += embedder.embed_documents(texts[i:i + EMBED_BATCH])
    mem = sqlite3.connect(":memory:")
    load_vec(mem)
    mem.execute(f"CREATE VIRTUAL TABLE v USING vec0(embedding float[{len(vectors[0])}] distance_metric=cosine)")
    mem.executemany("INSERT INTO v(rowid, embedding) VALUES (?, ?)", [(i, sqlite_vec.serialize_float32(x)) for i, x in enumerate(vectors)])
    pairs: list[tuple[str, str]] = []
    order = sorted(range(len(rows)), key=lambda i: rows[i]["observed_at"], reverse=True)
    for i in order:
        newer = rows[i]
        found = 0
        for j, dist in mem.execute("SELECT rowid, distance FROM v WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                                   (sqlite_vec.serialize_float32(vectors[i]), SEARCH_K)):
            older = rows[j]
            if j == i or 1 - dist < MIN_SIMILARITY:
                continue
            if older["type"] not in SUPERSEDABLE or older["session_id"] == newer["session_id"] or not older["observed_at"] < newer["observed_at"]:
                continue
            pairs.append((older["key"], newer["key"]))
            found += 1
            if found >= NEIGHBORS:
                break
    mem.close()
    return pairs


def _context(con: sqlite3.Connection, c: dict[str, Any], summaries: dict[str, dict[str, Any]]) -> str:
    """判定に渡す 1 つの記述：型・日付・文・会話の題と一行要約・出どころの発話の抜粋（秘密は伏せる）。"""
    e = summaries.get(c["session_id"]) or {}
    turn = con.execute("SELECT text FROM turn WHERE id = ?", (c["turn_id"],)).fetchone() if c.get("turn_id") else None
    excerpt = " ".join(mask(turn[0])[:TURN_CHARS].split()) if turn else "（なし）"
    return (f"  型: {c['type']} / 日付: {_date(c)}\n  記述: {c['text']}\n"
            f"  会話: {e.get('title') or '（不明）'}／{e.get('one_line') or ''}\n  出どころの抜粋: {excerpt}")


def user_text(con: sqlite3.Connection, batch: list[tuple[dict[str, Any], dict[str, Any]]]) -> str:
    sessions = sorted({c["session_id"] for pair in batch for c in pair})
    summaries = episodes.for_sessions(con, sessions)
    return "\n\n".join(f"[p{n}]\n古い方:\n{_context(con, o, summaries)}\n新しい方:\n{_context(con, w, summaries)}"
                       for n, (o, w) in enumerate(batch, 1))


def parse_batch(text: str, size: int) -> dict[int, dict[str, Any]]:
    """まとめた判定の応答から、組の番号（1 始まり）→ 判定。形の崩れた答えは落とす。"""
    try:
        value = parse_json_lenient(text)
    except ValueError:
        return {}
    if isinstance(value, dict):
        value = next((v for v in value.values() if isinstance(v, list)), [])
    out: dict[int, dict[str, Any]] = {}
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("id") or "").strip().lstrip("[").rstrip("]").lower().removeprefix("p")
        if not ident.isdigit() or not 1 <= int(ident) <= size:
            continue
        got = normalize(item)
        if got is not None:
            out[int(ident)] = got
    return out


def judge(con: sqlite3.Connection, backend: Any, cache: episodes.StepCache, pairs: list[tuple[str, str]], stats: Stats,
          max_seconds: float | None = None, workers: int = 1, now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
          on_done: Callable[[dict[str, Any]], None] | None = None) -> None:
    """キャッシュに無い組を BATCH 件ずつ判定する。max_seconds を過ぎたら新しい呼び出しを始めない（続きは次の実行で）。"""
    generator = generator_id(backend.model)
    cs = _claims(con)
    todo: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    seen: set[str] = set()
    for ok, nk in pairs:
        older, newer = cs[ok], cs[nk]
        key = pair_key(generator, older, newer)
        if cache.get(key) is not None or key in seen:
            stats.cached += 1
            continue
        seen.add(key)
        todo.append((key, older, newer))
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    # 本文は主のスレッドで作る（SQLite の接続はスレッドをまたがない）
    prompts = [user_text(con, [(o, w) for _, o, w in b]) for b in batches]
    started = time.monotonic()

    def call(n: int) -> tuple[int, dict[int, dict[str, Any]] | None]:
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            return n, None
        got: dict[int, dict[str, Any]] = {}
        for _ in range(2):  # 答えの欠けた・崩れたものがあれば 1 回だけやり直す
            stats.calls += 1
            try:
                text, _usage = backend.complete(SYSTEM, prompts[n])
            except LLMError:
                break
            got |= parse_batch(text, len(batches[n]))
            if len(got) == len(batches[n]):
                break
        return n, got

    with ThreadPoolExecutor(max(1, workers)) as ex:
        for n, got in ex.map(call, range(len(batches))):
            if got is None:
                stats.stopped_early = True
                continue
            for i, (key, older, newer) in enumerate(batches[n], 1):
                if i not in got:
                    stats.errors += 1
                    continue
                row = {"key": key, "generator": generator, "older": older["key"], "newer": newer["key"], "output": got[i],
                       "created_at": now().isoformat(timespec="seconds")}
                cache.put(row)
                stats.judged += 1
                if on_done:
                    on_done(row)


def apply(con: sqlite3.Connection, cache: episodes.StepCache, model: str = DEFAULT_MODEL, stats: Stats | None = None,
          review_cache: episodes.StepCache | None = None) -> Stats:
    """キャッシュの判定から関連の表と、記述の valid_to・closed_by・closed_as・flags を作り直す（LLM は使わない）。記述の表の後に呼ぶ。"""
    ensure_schema(con)
    stats = stats or Stats()
    generator = generator_id(model)
    cs = _claims(con)
    con.execute("DELETE FROM claim_link")
    con.execute("UPDATE claim SET valid_to = NULL, closed_by = NULL, closed_as = NULL, flags = NULL, confirmed_at = NULL")
    closes: dict[str, tuple[str, str, str]] = {}  # 古い方 → (valid_to, 新しい方, 関係)。いちばん早く閉じたもの
    flags: dict[str, set[str]] = {}
    by_relation: dict[str, int] = {}
    for row in cache.rows():
        if row.get("generator") != generator:
            continue
        older, newer = cs.get(row.get("older")), cs.get(row.get("newer"))
        if older is None or newer is None or pair_key(generator, older, newer) != row["key"]:
            continue  # いまの記述の組ではない（記述が変わった・消えた）
        out = row["output"]
        rel, conf = out["relation"], out["confidence"]
        by_relation[rel] = by_relation.get(rel, 0) + 1
        applied = "none"
        if rel in ("update", "resolve"):
            closable = older["type"] in SUPERSEDABLE and (rel == "update" or older["type"] == "open")
            allowed = ORIGIN_RANK.get(newer["origin"], 9) <= ORIGIN_RANK.get(older["origin"], 9)
            if closable and allowed and conf >= CLOSE_MIN_CONFIDENCE:
                prev = closes.get(older["key"])
                if prev is None or newer["observed_at"] < prev[0]:
                    closes[older["key"]] = (newer["observed_at"], newer["key"], rel)
                applied = "closed"
            else:
                # 確信が足りない・権限が下・閉じられない種類：閉じずに、置き換えの可能性を注記する
                flags.setdefault(older["key"], set()).add(f"maybe_{rel}:{newer['key']}")
                applied = "flagged"
        elif rel == "conflict":
            flags.setdefault(older["key"], set()).add(f"conflict:{newer['key']}")
            flags.setdefault(newer["key"], set()).add(f"conflict:{older['key']}")
            applied = "flagged"
        elif rel == "duplicate":
            flags.setdefault(older["key"], set()).add(f"supported_by:{newer['key']}")
            applied = "supported"
        con.execute("INSERT OR REPLACE INTO claim_link VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (older["key"], newer["key"], rel, conf, out.get("reason"), applied, generator))
    for key, (valid_to, by, rel) in closes.items():
        con.execute("UPDATE claim SET valid_to = ?, closed_by = ?, closed_as = ? WHERE key = ?", (valid_to, by, rel, key))
    for key, fs in flags.items():
        con.execute("UPDATE claim SET flags = ? WHERE key = ?", (json.dumps(sorted(fs), ensure_ascii=False), key))
    from . import corrections, review  # 循環を避けて、ここで読む

    if review.ENABLED and review_cache is not None:
        review.apply_cached(con, review_cache)  # 対象ごとの整理（§5.9 の R7）。置き換えのあと、訂正の前
    corrections.apply(con)  # オーナーの訂正は自動の判定より強いので、最後に当てる（§5.8）
    con.commit()
    stats.closed = len(closes)
    stats.flagged = len(flags)
    stats.by_relation = by_relation
    return stats


def run(con: sqlite3.Connection, backend: Any, embedder: Any, cache: episodes.StepCache, max_seconds: float | None = None,
        workers: int = 1, now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        on_done: Callable[[dict[str, Any]], None] | None = None, review_cache: episodes.StepCache | None = None) -> Stats:
    """候補 → 判定 → 反映。"""
    ensure_schema(con)
    stats = Stats()
    started = time.monotonic()
    stats.claims = len(_claims(con))
    pairs = candidates(con, embedder)
    stats.candidates = len(pairs)
    judge(con, backend, cache, pairs, stats, max_seconds, workers, now, on_done)
    apply(con, cache, backend.model, stats, review_cache)
    stats.seconds = round(time.monotonic() - started, 1)
    return stats


def counts(con: sqlite3.Connection) -> dict[str, Any]:
    ensure_schema(con)
    return {"links": dict(con.execute("SELECT relation, COUNT(*) FROM claim_link GROUP BY 1").fetchall()),
            "closed": con.execute("SELECT COUNT(*) FROM claim WHERE valid_to IS NOT NULL").fetchone()[0],
            "flagged": con.execute("SELECT COUNT(*) FROM claim WHERE flags IS NOT NULL").fetchone()[0],
            "current": con.execute(f"SELECT COUNT(*) FROM claim WHERE valid_to IS NULL AND type IN ({','.join('?' * len(SUPERSEDABLE))})",
                                   SUPERSEDABLE).fetchone()[0]}
