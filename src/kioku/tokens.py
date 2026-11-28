"""用途を絞ったトークン（docs/design.md §8.2）。

kioku の主のトークン（`~/.kioku/token`）は、MCP・会話ログの受け口・ノートと KG の追記のすべてに使える。ほかのサービス（hibi など）には、
必要な権限だけを持つトークンを別に発行する。

- 権限：read（`GET /v1/daily` などの読み出しの口）、correct（訂正の受け口。次の段階で作る）。MCP と受け口は主のトークンだけ
- 置き場所：`~/.kioku/tokens/<名前>.json`（0600）に、名前・権限・トークンの SHA-256・作った時刻だけを置く。トークンそのものは保存しない
- 発行：`kioku token create <名前> --scope read,correct --out <ファイル>`。トークンは --out のファイル（0600）にだけ書き、画面には出さない
- 取り消し：`kioku token revoke <名前>`（ファイルを消す。トークンは保管庫の正本ではない設定なので、消してよい）
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

SCOPES = ("read", "correct")
FULL = "*"
TOKEN_BYTES = 32
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class TokenError(ValueError):
    pass


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _write_private(path: Path, text: str) -> None:
    """0600 で新しく書く（既にあれば断る）。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def create(tokens_dir: Path, name: str, scopes: list[str], out: Path) -> dict:
    """トークンを発行し、out に書く。tokens_dir にはハッシュと権限だけを置く。同じ名前・既にある out は断る。"""
    if not NAME_RE.match(name):
        raise TokenError("名前は英小文字・数字・-・_ で 32 字まで")
    bad = [s for s in scopes if s not in SCOPES]
    if not scopes or bad:
        raise TokenError(f"権限は {', '.join(SCOPES)} から選ぶ（不正: {', '.join(bad) or 'なし'}）")
    meta_path = tokens_dir / f"{name}.json"
    if meta_path.exists():
        raise TokenError(f"{name} は既にある。取り消してから作り直す")
    if out.exists():
        raise TokenError(f"{out} は既にある")
    tokens_dir.mkdir(parents=True, exist_ok=True)
    tokens_dir.chmod(PRIVATE_DIR_MODE)
    out.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    meta = {"name": name, "scopes": sorted(set(scopes)), "sha256": _digest(token),
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds")}
    _write_private(out, token + "\n")
    _write_private(meta_path, json.dumps(meta, ensure_ascii=False) + "\n")
    return {k: v for k, v in meta.items() if k != "sha256"}


def list_tokens(tokens_dir: Path) -> list[dict]:
    if not tokens_dir.exists():
        return []
    out = []
    for p in sorted(tokens_dir.glob("*.json")):
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        out.append({k: v for k, v in meta.items() if k != "sha256"})
    return out


def revoke(tokens_dir: Path, name: str) -> bool:
    if not NAME_RE.match(name):
        raise TokenError("名前が不正")
    path = tokens_dir / f"{name}.json"
    if not path.exists():
        return False
    path.unlink()
    return True


def scopes_for(authorization: str, main_token: str, tokens_dir: Path) -> set[str]:
    """Authorization ヘッダから権限を返す。主のトークンは全部（FULL）、用途を絞ったトークンはその権限、どちらでもなければ空。"""
    if not authorization.startswith("Bearer "):
        return set()
    given = authorization[len("Bearer "):].strip()
    if not given:
        return set()
    if hmac.compare_digest(given.encode(), main_token.encode()):
        return {FULL}
    digest = _digest(given)
    for p in tokens_dir.glob("*.json") if tokens_dir.exists() else ():
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if hmac.compare_digest(digest, str(meta.get("sha256", ""))):
            return {s for s in meta.get("scopes", []) if s in SCOPES}
    return set()


def allows(scopes: set[str], need: str) -> bool:
    return FULL in scopes or need in scopes
