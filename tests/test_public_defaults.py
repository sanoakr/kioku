"""公開用の既定値（個人の環境に依存しないこと）と、同梱した client/ のファイルの検査。"""
import shutil
import subprocess
from pathlib import Path

import pytest

from kioku.config import DEFAULT_CLAUDE_TOKEN_FILE, DEFAULT_ENTITY_DICTS, Settings

ROOT = Path(__file__).resolve().parent.parent


def test_defaults_do_not_point_at_a_personal_environment(monkeypatch):
    for name in ("KIOKU_LLM_GATEWAY_URL", "KIOKU_CLAUDE_TOKEN_FILE", "KIOKU_ENTITY_DICTS"):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert s.entity_dicts == DEFAULT_ENTITY_DICTS == ()
    assert s.claude_token_file == DEFAULT_CLAUDE_TOKEN_FILE == Path.home() / ".config" / "kioku" / "claude-token"


def test_gateway_url_must_be_set_explicitly(monkeypatch):
    monkeypatch.delenv("KIOKU_LLM_GATEWAY_URL", raising=False)
    with pytest.raises(RuntimeError, match="KIOKU_LLM_GATEWAY_URL"):
        Settings.from_env().llm_gateway_url
    monkeypatch.setenv("KIOKU_LLM_GATEWAY_URL", "https://gateway.example")
    assert Settings.from_env().llm_gateway_url == "https://gateway.example"


@pytest.mark.skipif(shutil.which("fish") is None, reason="fish is not installed")
@pytest.mark.parametrize("path", sorted((ROOT / "client" / "hooks").glob("*.fish")) + sorted((ROOT / "scripts").glob("*.fish")))
def test_fish_scripts_parse(path):
    assert subprocess.run(["fish", "-n", str(path)], capture_output=True).returncode == 0


@pytest.mark.skipif(shutil.which("fish") is None, reason="fish is not installed")
def test_hooks_do_nothing_without_a_url(tmp_path):
    # URL もトークンも無い環境では、何も出力せず正常に終わる（セッションの開始を妨げない）
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    for hook, args in (("kioku-upload-transcript.fish", ["--catchup", "--dry-run"]), ("kioku-session-context.fish", [])):
        done = subprocess.run([shutil.which("fish"), str(ROOT / "client" / "hooks" / hook), *args], env=env, input=b"{}", capture_output=True)
        assert done.returncode == 0 and done.stdout == b""
