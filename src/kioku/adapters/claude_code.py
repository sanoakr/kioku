"""Claude Code の会話ログ（~/.claude/projects/<符号化した cwd>/<session>.jsonl）。

1 行 1 レコード。user / assistant レコードの message.content を発話に変える。
thinking は保管庫には残るが索引しない（docs/design.md §5.2）。
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

from ..models import Role, Session, Source, Turn
from .common import local_ts, project_from_encoded

# Claude.app の Cowork（ローカルのエージェントモード）の会話ログは、同じ形式の jsonl が
# ~/Library/Application Support/Claude/local-agent-mode-sessions/ の下に出る。cwd は会話ごとに変わる
# 仮の名前（/sessions/<ランダム>）なので、プロジェクト名はまとめて 1 つにする（会話ごとに増やさない）
COWORK_DIR_NAME = "local-agent-mode-sessions"
COWORK_PROJECT = "claude-app/cowork"
TOOL_INPUT_MAX = 2000
TOOL_RESULT_MAX = 4000


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"…（{len(text) - limit} 字省略）"


def _tool_result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _turns_from_record(rec: dict, line_no: int) -> list[Turn]:
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return []
    ts = local_ts(rec.get("timestamp"))
    ref = f"L{line_no}"
    side = bool(rec.get("isSidechain"))
    is_user = rec.get("type") == "user"
    text_role = Role.META if rec.get("isMeta") else (Role.USER if is_user else Role.ASSISTANT)
    content = msg.get("content")
    if isinstance(content, str):
        return [Turn(text_role, content, ts, ref, side)] if content.strip() else []
    turns: list[Turn] = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and block.get("text", "").strip():
            turns.append(Turn(text_role, block["text"], ts, ref, side))
        elif kind == "tool_use":
            args = json.dumps(block.get("input", {}), ensure_ascii=False)
            turns.append(Turn(Role.TOOL_CALL, f"[{block.get('name')}] {_clip(args, TOOL_INPUT_MAX)}", ts, ref, side))
        elif kind == "tool_result":
            text = _tool_result_text(block)
            if text.strip():
                turns.append(Turn(Role.TOOL_RESULT, _clip(text, TOOL_RESULT_MAX), ts, ref, side))
    return turns


def project_for(path: Path) -> str:
    """元の PC でのパスからプロジェクト名を作る。Cowork は固定、Claude Code は親ディレクトリ名（符号化済み）から。"""
    if COWORK_DIR_NAME in path.parts:
        return COWORK_PROJECT
    # パスと cwd のどちらからでも同じ名前になるよう、親ディレクトリ名（符号化済み）から作る
    return project_from_encoded(path.parent.name)


def parse(data: bytes, path: Path, host: str | None = None) -> Session | None:
    """jsonl 1 ファイルを 1 セッションにする。発話が無ければ None。host は元の PC の名前（不明なら None）。"""
    session_id = None
    cwd = None
    title = None
    turns: list[Turn] = []
    for line_no, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), start=1):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        session_id = session_id or rec.get("sessionId")
        cwd = rec.get("cwd") or cwd
        if rec.get("type") == "ai-title" and rec.get("aiTitle"):
            title = rec["aiTitle"]
        if rec.get("type") in ("user", "assistant"):
            turns.extend(_turns_from_record(rec, line_no))
    if not turns:
        return None
    return Session(
        id=session_id or path.stem,
        source=Source.CLAUDE_CODE,
        project=project_for(path),
        cwd=cwd,
        host=host,
        title=title,
        turns=turns,
    )


def local_host() -> str:
    """この PC の名前（取り込みの記録と、サーバーが受け取る X-Kioku-Host に使う）。"""
    return socket.gethostname().split(".")[0]


def find_files(root: Path) -> list[Path]:
    return sorted(root.glob("*/*.jsonl"))
