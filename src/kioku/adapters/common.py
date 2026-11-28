"""アダプタ共通の小物。"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

HOME_PROJECT = "~"
# 他の PC（macOS の /Users/<名前>、Linux の /home/<名前>）のホームも同じように外す
ENCODED_HOME_RE = re.compile(r"^-(?:Users|home)-[^-]+")


def local_ts(value: str | None) -> str | None:
    """日時文字列をローカル時刻の 'YYYY-MM-DDTHH:MM:SS' にそろえる（UTC の 'Z' 付きも受ける）。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.isoformat(timespec="seconds")


def encode_cwd(cwd: str) -> str:
    """Claude Code が ~/.claude/projects の下に作るディレクトリ名と同じ符号化。"""
    return re.sub(r"[^A-Za-z0-9-]", "-", cwd)


def project_from_encoded(encoded: str, home: Path | None = None) -> str:
    """符号化済みのディレクトリ名から、ホームを除いたプロジェクト名を作る。

    '/' と '-' の区別は失われているので元のパスには戻せない。jsonl（cwd あり）と
    mempalace（パスのみ）で同じ名前になるよう、どちらもこの関数を通す。
    """
    prefix = encode_cwd(str(home)) if home else None
    m = re.match(re.escape(prefix), encoded) if prefix else ENCODED_HOME_RE.match(encoded)
    if m is None:
        return encoded.lstrip("-")
    rest = encoded[m.end():]
    if not rest:
        return HOME_PROJECT
    return rest[1:] if rest.startswith("-") else encoded.lstrip("-")
