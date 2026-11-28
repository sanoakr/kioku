"""機械で測れるものの集計（形式の失敗、引用の照合、組の正解率、速さ）。内容の良し悪しは判定役が見る。"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .common import read_jsonl, runs_dir

# 置き換えとして扱う関係（古い記述を閉じるもの）
CLOSING = {"update", "resolve"}


def _speed(records: list[dict[str, Any]]) -> dict[str, float | None]:
    calls = [c for r in records for c in r.get("calls", [])]
    pt = sum(c.get("prompt_tokens") or 0 for c in calls)
    ps = sum(c.get("prompt_seconds") or 0 for c in calls)
    ot = sum(c.get("output_tokens") or 0 for c in calls)
    os_ = sum(c.get("output_seconds") or 0 for c in calls)
    return {"prompt_tps": round(pt / ps, 1) if ps else None, "output_tps": round(ot / os_, 1) if os_ else None,
            "calls": len(calls), "format_retries": sum(1 for c in calls if not c.get("format_ok"))}


def summary_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in records if r.get("output")]
    items = Counter()
    for r in ok:
        for k in ("done", "decisions", "learned", "open"):
            items[k] += len(r["output"].get(k) or [])
    n = len(records)
    return {"sessions": n, "failed": n - len(ok), "sec_per_session": round(sum(r.get("seconds", 0) for r in records) / n, 1) if n else None,
            "items_per_session": {k: round(v / len(ok), 1) for k, v in items.items()} if ok else {}, **_speed(records)}


def claims_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    claims = [c for r in records for c in r.get("claims", [])]
    n = len(records)
    quote_ok = sum(1 for c in claims if c.get("quote_ok"))
    return {"sessions": n, "claims": len(claims), "per_session": round(len(claims) / n, 1) if n else None,
            "quote_ok_rate": round(quote_ok / len(claims), 3) if claims else None,
            "failed_parts": sum(r.get("failed_parts", 0) for r in records),
            "types": dict(Counter(c.get("type") for c in claims).most_common()),
            "sec_per_session": round(sum(r.get("seconds", 0) for r in records) / n, 1) if n else None, **_speed(records)}


def pairs_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in records if r.get("gold")]
    exact = sum(1 for r in scored if (r.get("output") or {}).get("relation") == r["gold"])
    closing = sum(1 for r in scored if (((r.get("output") or {}).get("relation") in CLOSING) == (r["gold"] in CLOSING)))
    # 誤って閉じた（正解は閉じないのに update / resolve と判定した）数。正しい記述が隠れるので最も重い誤り
    wrong_close = sum(1 for r in scored if (r.get("output") or {}).get("relation") in CLOSING and r["gold"] not in CLOSING)
    return {"pairs": len(records), "failed": sum(1 for r in records if not r.get("output")),
            "exact": round(exact / len(scored), 3) if scored else None,
            "close_decision": round(closing / len(scored), 3) if scored else None,
            "wrong_close": wrong_close, **_speed(records)}


def report(base: Path | None = None) -> dict[str, dict[str, Any]]:
    base = base or runs_dir()
    out: dict[str, dict[str, Any]] = {}
    for run in sorted(p for p in base.iterdir() if p.is_dir()) if base.exists() else []:
        meta = json.loads((run / "meta.json").read_text()) if (run / "meta.json").exists() else {}
        out[run.name] = {
            "model": meta.get("model"), "loaded_gb": round(meta["loaded_bytes"] / 1e9, 1) if meta.get("loaded_bytes") else None,
            "summary": summary_stats(read_jsonl(run / "summary.jsonl")),
            "claims": claims_stats(read_jsonl(run / "claims.jsonl")),
            "pairs": pairs_stats(read_jsonl(run / "pairs.jsonl")),
        }
    return out
