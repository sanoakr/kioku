"""埋め込みと意味検索の索引（docs/design.md §7.2）。Ollama の埋め込み API と sqlite-vec を使う。"""
from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Protocol

import sqlite_vec

from .windows import EMBED_ROLES, build_windows

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3-embedding:4b"
BATCH_SIZE = 16
REQUEST_TIMEOUT_S = 900
# qwen3-embedding は問い合わせにだけ指示文を付ける（文書側は素のまま）
QUERY_TASK = "Given a search query, retrieve relevant passages from past conversations with AI agents"
KNN_CANDIDATES = 400


class EmbedError(RuntimeError):
    """埋め込みサービスに届かない、または応答が不正。"""


class ModelMismatch(RuntimeError):
    """索引を作ったときと埋め込みモデルが違う。`kioku embed --rebuild` で作り直す。"""


class Embedder(Protocol):
    model: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class OllamaEmbedder:
    def __init__(self, url: str = DEFAULT_OLLAMA_URL, model: str = DEFAULT_MODEL) -> None:
        self.url = url.rstrip("/")
        self.model = model

    def _embed(self, texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model, "input": texts, "keep_alive": "30m"}).encode()
        req = urllib.request.Request(f"{self.url}/api/embed", body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as res:
                data = json.load(res)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise EmbedError(f"Ollama ({self.url}) に届かない: {exc}") from exc
        vectors = data.get("embeddings")
        if not vectors or len(vectors) != len(texts):
            raise EmbedError(f"埋め込みの応答が不正: {str(data)[:200]}")
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._embed([f"Instruct: {QUERY_TASK}\nQuery: {text}"])[0]


def load_vec(con: sqlite3.Connection) -> None:
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)


def _meta(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def has_vectors(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT count(*) FROM chunk").fetchone()[0] > 0


def reset(con: sqlite3.Connection) -> None:
    """意味検索の索引を捨てる（モデルを替えるとき）。"""
    load_vec(con)
    con.execute("DROP TABLE IF EXISTS chunk_vec")
    con.execute("DELETE FROM chunk")
    con.execute("DELETE FROM meta WHERE key IN ('embed_model', 'embed_dim')")
    con.commit()


def _ensure_vec_table(con: sqlite3.Connection, model: str, dim: int) -> None:
    current = _meta(con, "embed_model")
    if current is not None and current != model:
        raise ModelMismatch(f"index built with {current}, current is {model}")
    if current is None:
        con.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS chunk_vec USING vec0(embedding float[{dim}] distance_metric=cosine)")
        _set_meta(con, "embed_model", model)
        _set_meta(con, "embed_dim", str(dim))


def _delete_chunks(con: sqlite3.Connection, ids: list[int]) -> None:
    for cid in ids:
        con.execute("DELETE FROM chunk_vec WHERE rowid = ?", (cid,))
        con.execute("DELETE FROM chunk WHERE id = ?", (cid,))


def embed_pending(
    con: sqlite3.Connection, embedder: Embedder, max_chunks: int | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """窓を作り直し、まだ埋め込んでいないものだけを埋め込む。途中で止めても次回は続きから進む。

    窓の識別は本文のハッシュ。会話が増えると最後の窓だけが変わるので、変わった分だけを入れ替える。
    新しい会話（started_at が新しい順）から処理する。
    """
    load_vec(con)
    current = _meta(con, "embed_model")
    if current is not None and current != embedder.model:
        raise ModelMismatch(f"index built with {current}, current is {embedder.model}")
    stats = {"added": 0, "removed": 0, "sessions": 0}
    sessions = con.execute("SELECT id, title FROM session ORDER BY started_at DESC").fetchall()
    for s in sessions:
        turns = [
            (r["id"], r["role"], r["text"]) for r in con.execute(
                f"SELECT id, role, text FROM turn WHERE session_id = ? AND role IN ({','.join('?' * len(EMBED_ROLES))})"
                " ORDER BY seq", (s["id"], *EMBED_ROLES))
        ]
        wanted = build_windows(s["title"], turns)
        have = {r["text_hash"]: r["id"] for r in con.execute("SELECT id, text_hash FROM chunk WHERE session_id = ?", (s["id"],))}
        wanted_hashes = {w.text_hash for w in wanted}
        stale = [cid for h, cid in have.items() if h not in wanted_hashes]
        new = [w for w in wanted if w.text_hash not in have]
        if not stale and not new:
            continue
        stats["sessions"] += 1
        _delete_chunks(con, stale)
        stats["removed"] += len(stale)
        for i in range(0, len(new), BATCH_SIZE):
            batch = new[i:i + BATCH_SIZE]
            if max_chunks is not None and stats["added"] >= max_chunks:
                break
            vectors = embedder.embed_documents([w.text for w in batch])
            _ensure_vec_table(con, embedder.model, len(vectors[0]))
            for w, vec in zip(batch, vectors):
                cid = con.execute(
                    "INSERT INTO chunk(session_id, first_turn, last_turn, text, text_hash) VALUES (?,?,?,?,?)",
                    (s["id"], w.first_turn, w.last_turn, w.text, w.text_hash)).lastrowid
                con.execute("INSERT INTO chunk_vec(rowid, embedding) VALUES (?, ?)", (cid, sqlite_vec.serialize_float32(vec)))
                stats["added"] += 1
            con.commit()
            if progress:
                progress(stats["added"], len(new))
        if max_chunks is not None and stats["added"] >= max_chunks:
            break
    con.commit()
    return stats


def nearest(con: sqlite3.Connection, vector: list[float], k: int = KNN_CANDIDATES) -> list[tuple[int, float]]:
    """(chunk.id, コサイン距離) を近い順に返す。まだ埋め込んでいなければ空。"""
    if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'chunk_vec'").fetchone() is None:
        return []
    load_vec(con)
    return [(r[0], r[1]) for r in con.execute(
        "SELECT rowid, distance FROM chunk_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance",
        (sqlite_vec.serialize_float32(vector), k))]
