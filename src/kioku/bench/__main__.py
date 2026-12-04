"""`uv run python -m kioku.bench <evalset|run|check>`（docs/design.md §9.5）。"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

from ..config import Settings
from ..store import connect
from . import check, evalset, run
from .client import DEFAULT_NUM_CTX, THINK_LEVELS


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m kioku.bench")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("evalset", help="評価セットの会話を選んで書き出す")
    e.add_argument("--seed", type=int, default=evalset.SEED)
    r = sub.add_parser("run", help="1 つのモデルに作業をさせる")
    r.add_argument("--engine", choices=("ollama", "openai"), default="ollama")
    r.add_argument("--url", default="http://127.0.0.1:11434")
    r.add_argument("--model", required=True)
    r.add_argument("--tasks", default=",".join(run.TASKS))
    r.add_argument("--buckets", default="", help="short,medium,long,very_long のうち使うもの（既定はすべて）")
    r.add_argument("--limit", type=int)
    r.add_argument("--label", help="結果のディレクトリ名（既定はモデル名から作る）")
    r.add_argument("--num-ctx", type=int, default=DEFAULT_NUM_CTX)
    r.add_argument("--pair-prompt", choices=("v1", "v2"), default="v1", help="組の判定のプロンプトの版")
    r.add_argument("--pairs-file", default="pairs.jsonl", help="評価セットの中の判定の組のファイル名（例: pairs-holdout.jsonl）")
    r.add_argument("--think", choices=THINK_LEVELS, help="Ollama のモデルに思考させる深さ（既定は思考なし）")
    r.add_argument("--max-output", type=int, help="出力の上限（トークン。指定しなければ思考ありは広く、思考なしは今まで）。いつも考えるモデル用")
    sub.add_parser("check", help="機械で測れるものを集計する")
    a = p.parse_args(argv)

    if a.cmd == "evalset":
        con = connect(Settings.from_env().db_path)
        chosen = evalset.build(con, datetime.now().astimezone(), seed=a.seed)
        for c in chosen:
            print(f"{c['bucket']:9} {c['chars']:7} {c['chunks']:2} {c['id']} {(c['title'] or '')[:40]}")
        return 0
    if a.cmd == "run":
        tasks = [t for t in a.tasks.split(",") if t]
        bad = [t for t in tasks if t not in run.TASKS]
        if bad:
            p.error(f"不明な作業: {bad}")
        return run.main(a.engine, a.url, a.model, tasks, [b for b in a.buckets.split(",") if b] or None, a.limit, a.label, a.num_ctx, a.pair_prompt, a.pairs_file, a.think, a.max_output)
    print(json.dumps(check.report(), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
