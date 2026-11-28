import os
from datetime import datetime, timedelta
from pathlib import Path

from kioku import jobs

NOW = datetime(2026, 11, 20, 12, 0).astimezone()


def _touch(path: Path, when: datetime, text: str = "x\n") -> None:
    path.write_text(text)
    os.utime(path, (when.timestamp(), when.timestamp()))


def _by_label(rows: list[dict]) -> dict[str, dict]:
    return {r["label"]: r for r in rows}


def test_status_ok_failed_stale_unknown(tmp_path: Path):
    _touch(tmp_path / "embed.out.log", NOW - timedelta(hours=3))  # 30 分ごとの 2 倍を過ぎている
    _touch(tmp_path / "backup.out.log", NOW - timedelta(hours=7))
    _touch(tmp_path / "backup.err.log", NOW - timedelta(hours=7), "ok\nwarning: ミラーに失敗\n")
    codes = {"org.kioku.backup": 2}
    rows = _by_label(jobs.job_status(tmp_path, NOW, lambda label: codes.get(label, 0)))
    assert "org.kioku.sync-sources" not in rows  # 止めたジョブは出さない
    assert rows["org.kioku.embed"]["status"] == "stale"
    assert rows["org.kioku.backup"]["status"] == "failed" and rows["org.kioku.backup"]["err_tail"] == "warning: ミラーに失敗"
    assert rows["org.kioku.episodes"]["status"] == "unknown" and rows["org.kioku.episodes"]["last_run"] is None


def test_last_run_uses_the_newer_log_and_no_err_tail_when_ok(tmp_path: Path):
    _touch(tmp_path / "embed.out.log", NOW - timedelta(hours=5))
    _touch(tmp_path / "embed.err.log", NOW - timedelta(minutes=5), "840 chunks (104s)\n")  # 進捗は標準エラーに出る
    row = _by_label(jobs.job_status(tmp_path, NOW, lambda label: 0))["org.kioku.embed"]
    assert row["status"] == "ok" and row["err_tail"] is None
    assert row["last_run"] == (NOW - timedelta(minutes=5)).isoformat(timespec="seconds")


def test_launchctl_unavailable_falls_back_to_logs(tmp_path: Path):
    _touch(tmp_path / "embed.out.log", NOW - timedelta(minutes=1))
    row = _by_label(jobs.job_status(tmp_path, NOW, lambda label: None))["org.kioku.embed"]
    assert row["status"] == "ok" and row["last_exit"] is None
