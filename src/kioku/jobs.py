"""launchd の定期ジョブの状態（docs/design.md §6.7 の「状態」）。

ジョブが失敗しても、ログを見に行かないと気づけないので、最後に動いた時刻・終了コード・遅れを 1 か所で見られるようにする。
最後に動いた時刻はログファイルの更新時刻、終了コードは `launchctl print` の「last exit code」から取る。
"""
from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

LAUNCHCTL = "/bin/launchctl"
LAUNCHCTL_TIMEOUT_SECONDS = 5
# 予定の間隔のこの倍を過ぎても動いていなければ「遅れ」とする
STALE_FACTOR = 2
DAY_SECONDS = 24 * 60 * 60
ERR_TAIL_CHARS = 300
# ログの最後の行を探すときに読む末尾の大きさ
TAIL_READ_BYTES = 4096


@dataclass(frozen=True)
class Job:
    label: str
    name: str  # ログファイルの名前（<name>.out.log / <name>.err.log）
    title: str
    interval_seconds: int


# サーバー（org.kioku.server）は常駐なので、この画面が開けていること自体が稼働の確認になる。
# sync-sources（mempalace の取り込み）は 2026-11-28 に止めたので載せない（止めたジョブが「遅れ」と出るため）
JOBS: tuple[Job, ...] = (
    Job("org.kioku.embed", "embed", "意味検索の索引", 30 * 60),
    Job("org.kioku.backup", "backup", "バックアップ", DAY_SECONDS),
    Job("org.kioku.episodes", "episodes", "会話の要約", DAY_SECONDS),
)

_EXIT_RE = re.compile(r"^\s*last exit code = (-?\d+)", re.MULTILINE)


def launchctl_last_exit(label: str) -> int | None:
    """launchd に記録された直近の終了コード。ジョブが読み込まれていない、まだ終わっていないときは None。"""
    try:
        out = subprocess.run([LAUNCHCTL, "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True,
                             timeout=LAUNCHCTL_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    m = _EXIT_RE.search(out.stdout)
    return int(m.group(1)) if m else None


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    except OSError:
        return None


def _last_line(path: Path) -> str | None:
    """ログの最後の空でない行（末尾だけ読む）。"""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - TAIL_READ_BYTES))
            lines = [ln.strip() for ln in f.read().decode("utf-8", "replace").splitlines() if ln.strip()]
    except OSError:
        return None
    return lines[-1][:ERR_TAIL_CHARS] if lines else None


def job_status(log_dir: Path, now: datetime | None = None,
               last_exit: Callable[[str], int | None] | None = None) -> list[dict]:
    """ジョブごとの状態。status は ok / failed（終了コードが 0 以外）/ stale（予定より遅れている）/ unknown（記録が無い）。"""
    now = now or datetime.now().astimezone()
    last_exit = last_exit or launchctl_last_exit
    rows = []
    for job in JOBS:
        times = [t for t in (_mtime(log_dir / f"{job.name}.out.log"), _mtime(log_dir / f"{job.name}.err.log")) if t]
        last_run = max(times) if times else None
        code = last_exit(job.label)
        if code is not None and code != 0:
            status = "failed"
        elif last_run is None:
            status = "unknown"
        elif (now - last_run).total_seconds() > job.interval_seconds * STALE_FACTOR:
            status = "stale"
        else:
            status = "ok"
        rows.append({
            "label": job.label, "title": job.title, "interval_seconds": job.interval_seconds,
            "last_run": last_run.isoformat(timespec="seconds") if last_run else None, "last_exit": code, "status": status,
            # 失敗したときだけ、手がかりとして標準エラーの最後の行を添える
            "err_tail": _last_line(log_dir / f"{job.name}.err.log") if status == "failed" else None,
        })
    return rows
