"""入口のページ（`/`）。同じホストの tailscale serve に並べた UI（kioku、hibi など）へのリンクを出す。

リンクは `~/.kioku/portal-links` に 1 行 1 件で書く：`名前 URL 説明（任意）`。`#` で始まる行は読まない。
ファイルが無い・空なら、`/` はこれまでどおり kioku の UI（/ui/）へ送る。ページにはリンクだけを出し、データは出さない。
"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
from pathlib import Path


@dataclass(frozen=True)
class Link:
    name: str
    url: str
    description: str = ""


def read_links(path: Path) -> list[Link]:
    if not path.exists():
        return []
    out: list[Link] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(maxsplit=2)
        if len(parts) < 2 or not (parts[1].startswith("/") or parts[1].startswith("https://")):
            continue  # 相対でない http: や javascript: などは出さない
        out.append(Link(parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
    return out


PAGE = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>kioku</title>
<link rel="icon" type="image/svg+xml" href="/ui/static/favicon.svg">
<style>
:root {{ --bg: #f7f7f5; --fg: #1d1d1b; --muted: #6b6b66; --card: #ffffff; --line: #deded9; --accent: #2f5d8a; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg: #161615; --fg: #ececea; --muted: #9a9a94; --card: #1f1f1d; --line: #333330; --accent: #8db4dc; }}
}}
body {{ margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.6 system-ui, -apple-system, "Hiragino Sans", sans-serif; }}
main {{ max-width: 40rem; margin: 0 auto; padding: 3rem 1rem; }}
h1 {{ font-size: 1.25rem; font-weight: 600; margin: 0 0 1.5rem; color: var(--muted); }}
ul {{ list-style: none; margin: 0; padding: 0; display: grid; gap: .75rem; }}
a {{ display: block; padding: 1rem 1.25rem; background: var(--card); border: 1px solid var(--line); border-radius: 10px;
     color: inherit; text-decoration: none; }}
a:hover, a:focus-visible {{ border-color: var(--accent); }}
.name {{ font-size: 1.15rem; font-weight: 600; color: var(--accent); }}
.desc {{ color: var(--muted); font-size: .9rem; }}
</style>
</head>
<body>
<main>
<h1>kioku</h1>
<ul>
{items}
</ul>
</main>
</body>
</html>
"""


def render(links: list[Link]) -> str:
    items = "\n".join(
        f'<li><a href="{escape(link.url)}"><div class="name">{escape(link.name)}</div>'
        + (f'<div class="desc">{escape(link.description)}</div>' if link.description else "")
        + "</a></li>"
        for link in links
    )
    return PAGE.format(items=items)
