"""デモの静的サイトの書き出し（scripts/export-demo-site.py）の試験。"""
from __future__ import annotations

import importlib.util
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "export-demo-site.py"
NOW = datetime(2026, 11, 28, 12, 0)


def _load():
    spec = importlib.util.spec_from_file_location("export_demo_site", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_exported_site_is_self_contained_and_links_resolve(tmp_path: Path):
    out = tmp_path / "site"
    n = _load().export(out, "/kioku", "https://example.com/repo", now=NOW)
    assert n > 30 and (out / "index.html").exists() and (out / "static" / "style.css").exists() and (out / ".nojekyll").exists()
    problems = []
    for f in out.rglob("*.html"):
        text = f.read_text(encoding="utf-8")
        assert "/ui/" not in text and "<form" not in text and "ログアウト" not in text, f
        assert "架空のデータの読むだけの見本" in text
        for link in re.findall(r'(?:href|src|data-graph-src)="(/kioku/[^"]*)"', text):
            rel = unquote(link.removeprefix("/kioku/").split("#")[0].split("?")[0])
            target = out / rel if rel.endswith((".json", ".css", ".svg", ".js")) else out / rel / "index.html"
            if not target.exists():
                problems.append((f.name, link))
    assert problems == []
    for f in (out / "api").rglob("*.json"):
        assert "/ui/" not in f.read_text(encoding="utf-8")


def test_exported_site_has_only_invented_addresses(tmp_path: Path):
    out = tmp_path / "site"
    _load().export(out, "", "https://example.com/repo", now=NOW)
    for f in out.rglob("*.html"):
        for addr in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", f.read_text(encoding="utf-8")):
            assert addr.endswith(("example.com", "example.org", "example.net")) or "@media" in addr or "@3." in addr or "@2." in addr, (f, addr)
