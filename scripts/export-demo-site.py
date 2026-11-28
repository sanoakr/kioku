"""デモデータの画面を、GitHub Pages に置ける静的なサイトに書き出す。

`kioku demo` と同じ架空のデータを一時ディレクトリに作り、アプリを直接呼んで（サーバーは立てない）ページを巡回し、
HTML と関係図の JSON を保存する。読むだけの見本なので、検索・絞り込み・ログアウトなどの操作は外し、画面の上に注記を出す。
実際の KIOKU_HOME には触れない。

    uv run python scripts/export-demo-site.py --out site --base /kioku
"""
from __future__ import annotations

import argparse
import html
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from starlette.testclient import TestClient

from kioku import demo
from kioku.config import Settings
from kioku.server import create_app

START = ("/ui/", "/ui/overview", "/ui/sessions", "/ui/topics", "/ui/notes", "/ui/notes?kind=decision", "/ui/calendar", "/ui/health")
SKIP_PATHS = ("/ui/login", "/ui/logout", "/ui/import", "/ui/search", "/ui/static")
ATTR_RE = re.compile(r'(href|src|data-graph-src|action)="(/ui/[^"]*)"')
FORM_RE = re.compile(r"<form\b.*?</form>", re.S)
LINK_RE = lambda target: re.compile(rf'<a\b[^>]*href="{target}"[^>]*>.*?</a>', re.S)  # noqa: E731
BANNER = ('<div style="background:#fff3cd;color:#664d03;padding:6px 16px;font-size:13px;text-align:center;border-bottom:1px solid #e0c97a">'
          "これは架空のデータの読むだけの見本です（検索・絞り込み・書き込みは動きません）。"
          ' <a href="{repo}" style="color:inherit;text-decoration:underline">GitHub</a></div>')


def _norm(url: str) -> str:
    return html.unescape(url)


def _allowed(url: str, months: set[str]) -> bool:
    parts = urlsplit(url)
    if parts.path.startswith(SKIP_PATHS):
        return False
    if not parts.query:
        return True
    if parts.path == "/ui/notes" and parts.query == "kind=decision":
        return True
    return parts.path == "/ui/calendar" and parts.query.removeprefix("month=") in months


def _slug(url: str) -> str:
    """URL の、保存先のディレクトリ（Pages 上の相対パス。末尾はスラッシュ）。"""
    parts = urlsplit(url)
    path = unquote(parts.path).removeprefix("/ui").strip("/")
    if parts.query:
        path += "/" + parts.query.replace("=", "-").replace("&", "_")
    return path


def _href(url: str, base: str) -> str:
    slug = _slug(url)
    return f"{base}/{quote(slug, safe='/-_.')}/" if slug else f"{base}/"


def _months(now: datetime) -> set[str]:
    """カレンダーに出す月（デモの会話がある月と、いまの月）。"""
    out = {now.strftime("%Y-%m")}
    for d in range(0, 80, 5):
        out.add(datetime.fromtimestamp(now.timestamp() - d * 86400).strftime("%Y-%m"))
    return out


def crawl(client: TestClient, months: set[str]) -> dict[str, str]:
    pages: dict[str, str] = {}
    queue = list(START)
    while queue:
        url = queue.pop(0)
        if url in pages:
            continue
        r = client.get(url)
        if r.status_code != 200 or "/ui/login" in str(r.url):
            print(f"skip {url}: {r.status_code}", file=sys.stderr)
            continue
        pages[url] = r.text
        for _attr, link in ATTR_RE.findall(r.text):
            link = _norm(link)
            if link.split("#")[0] and _allowed(link.split("#")[0], months) and link.split("#")[0] not in pages:
                queue.append(link.split("#")[0])
        for src in re.findall(r'data-graph-src="([^"]+)"', r.text):
            queue.append(_norm(src))
    return pages


def rewrite(page: str, known: set[str], base: str, repo: str) -> str:
    page = FORM_RE.sub("", page)
    page = LINK_RE("/ui/logout").sub("", page)
    page = LINK_RE("/hibi/").sub("", page)
    page = LINK_RE("/ui/search").sub("", page)  # 動かない操作のメニューは外す
    page = LINK_RE("/ui/import").sub("", page)

    def sub(m: re.Match) -> str:
        attr, link = m.group(1), _norm(m.group(2))
        if link.startswith("/ui/static/"):
            return f'{attr}="{base}/static/{link.removeprefix("/ui/static/")}"'
        bare = link.split("#")[0]
        frag = link[len(bare):]
        if bare in known:
            if attr == "data-graph-src":
                return f'{attr}="{base}/{_slug(bare)}.json"'
            return f'{attr}="{_href(bare, base)}{frag}"'
        return f'{attr}="#"'

    page = ATTR_RE.sub(sub, page)
    page = re.sub(r'href="\?[^"]*"', 'href="#"', page)  # 画面内の絞り込みの切り替え
    return re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + BANNER.format(repo=repo), page, count=1)


def export(out: Path, base: str, repo: str, now: datetime | None = None) -> int:
    now = (now or datetime.now()).replace(microsecond=0)
    base = "/" + base.strip("/") if base.strip("/") else ""
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(home=Path(tmp) / "demo-home")
        demo.build(settings, now=now)
        with TestClient(create_app(settings)) as client:
            token = settings.token_path.read_text().strip()
            client.post("/ui/login", data={"token": token}, follow_redirects=False)
            pages = crawl(client, _months(now))
        known = set(pages)
        if out.exists():
            shutil.rmtree(out)
        for url, body in pages.items():
            if urlsplit(url).path.startswith("/ui/api/"):
                dest = out / f"{_slug(url)}.json"
                text = body.replace('"/ui/', f'"{base}/')
            else:
                dest = out / _slug(url) / "index.html"
                text = rewrite(body, known, base, repo)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
        static = Path(__file__).resolve().parent.parent / "src" / "kioku" / "web" / "static"
        shutil.copytree(static, out / "static")
        (out / ".nojekyll").write_text("", encoding="utf-8")
        shutil.copy(out / "index.html", out / "404.html")
    return len(pages)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="site", help="書き出す先（既にあれば消して作り直す）")
    ap.add_argument("--base", default="/kioku", help="公開先のパスの接頭辞（https://<user>.github.io/<repo> なら /<repo>。ルートなら空）")
    ap.add_argument("--repo", default="https://github.com/sanoakr/kioku", help="画面の上の注記に出すリポジトリの URL")
    args = ap.parse_args()
    n = export(Path(args.out), args.base, args.repo)
    print(f"{n} ページを {args.out} に書き出した（base={args.base or '/'}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
