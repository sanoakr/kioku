"""入口ごとの取り込み。元データを保管庫に入れてから索引に入れる（docs/design.md §6）。"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .adapters import claude_ai, claude_code, mempalace, mempalace_kg
from . import kg
from .kgevents import EventLog
from .archive import Archive
from .store import already_ingested, ingest_session, mark_ingested

COMMIT_EVERY = 200
ENTITY_DICTS_URI = "entity-dicts"


@dataclass
class Stats:
    sources: int = 0
    unchanged: int = 0
    sessions: int = 0
    ignored_sessions: int = 0
    turns_added: int = 0
    turns_skipped: int = 0
    turns_replaced: int = 0
    skipped_other_account: int = 0  # claude.ai：自分のアカウントではない（または不明な）会話を読み飛ばした件数

    def add(self, res) -> None:
        self.sessions += 1
        self.ignored_sessions += int(res.ignored_session)
        self.turns_added += res.added
        self.turns_skipped += res.skipped
        self.turns_replaced += res.replaced


def ingest_claude_code_file(
    con: sqlite3.Connection, archive: Archive, data: bytes, path: Path, host: str | None = None,
    mtime: float | None = None, stats: Stats | None = None,
) -> Stats:
    """jsonl 1 ファイル分を取り込む。path は元の PC でのパス（プロジェクト名をここから作る）。"""
    stats = stats or Stats()
    stats.sources += 1
    uri = f"file://{host}{path}" if host else f"file://{path}"
    sha = archive.put(data, "claude_code", uri, mtime)
    if already_ingested(con, uri, sha):
        stats.unchanged += 1
        return stats
    session = claude_code.parse(data, path, host)
    if session is not None:
        stats.add(ingest_session(con, session, sha))
    mark_ingested(con, uri, sha)
    return stats


def ingest_claude_code(con: sqlite3.Connection, archive: Archive, files: Iterable[Path]) -> Stats:
    stats = Stats()
    for i, path in enumerate(files, start=1):
        ingest_claude_code_file(con, archive, path.read_bytes(), path, claude_code.local_host(), path.stat().st_mtime, stats)
        if i % COMMIT_EVERY == 0:
            con.commit()
    con.commit()
    return stats


def archive_mempalace_session(archive: Archive, session) -> tuple[dict[str, str], str]:
    """セッションの元データを保管庫に入れる。(発話の ref → blob, 変更の検出に使うダイジェスト) を返す。"""
    blobs: dict[str, str] = {}
    shas: list[str] = []
    for ref, raw in session.raw_parts.items():
        if ref == mempalace.SESSION_PART:
            shas.append(archive.put(raw, "mempalace-session", f"mempalace-session:{session.id}"))
        else:
            blobs[ref] = archive.put(raw, "mempalace", f"mempalace:{ref}")
            shas.append(blobs[ref])
    # 保存の集合とメタデータが変わらなければ読み直さない
    return blobs, hashlib.sha256("\n".join(sorted(shas)).encode()).hexdigest()


def ingest_mempalace(con: sqlite3.Connection, archive: Archive, ui_db: Path) -> Stats:
    """mempalace のセッションを取り込む。元データは保存（親 drawer）単位で保管庫に入れる。"""
    stats = Stats()
    for i, session in enumerate(mempalace.read_sessions(ui_db), start=1):
        stats.sources += 1
        blobs, digest = archive_mempalace_session(archive, session)
        uri = f"mempalace:{session.id}"
        if already_ingested(con, uri, digest):
            stats.unchanged += 1
            continue
        stats.add(ingest_session(con, session, blobs))
        mark_ingested(con, uri, digest)
        if i % COMMIT_EVERY == 0:
            con.commit()
    con.commit()
    return stats


def ingest_claude_ai_conversation(con: sqlite3.Connection, archive: Archive, conv: dict, stats: Stats) -> None:
    stats.sources += 1
    data = claude_ai.canonical(conv)
    uri = f"claude_ai:{conv.get('uuid')}"
    sha = archive.put(data, "claude_ai", uri)
    # 版ごとに別の記録にする（同じ uri を共有すると、版が複数ある会話は毎回「変更あり」になる）
    version = f"{uri}@{sha[:16]}"
    if already_ingested(con, version, sha):
        stats.unchanged += 1
        return
    session = claude_ai.parse(conv)
    if session is not None:
        stats.add(ingest_session(con, session, sha))
    mark_ingested(con, version, sha)


def ingest_claude_ai_project(con: sqlite3.Connection, archive: Archive, proj: dict, stats: Stats) -> None:
    """プロジェクト 1 件を取り込む。版（内容）ごとに別の記録にする。"""
    stats.sources += 1
    data = claude_ai.canonical(proj)
    uri = f"{claude_ai.PROJECT_KIND}:{proj.get('uuid')}"
    sha = archive.put(data, claude_ai.PROJECT_KIND, uri)
    version = f"{uri}@{sha[:16]}"
    if already_ingested(con, version, sha):
        stats.unchanged += 1
        return
    session = claude_ai.parse_project(proj)
    if session is not None:
        stats.add(ingest_session(con, session, sha))
    mark_ingested(con, version, sha)


def ingest_claude_ai_memory(con: sqlite3.Connection, archive: Archive, mem: dict, stats: Stats) -> None:
    """メモリ 1 件（1 アカウント分）を取り込む。版（内容）ごとに別の記録にする。"""
    stats.sources += 1
    data = claude_ai.canonical(mem)
    uri = f"{claude_ai.MEMORY_KIND}:{mem.get('account_uuid')}"
    sha = archive.put(data, claude_ai.MEMORY_KIND, uri)
    version = f"{uri}@{sha[:16]}"
    if already_ingested(con, version, sha):
        stats.unchanged += 1
        return
    session = claude_ai.parse_memory(mem)
    if session is not None:
        stats.add(ingest_session(con, session, sha))
    mark_ingested(con, version, sha)


def ingest_claude_ai(con: sqlite3.Connection, archive: Archive, paths: list[Path], account: str) -> Stats:
    """claude.ai のエクスポートから、account（自分のアカウントの uuid）の会話だけを取り込む。

    同じ会話の版違いはすべて保管庫に残し、索引は uuid で重複を除く。他のアカウントの会話は保管庫にも入れない。
    """
    stats = Stats()
    claude_ai.SKIPPED.clear()
    for i, (conv, _path) in enumerate(claude_ai.read_conversations(paths, account), start=1):
        ingest_claude_ai_conversation(con, archive, conv, stats)
        if i % COMMIT_EVERY == 0:
            con.commit()
    con.commit()
    stats.skipped_other_account = claude_ai.SKIPPED["other_or_unknown_account"]
    return stats


def ingest_kg(con: sqlite3.Connection, archive: Archive, ui_db: Path | None, entity_dicts: list[Path]) -> dict:
    """mempalace の KG と entity 辞書を保管庫に入れ、変わっていれば KG の表を置き換える。"""
    changed = {"kg": False, "aliases": False}
    if ui_db is not None:
        data = mempalace_kg.read_kg(ui_db)
        sha = archive.put(mempalace_kg.canonical(data), mempalace_kg.KG_KIND, mempalace_kg.KG_URI)
        # ログを使い始める前の DB は、スナップショットが同じでもログへ移すために一度流す
        if not already_ingested(con, mempalace_kg.KG_URI, sha) or kg._meta(con, kg.APPLIED_KEY) is None:
            changed["kg"] = kg.import_snapshot(con, EventLog(archive.root), data)
            mark_ingested(con, mempalace_kg.KG_URI, sha)
    dicts = []
    shas = []
    for path in entity_dicts:
        if not path.exists():
            continue
        d = mempalace_kg.read_dict(path)
        dicts.append(d)
        shas.append(archive.put(mempalace_kg.canonical(d), mempalace_kg.DICT_KIND, f"{mempalace_kg.DICT_KIND}:{path.name}"))
    digest = hashlib.sha256("\n".join(sorted(shas)).encode()).hexdigest()
    if dicts and not already_ingested(con, ENTITY_DICTS_URI, digest):
        changed["aliases"] = kg.import_aliases(con, dicts)
        mark_ingested(con, ENTITY_DICTS_URI, digest)
    con.commit()
    return changed


class ExportError(ValueError):
    """エクスポートの zip を受け付けられない理由。"""


def _read_projects(zf: zipfile.ZipFile) -> list[dict]:
    """zip の projects/<uuid>.json（または projects.json）を読む。読めないものは飛ばす。"""
    out: list[dict] = []
    for n in zf.namelist():
        if not (n.endswith(".json") and (n.rsplit("/", 1)[-1] == "projects.json" or "/projects/" in f"/{n}")):
            continue
        try:
            data = json.loads(zf.read(n))
        except (json.JSONDecodeError, KeyError):
            continue
        out.extend(x for x in (data if isinstance(data, list) else [data]) if isinstance(x, dict) and x.get("uuid"))
    return out


def _memory_names(zf: zipfile.ZipFile) -> list[str]:
    """zip の memories/<uuid>.json の名前。中身は読まない。"""
    return [n for n in zf.namelist() if n.endswith(".json") and "/memories/" in f"/{n}"]


def _read_own_memories(zf: zipfile.ZipFile, names: list[str], uuid: str) -> list[dict]:
    """ファイル名が自分の uuid で、中身の account_uuid も自分のものだけを読む。"""
    out: list[dict] = []
    for n in names:
        if n.rsplit("/", 1)[-1] != f"{uuid}.json":
            continue
        try:
            data = json.loads(zf.read(n))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("account_uuid") == uuid:
            out.append(data)
    return out


def ingest_claude_ai_export_zip(con: sqlite3.Connection, archive: Archive, source: bytes | Path, account: str) -> dict:
    """claude.ai のエクスポート（zip）から、account（uuid かメールアドレス）の会話だけを取り込む。

    組織のエクスポートには他のメンバーの会話が全部入っている。zip はメモリ上で読み、自分以外の会話は
    ディスクに書かずに捨てる（保管庫にも入れない）。zip 自体も保存しない。返すのは件数だけ。
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source)
    except zipfile.BadZipFile as exc:
        raise ExportError("zip として読めない") from exc
    with zf:
        names = {n.rsplit("/", 1)[-1]: n for n in zf.namelist()}
        projects = _read_projects(zf)
        memory_names = _memory_names(zf)
        # エクスポートは会話・プロジェクト・メモリが別の zip に分かれることがあるので、どれか 1 つあれば受け付ける
        if "conversations.json" not in names and not projects and not memory_names:
            raise ExportError("conversations.json もプロジェクトもメモリも zip に無い（claude.ai のエクスポートではない）")
        users = json.loads(zf.read(names["users.json"])) if "users.json" in names else []
        try:
            uuid = claude_ai.resolve_account_in_users(account, users)
        except ValueError as exc:
            raise ExportError(str(exc)) from exc
        conversations = json.loads(zf.read(names["conversations.json"])) if "conversations.json" in names else []
        # メモリはファイル名が持ち主の uuid。自分のファイルだけを読み、他のメンバーのメモリは中身を開かない
        own_memories = _read_own_memories(zf, memory_names, uuid)
    stats = Stats()
    total = skipped = 0
    for conv in conversations if isinstance(conversations, list) else []:
        if not (isinstance(conv, dict) and isinstance(conv.get("chat_messages"), list)):
            continue
        total += 1
        if (conv.get("account") or {}).get("uuid") != uuid:
            skipped += 1
            continue
        ingest_claude_ai_conversation(con, archive, conv, stats)
    del conversations  # 他のメンバーの会話を含むので、すぐに手放す
    # プロジェクトも作成者（creator.uuid）で絞る。作成者が違う、または書かれていないものは捨てる
    projects_total = len(projects)
    own_projects = [p for p in projects if (p.get("creator") or {}).get("uuid") == uuid]
    pstats = Stats()
    for proj in own_projects:
        ingest_claude_ai_project(con, archive, proj, pstats)
    del projects
    mstats = Stats()
    for mem in own_memories:
        ingest_claude_ai_memory(con, archive, mem, mstats)
    con.commit()
    out = {"conversations_in_export": total, "own": total - skipped, "skipped_other_account": skipped,
           "sessions_added": stats.sessions, "turns_added": stats.turns_added, "unchanged": stats.unchanged,
           "projects_in_export": projects_total, "projects_own": len(own_projects),
           "project_sessions_added": pstats.sessions, "project_turns_added": pstats.turns_added,
           "memories_in_export": len(memory_names), "memories_own": len(own_memories),
           "memory_sessions_added": mstats.sessions, "memory_turns_added": mstats.turns_added}
    if total and total == skipped:
        out["warning"] = "自分のアカウントの会話が 1 件も無かった（アカウントの指定が違うか、account が書かれていない）"
    return out
