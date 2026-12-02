"""実行時設定。環境変数 KIOKU_* で上書きできる。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOME = Path.home() / ".kioku"
DEFAULT_CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
DEFAULT_MEMPALACE_UI_DB = Path.home() / ".mempalace-ui" / "ui.db"
# 既定はローカルのみ。tailnet へは tailscale serve で出す
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8830
# entity の別名を持つ辞書（YAML。mempalace からの移行用）。KIOKU_ENTITY_DICTS（パスを os.pathsep で区切る）か --entity-dict で指定する
DEFAULT_ENTITY_DICTS: tuple[Path, ...] = ()
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_EMBED_MODEL = "qwen3-embedding:4b"
DEFAULT_CHAT_MODEL = "qwen3.8:27b"
# Claude で要約と記述を作るとき（kioku.digest）の接続先。gateway は LiteLLM などの OpenAI 互換ゲートウェイ（KIOKU_LLM_GATEWAY_URL で指定）、cli は Claude Code のサブスクのトークン
DEFAULT_LLM_GATEWAY_URL = ""  # 未設定なら gateway バックエンドは使えない
DEFAULT_CLAUDE_TOKEN_FILE = Path.home() / ".config" / "kioku" / "claude-token"
# launchd のジョブのログ（launchd/*.plist.in の StandardOutPath / StandardErrorPath と同じ場所）
DEFAULT_LOG_DIR = Path.home() / "Library" / "Logs" / "kioku"


@dataclass(frozen=True)
class Settings:
    """kioku 全体で共有する設定値。"""

    home: Path = DEFAULT_HOME
    bind: str = DEFAULT_BIND
    port: int = DEFAULT_PORT
    ollama_url: str = DEFAULT_OLLAMA_URL
    embed_model: str = DEFAULT_EMBED_MODEL
    chat_model: str = DEFAULT_CHAT_MODEL  # 夜間バッチ（事実の抽出・日誌の要約）で使うローカル LLM
    entity_dicts: tuple[Path, ...] = DEFAULT_ENTITY_DICTS
    claude_account: str | None = None  # claude.ai の自分のアカウント（uuid かメールアドレス）
    log_dir: Path = DEFAULT_LOG_DIR

    @property
    def archive_dir(self) -> Path:
        return self.home / "archive"

    @property
    def db_path(self) -> Path:
        return self.home / "kioku.db"

    @property
    def derived_dir(self) -> Path:
        """LLM が作った派生物の版つきのキャッシュ（§4.2）。正本ではないが、作り直しの時間を省くためにバックアップする。"""
        return self.home / "derived"

    @property
    def llm_gateway_url(self) -> str:
        url = os.environ.get("KIOKU_LLM_GATEWAY_URL", DEFAULT_LLM_GATEWAY_URL)
        if not url:
            raise RuntimeError("KIOKU_LLM_GATEWAY_URL is not set (required for --backend gateway)")
        return url

    @property
    def llm_gateway_key_file(self) -> Path:
        """LiteLLM の virtual key（権限 0600、1 行）。"""
        return Path(os.environ.get("KIOKU_LLM_GATEWAY_KEY_FILE", self.home / "litellm-key")).expanduser()

    @property
    def claude_token_file(self) -> Path:
        """`claude setup-token` のトークン（KIOKU_CLAUDE_TOKEN_FILE で場所を変えられる）。"""
        return Path(os.environ.get("KIOKU_CLAUDE_TOKEN_FILE", DEFAULT_CLAUDE_TOKEN_FILE)).expanduser()

    @property
    def claude_token_files(self) -> list[Path]:
        """順に使うトークン。主のトークンの後に、同じフォルダの `<主の名前>-*`（名前の順）を予備として続ける。
        上限で止まったら次を使う（digest.CliBackend）。例: claude-token（team）、claude-token-pro（pro）。"""
        primary = self.claude_token_file
        spares = sorted(p for p in primary.parent.glob(primary.name + "-*") if p.is_file())
        return [primary, *spares]

    @property
    def claude_config_dir(self) -> Path:
        """`claude -p` 用の空の設定フォルダ（ユーザーの設定・フック・CLAUDE.md を読ませない）。"""
        return self.home / "claude-config"

    @property
    def account_path(self) -> Path:
        return self.home / "account"

    def claude_account_value(self) -> str | None:
        """claude.ai の自分のアカウント（uuid かメールアドレス）。環境変数、無ければ ~/.kioku/account から読む。"""
        if self.claude_account:
            return self.claude_account
        if self.account_path.exists():
            return self.account_path.read_text(encoding="utf-8").strip() or None
        return None

    @property
    def portal_links_path(self) -> Path:
        return self.home / "portal-links"

    @property
    def ui_users_path(self) -> Path:
        return self.home / "ui-users"

    def ui_users(self) -> set[str]:
        """UI に、Tailscale のユーザー識別だけで入れるユーザー（ログイン名）。環境変数（カンマ区切り）か ~/.kioku/ui-users（1 行 1 人）。"""
        import os

        raw = os.environ.get("KIOKU_UI_USERS", "")
        if not raw and self.ui_users_path.exists():
            raw = self.ui_users_path.read_text(encoding="utf-8").replace("\n", ",")
        return {u.strip() for u in raw.split(",") if u.strip() and not u.strip().startswith("#")}

    @property
    def token_path(self) -> Path:
        return self.home / "token"

    @property
    def tokens_dir(self) -> Path:
        """用途を絞ったトークン（tokens.py）。トークンのハッシュと権限だけを置く"""
        return self.home / "tokens"

    @property
    def daily_exclude_path(self) -> Path:
        """日ごとのまとめで中身を渡さない会話の project のパターン（daily.py）"""
        return self.home / "daily-exclude"

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        return cls(
            home=Path(env.get("KIOKU_HOME", DEFAULT_HOME)).expanduser(),
            bind=env.get("KIOKU_BIND", DEFAULT_BIND),
            port=int(env.get("KIOKU_PORT", DEFAULT_PORT)),
            ollama_url=env.get("KIOKU_OLLAMA_URL", DEFAULT_OLLAMA_URL),
            embed_model=env.get("KIOKU_EMBED_MODEL", DEFAULT_EMBED_MODEL),
            claude_account=env.get("KIOKU_CLAUDE_ACCOUNT") or None,
            log_dir=Path(env.get("KIOKU_LOG_DIR", DEFAULT_LOG_DIR)).expanduser(),
            # os.pathsep 区切り。空文字なら辞書を読まない
            entity_dicts=tuple(Path(x).expanduser() for x in env["KIOKU_ENTITY_DICTS"].split(os.pathsep) if x)
            if "KIOKU_ENTITY_DICTS" in env else DEFAULT_ENTITY_DICTS,
        )
