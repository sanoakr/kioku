"""会話の対象（topic、docs/design.md §5.6、段階 R2）。

会話の要約（episode）から LLM で対象を取り出し、同じものを指す名前を 1 つにまとめて、対象ごとに会話を時系列でたどれるようにする。
材料は会話の原本と、そこから作った要約だけ（外の辞書や mempalace の entity は使わない。§4.2）。

- 取り出し：要約ごとに 1 回 LLM を呼ぶ。結果は `derived/topic-steps.jsonl`（追記のみ）に、要約の中身のハッシュを鍵に置く
- まとめ：表記の差（全角半角・大文字小文字・空白や記号）は機械的にまとめる。それ以外の似た名前（埋め込みの近い組）は、
  同じものかどうかを LLM に判定させ、名前の組を鍵に同じキャッシュに置く
- 表（`topic`・`topic_name`・`episode_topic`）はキャッシュから毎回作り直す（LLM も埋め込みも使わない）
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable

from . import episodes
from .batch.llm import ChatLLM, LLMError

# 生成器の版。プロンプトや決まりを変えたら上げる（キャッシュの鍵に入るので、上げた分だけ作り直す）
# v1: 中心の対象を 1〜6 件 → 判定役の評価で、ついでに出ただけの対象が 3 割、長い会話で中心の名前が抜けた（§5.6）
# v2: 作業・判断の対象になったものだけ、上の階層の名前、product の種類、長い会話は上限を上げる
GENERATOR = "topic-v2"
# merge v2: 版の番号とコードネームの取り違え（macOS 27 と macOS Tahoe）を防ぐ一文を足した
MERGE_GENERATOR = "topic-merge-v2"
CACHE_FILE = "topic-steps.jsonl"
NUM_CTX = 32768  # Ollama の既定（OLLAMA_CONTEXT_LENGTH）とそろえる。違う値で呼ぶとモデルを読み直す
KINDS = ("project", "machine", "software", "service", "product", "organization", "person", "event", "concept")
TOPICS_MAX = 5  # 1 会話に付ける対象の上限
TOPICS_MAX_LONG = 8  # 部分が LONG_PARTS 以上の長い会話の上限（話題が多い）
LONG_PARTS = 3
NAME_MAX = 40  # これより長い名前は見出しにならないので捨てる
# まとめの候補：埋め込みのコサイン類似度がこれ以上の、近い方から NEIGHBORS 個まで
MERGE_SIMILARITY = 0.80
NEIGHBORS = 5
CONTEXT_TITLES = 3  # まとめの判定に見せる、その名前が付いた会話の題の数
EMBED_BATCH = 64

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS topic(
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, key TEXT NOT NULL UNIQUE, kind TEXT,
    sessions INTEGER NOT NULL, first_ts TEXT, last_ts TEXT
);
CREATE TABLE IF NOT EXISTS topic_name(surface TEXT PRIMARY KEY, topic_id INTEGER NOT NULL, sessions INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS episode_topic(session_id TEXT NOT NULL, topic_id INTEGER NOT NULL, PRIMARY KEY(session_id, topic_id));
CREATE INDEX IF NOT EXISTS episode_topic_topic ON episode_topic(topic_id);
"""

SYSTEM = f"""あなたは、オーナー（user）と AI エージェントの会話の要約から、その会話が扱った「対象」を取り出す。
対象は、あとで「この対象についての会話を時系列でたどる」ための見出しになる。

入れるもの（多くても {{limit}} 件。少なくてよい）:
- その会話で、作業・判断・調べ物の対象になったもの。「この会話を、あとでこの名前で探すか」で選ぶ
- 固有の名前を持つもの: プロジェクト・リポジトリ、マシン・ホスト、ソフトウェア・ツール・ライブラリ・LLM のモデル、
  Web サービス・クラウドの製品、製品（機器の型番・書籍・論文）、組織・団体、授業・会議・行事、公開されている人物（著者・開発者・公人）
- 固有の名前を持たない主題（「確定申告」「ゼミの運営」など）は concept として、会話の主題であるときだけ、多くても 2 件。短い名詞句にする

入れないもの:
- 名前が出ただけのもの: 比べる候補として並んだだけの製品・店、記事やデータの出どころのサイト、配布先や環境として一言触れただけの
  マシン、アシスタントが頼まれずに付け足した話題。ただし、比べること自体が会話の主題なら、比べた対象を入れる
- 細かすぎる名前: ファイル名・関数名・設定項目・サービスのユニット名は入れず、それが属するプロジェクトや仕組みの名前にする
- オーナー本人と、第三者の個人（学生・同僚・家族など）の名前
- 秘密情報

名前の書き方:
- その対象を指すいちばん普通の表記にする（例: 「Ollama 0.40.16 のサーバー」ではなく「Ollama」）。
  ただし、型番・モデル名・版の違いが別のものを表すとき（qwen3.8 と qwen3.6、M4 と M5）は残す
- kind は {" / ".join(KINDS)} のどれか。machine はオーナーが使う実在の機械（PC・サーバー・ホスト）、product は買う・比べる製品や作品、
  software はプログラム・モデル・ライブラリ・プロトコル、event は授業・会議・行事
- 出力は JSON の値 1 つだけ: {{"topics": [{{"name": "名前", "kind": "software"}}]}}"""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"topics": {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)}},
        "required": ["name", "kind"]}}},
    "required": ["topics"],
}

MERGE_SYSTEM = """2 つの名前が、オーナーの会話の記録の中で同じ対象を指しているかを判定する。
それぞれの名前に、種類と、その名前が付いた会話の題を添える。

- same: 同じものの別の書き方（略称・正式名・表記ゆれ・言語の違い。例: Postgres と PostgreSQL、ローカルLLM と Local LLM）
- different: 別のもの。片方が他方の一部・部品・機能であるもの、型番・版・モデルの大きさが違うもの、
  同じ名前でも種類が違うもの（同名の組織とサービスなど）は different
- 版の番号とコードネーム（macOS 26 と Tahoe など）は、同じ版を指すと確かなときだけ same
- 迷ったら different
- 出力は JSON の値 1 つだけ: {"relation": "same"} か {"relation": "different"}"""

MERGE_SCHEMA: dict[str, Any] = {
    "type": "object", "properties": {"relation": {"type": "string", "enum": ["same", "different"]}}, "required": ["relation"]}

_KEY_STRIP = re.compile(r"[\s\-_・.。、,/／()（）「」\"'`]+")


def ensure_schema(con: sqlite3.Connection) -> None:
    episodes.ensure_schema(con)
    con.executescript(SCHEMA_SQL)


def generator_id(model: str) -> str:
    return f"{GENERATOR}/{model}"


def merge_generator_id(model: str) -> str:
    return f"{MERGE_GENERATOR}/{model}"


def name_key(name: str) -> str:
    """表記の差（全角半角・大文字小文字・空白や記号）を除いた鍵。同じ鍵の名前は同じ対象として機械的にまとめる。"""
    return _KEY_STRIP.sub("", unicodedata.normalize("NFKC", name)).casefold()


def _hash(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def user_text(e: dict[str, Any], project: str | None, cwd: str | None) -> str:
    """取り出しの入力：会話の題・作業フォルダ（あれば）・要約。"""
    lines = [f"会話の題: {e.get('title') or '（無題）'}"]
    if cwd:
        lines.append(f"作業フォルダ: {cwd}")
    elif project and project != "claude.ai":
        lines.append(f"プロジェクト: {project}")
    lines.append(f"一行: {e.get('one_line') or ''}")
    for k, label in episodes.SECTION_LABELS.items():
        if e.get(k):
            lines.append(f"{label}:\n" + "\n".join(f"- {x}" for x in e[k]))
    return "\n".join(lines)


def extract_key(generator: str, text: str) -> str:
    return _hash(generator, text)


def merge_key(generator: str, a: tuple[str, str], b: tuple[str, str]) -> str:
    """名前の組の鍵（順序によらない）。a・b は (名前, 種類)。"""
    x, y = sorted([a, b])
    return _hash(generator, *x, *y)


def topics_limit(parts: int | None) -> int:
    return TOPICS_MAX_LONG if (parts or 1) >= LONG_PARTS else TOPICS_MAX


def system_prompt_for(limit: int) -> str:
    return SYSTEM.replace("{limit}", str(limit))


def normalize_topics(value: Any, limit: int = TOPICS_MAX_LONG) -> list[dict[str, str]] | None:
    """LLM の出力を [{name, kind}] にする。形が違えば None。秘密情報・個人情報を含む名前、長すぎる名前は捨てる。"""
    if not isinstance(value, dict) or not isinstance(value.get("topics"), list):
        return None
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for t in value["topics"]:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str):
            continue
        name = re.sub(r"\s+", " ", t["name"]).strip()
        kind = t.get("kind") if t.get("kind") in KINDS else "concept"
        if not name or len(name) > NAME_MAX or episodes.scrub(name) != name or not name_key(name) or name_key(name) in seen:
            continue
        seen.add(name_key(name))
        out.append({"name": name, "kind": kind})
    return out[:limit]


def normalize_merge(value: Any) -> str | None:
    if isinstance(value, dict) and value.get("relation") in ("same", "different"):
        return value["relation"]
    return None


@dataclass
class Stats:
    extracted: int = 0
    judged: int = 0
    merged_pairs: int = 0
    calls: int = 0
    errors: int = 0
    stopped_early: bool = False
    topics: int = 0
    seconds: float = 0.0
    failed_sessions: list[str] = field(default_factory=list)


def _ask(llm: ChatLLM, system: str, user: str, schema: dict[str, Any], normalize: Callable[[Any], Any], stats: Stats) -> Any:
    for _ in range(2):  # 形が崩れたら 1 回だけやり直す
        stats.calls += 1
        out = normalize(llm.chat_json(system, user, schema))
        if out is not None:
            return out
    raise LLMError("対象の出力の形が崩れた")


def _inputs(con: sqlite3.Connection, generator: str) -> list[tuple[str, str, str, int]]:
    """要約のある会話ごとの (session_id, 取り出しの鍵, 入力, 対象の上限)。新しい順。"""
    rows = con.execute(
        "SELECT e.session_id, s.project, s.cwd FROM episode e JOIN session s ON s.id = e.session_id ORDER BY e.last_ts DESC").fetchall()
    eps = episodes.for_sessions(con, [r["session_id"] for r in rows])
    out = []
    for r in rows:
        e = eps[r["session_id"]]
        text = user_text(e, r["project"], r["cwd"])
        limit = topics_limit(e.get("parts"))
        out.append((r["session_id"], extract_key(generator, f"{limit}\0{text}"), text, limit))
    return out


def _over(started: float, max_seconds: float | None) -> bool:
    return max_seconds is not None and time.monotonic() - started > max_seconds


def extract(con: sqlite3.Connection, llm: ChatLLM, cache: episodes.StepCache, stats: Stats, started: float,
            max_seconds: float | None = None, limit: int | None = None, now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
            on_done: Callable[[str, list[dict[str, str]]], None] | None = None) -> None:
    """キャッシュに無い要約から対象を取り出す。"""
    generator = generator_id(llm.model)
    todo = [x for x in _inputs(con, generator) if cache.get(x[1]) is None]
    for sid, key, text, most in todo[:limit] if limit else todo:
        if _over(started, max_seconds):
            stats.stopped_early = True
            return
        try:
            topics = _ask(llm, system_prompt_for(most), text, SCHEMA, lambda v: normalize_topics(v, most), stats)
        except LLMError:
            stats.errors += 1
            stats.failed_sessions.append(sid)
            continue
        cache.put({"key": key, "generator": generator, "session_id": sid, "step": "extract", "output": topics,
                   "created_at": now().isoformat(timespec="seconds")})
        stats.extracted += 1
        if on_done:
            on_done(sid, topics)


@dataclass
class _Group:
    key: str
    surfaces: Counter = field(default_factory=Counter)
    kinds: Counter = field(default_factory=Counter)
    sessions: set[str] = field(default_factory=set)

    def name(self) -> str:
        # いちばん多く使われた書き方。同数なら短い方、さらに同じなら文字順（作り直しても同じになるように）
        return min(self.surfaces, key=lambda s: (-self.surfaces[s], len(s), s))

    def kind(self) -> str:
        return min(self.kinds, key=lambda k: (-self.kinds[k], k))


def _mentions(con: sqlite3.Connection, cache: episodes.StepCache, model: str) -> dict[str, list[dict[str, str]]]:
    """会話ごとの、キャッシュにある取り出しの結果。"""
    out = {}
    for sid, key, _, _ in _inputs(con, generator_id(model)):
        topics = cache.get(key)
        if topics is not None:
            out[sid] = topics
    return out


def _groups(mentions: dict[str, list[dict[str, str]]]) -> dict[str, _Group]:
    """表記の差だけを除いてまとめた名前の組（鍵 → 組）。"""
    groups: dict[str, _Group] = {}
    for sid, topics in mentions.items():
        for t in topics:
            g = groups.setdefault(name_key(t["name"]), _Group(name_key(t["name"])))
            g.surfaces[t["name"]] += 1
            g.kinds[t["kind"]] += 1
            g.sessions.add(sid)
    return groups


def _titles(con: sqlite3.Connection, sessions: Iterable[str], n: int = CONTEXT_TITLES) -> list[str]:
    ids = sorted(sessions)[:n]
    eps = episodes.for_sessions(con, ids)
    return [eps[i]["title"] for i in ids if i in eps]


def _candidate_pairs(groups: dict[str, _Group], embedder: Any) -> list[tuple[str, str]]:
    """埋め込みの近い組の候補（鍵の組。順序はそろえる）。"""
    import sqlite_vec

    from .embed import load_vec

    keys = sorted(groups)
    if len(keys) < 2:
        return []
    names = [groups[k].name() for k in keys]
    vectors: list[list[float]] = []
    for i in range(0, len(names), EMBED_BATCH):
        vectors += embedder.embed_documents(names[i:i + EMBED_BATCH])
    mem = sqlite3.connect(":memory:")
    load_vec(mem)
    mem.execute(f"CREATE VIRTUAL TABLE v USING vec0(embedding float[{len(vectors[0])}] distance_metric=cosine)")
    mem.executemany("INSERT INTO v(rowid, embedding) VALUES (?, ?)", [(i, sqlite_vec.serialize_float32(x)) for i, x in enumerate(vectors)])
    pairs: set[tuple[str, str]] = set()
    for i, vec in enumerate(vectors):
        rows = mem.execute("SELECT rowid, distance FROM v WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                           (sqlite_vec.serialize_float32(vec), NEIGHBORS + 1)).fetchall()
        for j, dist in rows:
            if j != i and 1 - dist >= MERGE_SIMILARITY:
                pairs.add(tuple(sorted((keys[i], keys[j]))))  # type: ignore[arg-type]
    mem.close()
    return sorted(pairs)


def judge_merges(con: sqlite3.Connection, llm: ChatLLM, embedder: Any, cache: episodes.StepCache, stats: Stats, started: float,
                 max_seconds: float | None = None, now: Callable[[], datetime] = lambda: datetime.now().astimezone()) -> None:
    """似た名前の組が同じ対象かを判定する（キャッシュにある組は呼ばない）。"""
    generator = merge_generator_id(llm.model)
    groups = _groups(_mentions(con, cache, llm.model))
    for ka, kb in _candidate_pairs(groups, embedder):
        a, b = groups[ka], groups[kb]
        key = merge_key(generator, (a.name(), a.kind()), (b.name(), b.kind()))
        if cache.get(key) is not None:
            continue
        if _over(started, max_seconds):
            stats.stopped_early = True
            return
        user = "\n\n".join(
            f"名前{label}: {g.name()}（種類: {g.kind()}）\nこの名前が付いた会話の題:\n" + "\n".join(f"- {t}" for t in _titles(con, g.sessions))
            for label, g in (("A", a), ("B", b)))
        try:
            relation = _ask(llm, MERGE_SYSTEM, user, MERGE_SCHEMA, normalize_merge, stats)
        except LLMError:
            stats.errors += 1
            continue
        cache.put({"key": key, "generator": generator, "step": "merge", "names": [a.name(), b.name()], "output": relation,
                   "created_at": now().isoformat(timespec="seconds")})
        stats.judged += 1


def build(con: sqlite3.Connection, cache: episodes.StepCache, model: str) -> int:
    """キャッシュから対象の表を作り直す（LLM も埋め込みも使わない）。対象の数を返す。"""
    ensure_schema(con)
    groups = _groups(_mentions(con, cache, model))
    # 同じと判定された組をつなぐ（判定は、いまの名前の組についてキャッシュにあるものだけ）
    parent = {k: k for k in groups}

    def root_of(k: str) -> str:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for ka, kb in _same_pairs(groups, cache, merge_generator_id(model)):
        a, b = root_of(ka), root_of(kb)
        if a != b:
            parent[max(a, b)] = min(a, b)
    merged: dict[str, _Group] = defaultdict(lambda: _Group(""))
    for k, g in groups.items():
        m = merged[root_of(k)]
        m.key = root_of(k)
        m.surfaces.update(g.surfaces)
        m.kinds.update(g.kinds)
        m.sessions |= g.sessions
    con.execute("DELETE FROM episode_topic")
    con.execute("DELETE FROM topic_name")
    con.execute("DELETE FROM topic")
    span = {r[0]: (r[1], r[2]) for r in con.execute("SELECT session_id, first_ts, last_ts FROM episode")}
    for root in sorted(merged):
        m = merged[root]
        times = [span[s] for s in m.sessions if s in span]
        cur = con.execute("INSERT INTO topic(name, key, kind, sessions, first_ts, last_ts) VALUES (?, ?, ?, ?, ?, ?)",
                          (m.name(), name_key(m.name()), m.kind(), len(m.sessions),
                           min((t[0] for t in times if t[0]), default=None), max((t[1] for t in times if t[1]), default=None)))
        tid = cur.lastrowid
        for k, g in groups.items():
            if root_of(k) == root:
                for surface, n in g.surfaces.items():
                    con.execute("INSERT OR IGNORE INTO topic_name VALUES (?, ?, ?)", (surface, tid, n))
        con.executemany("INSERT OR IGNORE INTO episode_topic VALUES (?, ?)", [(s, tid) for s in sorted(m.sessions)])
    con.commit()
    # 番号が変わったので、記述（§5.6、段階 R3）と対象のつながりを付け直す
    from . import claims

    claims.relink(con)
    return len(merged)


def _same_pairs(groups: dict[str, _Group], cache: episodes.StepCache, generator: str) -> list[tuple[str, str]]:
    """キャッシュにある「同じ」の判定のうち、いまの名前の組を指すもの（鍵の組）。名前と種類から判定の鍵を作り直して照らす。"""
    by_name: dict[str, list[tuple[str, str]]] = defaultdict(list)  # 名前 → [(種類, 組の鍵)]
    for k, g in groups.items():
        by_name[g.name()].append((g.kind(), k))
    out = []
    for row in cache.rows():
        names = row.get("names") or []
        if row.get("generator") != generator or row.get("output") != "same" or len(names) != 2:
            continue
        for kind_a, ka in by_name.get(names[0], []):
            for kind_b, kb in by_name.get(names[1], []):
                if merge_key(generator, (names[0], kind_a), (names[1], kind_b)) == row["key"]:
                    out.append((ka, kb))
    return out


def run(con: sqlite3.Connection, llm: ChatLLM, embedder: Any, cache: episodes.StepCache, max_seconds: float | None = None,
        limit: int | None = None, now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        on_done: Callable[[str, list[dict[str, str]]], None] | None = None) -> Stats:
    """取り出し → まとめの判定 → 表の作り直し。時間を過ぎたら残りは次の実行で（表はそこまでの分で作る）。"""
    ensure_schema(con)
    stats = Stats()
    started = time.monotonic()
    extract(con, llm, cache, stats, started, max_seconds, limit, now, on_done)
    if embedder is not None and not stats.stopped_early:
        judge_merges(con, llm, embedder, cache, stats, started, max_seconds, now)
    stats.topics = build(con, cache, llm.model)
    stats.merged_pairs = sum(1 for r in cache.rows() if r.get("generator") == merge_generator_id(llm.model) and r.get("output") == "same")
    stats.seconds = round(time.monotonic() - started, 1)
    return stats


# ---- 読み出し（対象の一覧・対象のページ・検索結果・セッションの画面） ----

def counts(con: sqlite3.Connection) -> dict[str, Any]:
    ensure_schema(con)
    return {"topics": con.execute("SELECT COUNT(*) FROM topic").fetchone()[0],
            "tagged_sessions": con.execute("SELECT COUNT(DISTINCT session_id) FROM episode_topic").fetchone()[0],
            "episodes": con.execute("SELECT COUNT(*) FROM episode").fetchone()[0]}


def list_topics(con: sqlite3.Connection, kind: str | None = None, min_sessions: int = 1, limit: int = 200,
                query: str | None = None) -> list[dict[str, Any]]:
    """会話の多い順（同数なら新しい順）。"""
    ensure_schema(con)
    where, params = ["sessions >= ?"], [min_sessions]
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if query:
        where.append("id IN (SELECT topic_id FROM topic_name WHERE surface LIKE ?)")
        params.append(f"%{query}%")
    rows = con.execute(f"SELECT * FROM topic WHERE {' AND '.join(where)} ORDER BY sessions DESC, last_ts DESC LIMIT ?",
                       (*params, limit)).fetchall()
    return [dict(r) for r in rows]


def find(con: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    """名前（どの書き方でも）から対象を引く。"""
    ensure_schema(con)
    row = con.execute("SELECT t.* FROM topic_name n JOIN topic t ON t.id = n.topic_id WHERE n.surface = ?", (name,)).fetchone()
    if row is None:
        row = con.execute("SELECT * FROM topic WHERE key = ?", (name_key(name),)).fetchone()
    return dict(row) if row else None


def page(con: sqlite3.Connection, name: str, related_limit: int = 12) -> dict[str, Any] | None:
    """対象のページ：別名、会話の時系列（新しい順）、一緒に出る対象。"""
    t = find(con, name)
    if t is None:
        return None
    aliases = [r[0] for r in con.execute("SELECT surface FROM topic_name WHERE topic_id = ? ORDER BY sessions DESC, surface", (t["id"],))]
    rows = con.execute(
        "SELECT e.*, s.project AS project, s.source AS source FROM episode_topic et JOIN episode e ON e.session_id = et.session_id"
        " JOIN session s ON s.id = e.session_id WHERE et.topic_id = ? ORDER BY e.last_ts DESC", (t["id"],)).fetchall()
    timeline = [episodes._row_dict(r) | {"project": r["project"], "source": r["source"]} for r in rows]
    related = [dict(r) for r in con.execute(
        "SELECT t.name, t.kind, COUNT(*) AS together FROM episode_topic a JOIN episode_topic b ON b.session_id = a.session_id"
        " AND b.topic_id != a.topic_id JOIN topic t ON t.id = b.topic_id WHERE a.topic_id = ?"
        " GROUP BY t.id ORDER BY together DESC, t.sessions DESC LIMIT ?", (t["id"], related_limit))]
    from . import claims

    return {"topic": t, "aliases": [a for a in aliases if a != t["name"]], "timeline": timeline, "related": related,
            "claims": claims.for_topic(con, t["id"])}


def for_sessions(con: sqlite3.Connection, session_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """会話ごとの対象（会話の多い対象から）。"""
    if not session_ids:
        return {}
    ensure_schema(con)
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in con.execute(
            "SELECT et.session_id, t.name, t.kind FROM episode_topic et JOIN topic t ON t.id = et.topic_id"
            f" WHERE et.session_id IN ({','.join('?' * len(session_ids))}) ORDER BY t.sessions DESC, t.name", session_ids):
        out[r["session_id"]].append({"name": r["name"], "kind": r["kind"]})
    return dict(out)
