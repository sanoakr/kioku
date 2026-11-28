"""保管庫の台帳から索引（kioku.db）を作り直す（docs/design.md §4）。

保管庫は書き換えない。入口ごとに、台帳の最後の行（同じ URI の最新の版）から元データを読み、
取り込みと同じ処理を通す。意味検索の索引（chunk / chunk_vec）は作り直さない（`kioku embed` で作る）。
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path

from . import kg
from .adapters import claude_ai, claude_code, mempalace, mempalace_kg
from .archive import Archive
from .kgevents import EventLog
from .ingest import (
    ENTITY_DICTS_URI, Stats, archive_mempalace_session, ingest_claude_ai_conversation, ingest_claude_ai_memory, ingest_claude_ai_project, ingest_claude_code_file,
)
from . import notes
from .store import already_ingested, ingest_session, mark_ingested


class ReplayArchive(Archive):
    """再構築用。台帳と blob は読むだけで、put は何も書かずハッシュだけ返す。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.ledger = root / "sources.jsonl"
        self._seen = set()

    def put(self, data: bytes, kind: str, uri: str, mtime: float | None = None) -> str:
        return hashlib.sha256(data).hexdigest()


def _split_file_uri(uri: str) -> tuple[str | None, Path]:
    """'file://host/path' と 'file:///path' から (host, path) を取る。"""
    rest = uri.removeprefix("file://")
    if rest.startswith("/"):
        return None, Path(rest)
    host, _, path = rest.partition("/")
    return host or None, Path("/" + path)


def _latest(entries: list[dict], kind: str) -> dict[str, dict]:
    """kind の台帳行を URI ごとの最後の行にする。"""
    out: dict[str, dict] = {}
    for e in entries:
        if e["kind"] == kind:
            out[e["uri"]] = e
    return out


def rebuild(archive: Archive, con) -> dict[str, Stats]:
    replay = ReplayArchive(archive.root)
    entries = archive.entries()
    stats = {"claude_code": Stats(), "claude_ai": Stats(), "mempalace": Stats()}
    con.execute("DELETE FROM note")
    con.execute("DELETE FROM correction")

    for uri, e in _latest(entries, "claude_code").items():
        host, path = _split_file_uri(uri)
        ingest_claude_code_file(con, replay, archive.get(e["sha256"]), path, host, e.get("mtime"), stats["claude_code"])

    # claude.ai は版違いがそれぞれ別の元データなので、台帳の全行を取り込む（重複は uuid で除かれる）
    seen: set[tuple[str, str]] = set()
    for e in entries:
        if e["kind"] == "claude_ai" and (e["uri"], e["sha256"]) not in seen:
            seen.add((e["uri"], e["sha256"]))
            ingest_claude_ai_conversation(con, replay, json.loads(archive.get(e["sha256"])), stats["claude_ai"])

    for e in entries:
        if e["kind"] == claude_ai.PROJECT_KIND and (e["uri"], e["sha256"]) not in seen:
            seen.add((e["uri"], e["sha256"]))
            ingest_claude_ai_project(con, replay, json.loads(archive.get(e["sha256"])), stats["claude_ai"])
        if e["kind"] == claude_ai.MEMORY_KIND and (e["uri"], e["sha256"]) not in seen:
            seen.add((e["uri"], e["sha256"]))
            ingest_claude_ai_memory(con, replay, json.loads(archive.get(e["sha256"])), stats["claude_ai"])

    _rebuild_mempalace(archive, replay, con, entries, stats["mempalace"])
    for uri, e in _latest(entries, "note").items():
        notes._index(con, json.loads(archive.get(e["sha256"])), e["sha256"])
    _rebuild_kg(archive, con, entries)
    con.commit()
    return stats


def _rebuild_kg(archive: Archive, con, entries: list[dict]) -> None:
    # KG の事実はスナップショットではなく、追記ログの再生で作る（取り込みもログの事件になっている）
    kg.reset_kg(con)
    kg.apply_pending(con, EventLog(archive.root))
    latest = _latest(entries, mempalace_kg.KG_KIND).get(mempalace_kg.KG_URI)
    if latest:
        mark_ingested(con, mempalace_kg.KG_URI, latest["sha256"])
    dicts = _latest(entries, mempalace_kg.DICT_KIND)
    if dicts:
        kg.import_aliases(con, [json.loads(archive.get(e["sha256"])) for e in dicts.values()])
        digest = hashlib.sha256("\n".join(sorted(e["sha256"] for e in dicts.values())).encode()).hexdigest()
        mark_ingested(con, ENTITY_DICTS_URI, digest)


def _rebuild_mempalace(archive: Archive, replay: ReplayArchive, con, entries: list[dict], stats: Stats) -> None:
    saves = {uri.removeprefix("mempalace:"): e for uri, e in _latest(entries, "mempalace").items()}
    metas = {
        uri.removeprefix("mempalace-session:"): json.loads(archive.get(e["sha256"]))
        for uri, e in _latest(entries, "mempalace-session").items()
    }
    by_session: dict[str | None, dict[str, dict]] = defaultdict(dict)
    for ref, e in saves.items():
        for rec in json.loads(archive.get(e["sha256"])):
            by_session[rec.get("session_key")].setdefault(rec["id"], rec)

    def ingest(session) -> None:
        stats.sources += 1
        blobs, digest = archive_mempalace_session(replay, session)
        if already_ingested(con, f"mempalace:{session.id}", digest):
            stats.unchanged += 1
            return
        stats.add(ingest_session(con, session, {ref: saves[ref]["sha256"] for ref in blobs}))
        mark_ingested(con, f"mempalace:{session.id}", digest)

    for key, records in by_session.items():
        drawers = mempalace.sort_drawers(list(records.values()))
        if key is None:
            for pid, ds in mempalace._group([d for d in drawers if d.get("source_kind") == "diary"]):
                ingest(mempalace.diary_session(pid, ds))
            continue
        first = drawers[0]
        meta = metas.get(key) or {
            "key": key, "kind": first.get("source_kind"), "title": None, "wing": first.get("wing"),
            "source_path": first.get("source_path"), "started_at": None,
        }
        ingest(mempalace.session_from_records(meta, drawers))
