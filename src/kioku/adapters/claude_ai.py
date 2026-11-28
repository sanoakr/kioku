"""claude.ai のエクスポート（conversations.json と、会話ごとの JSON を集めたディレクトリ）。

1 会話 = {uuid, name, created_at, updated_at, chat_messages: [{uuid, sender, text, content: [...],
attachments, created_at}]}。同じ会話の版違いが複数のファイルに入っているので、メッセージの uuid を
重複判定に使い、何度流しても同じ結果になるようにする。
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from ..models import Role, Session, Source, Turn
from .common import local_ts

CLAUDE_AI_PROJECT = "claude.ai"
PROJECT_KIND = "claude_ai_project"
PROJECT_SESSION_PREFIX = "claude-project-"
MEMORY_KIND = "claude_ai_memory"
MEMORY_SESSION_PREFIX = "claude-memory-"
PROJECT_DOC_MAX = 20000
TOOL_INPUT_MAX = 2000
TOOL_RESULT_MAX = 4000
ATTACHMENT_MAX = 20000
SENDER_ROLES = {"human": Role.USER, "assistant": Role.ASSISTANT}


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"…（{len(text) - limit} 字省略）"


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _turns(msg: dict) -> list[Turn]:
    role = SENDER_ROLES.get(msg.get("sender"), Role.TEXT)
    ts = local_ts(msg.get("created_at"))
    uuid = msg.get("uuid", "")
    turns: list[Turn] = []

    def add(r: Role, text: str) -> None:
        if text.strip():
            turns.append(Turn(r, text, ts, f"{uuid}:{len(turns)}"))

    blocks = [b for b in msg.get("content") or [] if isinstance(b, dict)]
    if not blocks:
        add(role, msg.get("text") or "")  # content が空の古い形式は text に本文がある
    for b in blocks:
        kind = b.get("type")
        if kind == "text":
            add(role, b.get("text", ""))
        elif kind == "tool_use":
            # 項目の順序に依存しないよう sort_keys にする（保管庫の元データも並べ替えて保存している）
            args = json.dumps(b.get("input", {}), ensure_ascii=False, sort_keys=True)
            add(Role.TOOL_CALL, f"[{b.get('name')}] {_clip(args, TOOL_INPUT_MAX)}")
        elif kind == "tool_result":
            add(Role.TOOL_RESULT, _clip(_result_text(b), TOOL_RESULT_MAX))
        # thinking・injected_prompt_block・token_budget は保管庫には残るが索引しない
    for att in msg.get("attachments") or []:
        if isinstance(att, dict) and att.get("extracted_content"):
            add(Role.TEXT, f"[添付: {att.get('file_name', '')}]\n" + _clip(att["extracted_content"], ATTACHMENT_MAX))
    return turns


def parse(conv: dict) -> Session | None:
    turns: list[Turn] = []
    for msg in conv.get("chat_messages") or []:
        turns.extend(_turns(msg))
    if not conv.get("uuid") or not turns:
        return None
    return Session(
        id=conv["uuid"], source=Source.CLAUDE_AI, project=CLAUDE_AI_PROJECT,
        title=(conv.get("name") or "").strip() or None, turns=turns,
    )


def parse_project(proj: dict) -> Session | None:
    """claude.ai のプロジェクト（説明・指示・知識ドキュメント）を 1 セッションにする。ドキュメント 1 件 = 1 発話。"""
    if not proj.get("uuid"):
        return None
    ts = local_ts(proj.get("updated_at") or proj.get("created_at"))
    turns: list[Turn] = []
    head = "\n".join(x for x in (proj.get("description") or "", proj.get("prompt_template") or "") if x.strip())
    if head:
        turns.append(Turn(Role.TEXT, f"[プロジェクトの説明と指示]\n{head}", ts, "project"))
    for doc in proj.get("docs") or []:
        if isinstance(doc, dict) and (doc.get("content") or "").strip():
            turns.append(Turn(Role.TEXT, f"[知識ドキュメント: {doc.get('filename', '')}]\n" + _clip(doc["content"], PROJECT_DOC_MAX),
                              local_ts(doc.get("created_at")) or ts, f"doc:{doc.get('uuid', '')}"))
    if not turns:
        return None
    return Session(
        id=f"{PROJECT_SESSION_PREFIX}{proj['uuid']}", source=Source.CLAUDE_AI, project=f"{CLAUDE_AI_PROJECT}/project",
        title=(proj.get("name") or "").strip() or None, turns=turns,
    )


def _memory_text(value: object) -> str:
    """メモリの値は文字列のはずだが、構造のあるデータで来ても落とさず JSON にして残す。"""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False) if value else ""


def parse_memory(mem: dict) -> Session | None:
    """claude.ai のメモリ（会話から作られた要約、プロジェクトごとのメモリ、メモリファイル）を 1 アカウント 1 セッションにする。"""
    account = mem.get("account_uuid")
    if not account:
        return None
    turns: list[Turn] = []
    summary = _memory_text(mem.get("conversations_memory"))
    if summary.strip():
        turns.append(Turn(Role.TEXT, f"[メモリ: 会話から作られた要約]\n{summary}", None, "conversations"))
    projects = mem.get("project_memories")
    for pid, value in sorted(projects.items()) if isinstance(projects, dict) else []:
        text = _memory_text(value)
        if text.strip():
            turns.append(Turn(Role.TEXT, f"[メモリ: プロジェクト {pid}]\n{text}", None, f"project:{pid}"))
    for f in mem.get("memory_files") or []:
        if isinstance(f, dict) and (f.get("content") or "").strip():
            turns.append(Turn(Role.TEXT, f"[メモリファイル: {f.get('path', '')}]\n" + _clip(f["content"], PROJECT_DOC_MAX),
                              local_ts(f.get("updated_at")), f"file:{f.get('path', '')}"))
    if not turns:
        return None
    return Session(id=f"{MEMORY_SESSION_PREFIX}{account}", source=Source.CLAUDE_AI, project=f"{CLAUDE_AI_PROJECT}/memory",
                   title="claude.ai のメモリ", turns=turns)


def canonical(conv: dict) -> bytes:
    """保管庫に入れる 1 会話分の元データ（内容が同じなら同じバイト列）。"""
    return json.dumps(conv, ensure_ascii=False, sort_keys=True).encode("utf-8")


def read_conversations(paths: list[Path], account: str) -> Iterator[tuple[dict, str]]:
    """(会話, 元ファイルのパス) を返す。更新が古い順に並べ、最も新しい版が最後に来るようにする。

    account（claude.ai のアカウントの uuid）の会話だけを返す。組織のエクスポートには他のメンバーの会話が含まれるので、
    アカウントが違う会話と、アカウントが書かれていない会話は読み飛ばす（保管庫にも入れない）。
    読み飛ばした件数は SKIPPED に積む。
    """
    found: list[tuple[str, dict, str]] = []
    for root in paths:
        files = sorted(root.rglob("*.json")) if root.is_dir() else [root]
        for f in files:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for conv in data if isinstance(data, list) else [data]:
                if not (isinstance(conv, dict) and isinstance(conv.get("chat_messages"), list)):
                    continue
                if (conv.get("account") or {}).get("uuid") != account:
                    SKIPPED["other_or_unknown_account"] += 1
                    continue
                found.append((conv.get("updated_at") or "", conv, str(f)))
    for _, conv, path in sorted(found, key=lambda x: x[0]):
        yield conv, path


# 読み飛ばした会話の件数（アカウントが違う、または書かれていない）。取り込みの結果に載せる
SKIPPED: Counter[str] = Counter()


def resolve_account_in_users(value: str, users: list[dict]) -> str:
    """--account の値（uuid かメールアドレス）を uuid にする。メールアドレスは users.json の中身から引く。"""
    if "@" not in value:
        return value
    for u in users:
        if (u.get("email_address") or "").lower() == value.lower():
            return u["uuid"]
    raise ValueError(f"{value} に当たるユーザーが、エクスポートの users.json に見つからない")


def resolve_account(value: str, paths: list[Path]) -> str:
    """--account に渡された値を uuid にする。メールアドレスなら、エクスポートの users.json から引く。"""
    if "@" not in value:
        return value
    for root in paths:
        for users in ([root / "users.json"] if root.is_dir() else [root.parent / "users.json"]):
            if not users.exists():
                continue
            for u in json.loads(users.read_text(encoding="utf-8")):
                if (u.get("email_address") or "").lower() == value.lower():
                    return u["uuid"]
    raise ValueError(f"{value} に当たるユーザーが、エクスポートの users.json に見つからない")
