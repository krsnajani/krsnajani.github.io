#!/usr/bin/env python3
"""Zero-dependency Python static site generator for Markdown posts, pages, and a homepage."""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import html
import http.server
import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class Document:
    slug: str
    title: str
    body_md: str
    body_html: str
    date: dt.datetime | None = None
    date_str: str = ""
    author: str = ""
    description: str = ""
    draft: bool = False
    nav_order: int = 100
    show_in_nav: bool = True
    url: str = ""
    source_path: Path | None = None
    meta: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Slug & date helpers
# ---------------------------------------------------------------------------

def slugify(text: str) -> str:
    slug = text.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    return slug.strip("-") or "untitled"


def parse_date(value: Any, fallback_path: Path | None = None) -> tuple[dt.datetime | None, str]:
    if isinstance(value, dt.datetime):
        d = value.replace(tzinfo=None) if value.tzinfo else value
        return d, d.strftime("%Y-%m-%d")
    if isinstance(value, dt.date):
        d = dt.datetime(value.year, value.month, value.day)
        return d, d.strftime("%Y-%m-%d")
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        # Try ISO formats (with or without timezone offset)
        try:
            parsed = dt.datetime.fromisoformat(raw)
            d = parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
            return d, d.strftime("%Y-%m-%d")
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%B %d, %Y", "%b %d, %Y"):
            try:
                d = dt.datetime.strptime(raw, fmt)
                return d, d.strftime("%Y-%m-%d")
            except ValueError:
                continue
    if fallback_path and fallback_path.exists():
        mtime = dt.datetime.fromtimestamp(fallback_path.stat().st_mtime)
        return mtime, mtime.strftime("%Y-%m-%d")
    return None, ""


# ---------------------------------------------------------------------------
# Frontmatter parser (TOML +++, YAML ---, or none)
# ---------------------------------------------------------------------------

def _parse_simple_yaml(raw: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            data[key] = val[1:-1]
        elif val.lower() == "true":
            data[key] = True
        elif val.lower() == "false":
            data[key] = False
        elif val.isdigit():
            data[key] = int(val)
        elif val.startswith("[") and val.endswith("]"):
            items = [item.strip().strip("'\"") for item in val[1:-1].split(",") if item.strip()]
            data[key] = items
        else:
            data[key] = val
    return data


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = text.replace("\r\n", "\n").lstrip("\ufeff")
    lines = normalized.split("\n")
    if not lines:
        return {}, ""

    first = lines[0].strip()
    if first == "+++":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "+++":
                fm_raw = "\n".join(lines[1:idx])
                body = "\n".join(lines[idx + 1 :]).lstrip("\n")
                return tomllib.loads(fm_raw) if fm_raw.strip() else {}, body
    elif first == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                fm_raw = "\n".join(lines[1:idx])
                body = "\n".join(lines[idx + 1 :]).lstrip("\n")
                return _parse_simple_yaml(fm_raw), body

    return {}, normalized


# ---------------------------------------------------------------------------
# Zero-dependency Markdown -> HTML converter
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^```([a-zA-Z0-9_+-]*)\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)\d+[.)]\s+(.*)$")
_FN_DEF_RE = re.compile(r"^\[\^([^\]]+)\]:\s*(.*)$")


class MarkdownConverter:
    """Self-contained Markdown to HTML converter supporting common syntax + footnotes."""

    def convert(self, md_text: str) -> str:
        text = md_text.replace("\r\n", "\n")
        lines = text.split("\n")

        # Pass 1: extract footnote definitions [^id]: ...
        footnotes: dict[str, str] = {}
        cleaned_lines: list[str] = []
        i = 0
        while i < len(lines):
            m = _FN_DEF_RE.match(lines[i])
            if m:
                fn_id = m.group(1).strip()
                fn_parts = [m.group(2).strip()]
                i += 1
                while i < len(lines) and (lines[i].startswith("  ") or lines[i].startswith("\t") or lines[i].strip() == ""):
                    if lines[i].strip() == "":
                        # Peek ahead to see if continuation follows
                        if i + 1 < len(lines) and (lines[i + 1].startswith("  ") or lines[i + 1].startswith("\t")):
                            fn_parts.append("")
                            i += 1
                            continue
                        break
                    fn_parts.append(lines[i].strip())
                    i += 1
                footnotes[fn_id] = " ".join(p for p in fn_parts if p)
                continue
            cleaned_lines.append(lines[i])
            i += 1

        fn_order: list[str] = []

        def register_footnote(fn_id: str) -> int:
            if fn_id not in fn_order:
                fn_order.append(fn_id)
            return fn_order.index(fn_id) + 1

        html_blocks = self._parse_blocks(cleaned_lines, footnotes, register_footnote)

        if fn_order:
            items = []
            for fn_id in fn_order:
                fn_text = footnotes.get(fn_id, "")
                rendered = self._parse_inline(fn_text, footnotes, register_footnote)
                esc_id = html.escape(fn_id, quote=True)
                items.append(
                    f'<li id="fn:{esc_id}">{rendered} '
                    f'<a href="#fnref:{esc_id}" class="footnote-backref" aria-label="Back to text">&#8617;</a></li>'
                )
            html_blocks.append('<section class="footnotes">\n<hr>\n<ol>\n' + "\n".join(items) + "\n</ol>\n</section>")

        return "\n".join(html_blocks)

    def _parse_blocks(
        self,
        lines: list[str],
        footnotes: dict[str, str],
        register_fn: Any,
    ) -> list[str]:
        blocks: list[str] = []
        i = 0
        n = len(lines)

        while i < n:
            line = lines[i]
            stripped = line.strip()

            if not stripped:
                i += 1
                continue

            # Fenced code block
            fence_m = _FENCE_RE.match(stripped)
            if fence_m:
                lang = fence_m.group(1)
                code_lines: list[str] = []
                i += 1
                while i < n and not lines[i].strip().startswith("```"):
                    code_lines.append(lines[i])
                    i += 1
                i += 1  # consume closing ```
                cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
                blocks.append(f"<pre><code{cls}>{html.escape(chr(10).join(code_lines))}</code></pre>")
                continue

            # Heading
            head_m = _HEADING_RE.match(line)
            if head_m:
                level = len(head_m.group(1))
                content = self._parse_inline(head_m.group(2), footnotes, register_fn)
                hid = slugify(re.sub(r"<[^>]+>", "", content))
                blocks.append(f'<h{level} id="{hid}">{content}</h{level}>')
                i += 1
                continue

            # Horizontal rule
            if _HR_RE.match(line):
                blocks.append("<hr>")
                i += 1
                continue

            # Blockquote
            if stripped.startswith(">"):
                quote_lines: list[str] = []
                while i < n and lines[i].strip().startswith(">"):
                    q = lines[i].strip()[1:]
                    if q.startswith(" "):
                        q = q[1:]
                    quote_lines.append(q)
                    i += 1
                inner = "\n".join(self._parse_blocks(quote_lines, footnotes, register_fn))
                blocks.append(f"<blockquote>\n{inner}\n</blockquote>")
                continue

            # Table (header | sep | rows)
            if "|" in line and i + 1 < n and self._is_table_sep(lines[i + 1]):
                headers = self._split_table_row(line)
                i += 2
                rows: list[list[str]] = []
                while i < n and "|" in lines[i] and lines[i].strip():
                    rows.append(self._split_table_row(lines[i]))
                    i += 1
                th = "".join(f"<th>{self._parse_inline(h, footnotes, register_fn)}</th>" for h in headers)
                trs = []
                for row in rows:
                    tds = "".join(f"<td>{self._parse_inline(c, footnotes, register_fn)}</td>" for c in row)
                    trs.append(f"<tr>{tds}</tr>")
                blocks.append(f"<table>\n<thead><tr>{th}</tr></thead>\n<tbody>\n" + "\n".join(trs) + "\n</tbody>\n</table>")
                continue

            # Unordered or ordered list
            if _UL_RE.match(line) or _OL_RE.match(line):
                is_ol = bool(_OL_RE.match(line))
                tag = "ol" if is_ol else "ul"
                pattern = _OL_RE if is_ol else _UL_RE
                items: list[str] = []
                while i < n:
                    m = pattern.match(lines[i])
                    if m:
                        item_parts = [m.group(2).strip()]
                        i += 1
                        while i < n and lines[i].strip() and not _UL_RE.match(lines[i]) and not _OL_RE.match(lines[i]) and not _HEADING_RE.match(lines[i]) and not lines[i].strip().startswith(">"):
                            if lines[i].startswith("  ") or lines[i].startswith("\t"):
                                item_parts.append(lines[i].strip())
                                i += 1
                            else:
                                break
                        rendered_item = self._parse_inline(" ".join(item_parts), footnotes, register_fn)
                        items.append(f"<li>{rendered_item}</li>")
                    elif not lines[i].strip():
                        # Allow blank line between list items if next line continues same list
                        if i + 1 < n and pattern.match(lines[i + 1]):
                            i += 1
                            continue
                        break
                    else:
                        break
                blocks.append(f"<{tag}>\n" + "\n".join(items) + f"\n</{tag}>")
                continue

            # Paragraph
            para_lines: list[str] = []
            while i < n:
                cur = lines[i]
                if (
                    not cur.strip()
                    or _HEADING_RE.match(cur)
                    or _FENCE_RE.match(cur.strip())
                    or _HR_RE.match(cur)
                    or cur.strip().startswith(">")
                    or _UL_RE.match(cur)
                    or _OL_RE.match(cur)
                ):
                    break
                para_lines.append(cur.strip())
                i += 1
            para_html = self._parse_inline(" ".join(para_lines), footnotes, register_fn)
            blocks.append(f"<p>{para_html}</p>")

        return blocks

    @staticmethod
    def _is_table_sep(line: str) -> bool:
        stripped = line.strip().strip("|")
        if not stripped:
            return False
        cells = [c.strip() for c in stripped.split("|")]
        return all(bool(re.match(r"^:?-{3,}:?$", c)) for c in cells)

    @staticmethod
    def _split_table_row(line: str) -> list[str]:
        return [c.strip() for c in line.strip().strip("|").split("|")]

    def _parse_inline(self, text: str, footnotes: dict[str, str], register_fn: Any) -> str:
        # Protect inline code spans first
        tokens: list[str] = []

        def stash(val: str) -> str:
            idx = len(tokens)
            tokens.append(val)
            return f"\x00TOKEN{idx}\x00"

        def replace_code(m: re.Match[str]) -> str:
            return stash(f"<code>{html.escape(m.group(1))}</code>")

        out = re.sub(r"`([^`]+)`", replace_code, text)

        # Images ![alt](url)
        def replace_img(m: re.Match[str]) -> str:
            alt = html.escape(m.group(1), quote=True)
            url = html.escape(m.group(2).strip(), quote=True)
            return stash(f'<img src="{url}" alt="{alt}">')

        out = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", replace_img, out)

        # Links [label](url)
        def replace_link(m: re.Match[str]) -> str:
            label_raw = m.group(1)
            url = html.escape(m.group(2).strip(), quote=True)
            label = self._format_emphasis(html.escape(label_raw))
            return stash(f'<a href="{url}">{label}</a>')

        out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", replace_link, out)

        # Footnote references [^id]
        def replace_fn(m: re.Match[str]) -> str:
            fn_id = m.group(1).strip()
            if fn_id in footnotes:
                num = register_fn(fn_id)
                esc_id = html.escape(fn_id, quote=True)
                return stash(f'<sup id="fnref:{esc_id}"><a href="#fn:{esc_id}" class="footnote-ref">[{num}]</a></sup>')
            return m.group(0)

        out = re.sub(r"\[\^([^\]]+)\]", replace_fn, out)

        # Escape remaining HTML characters outside stashed tokens
        parts = re.split(r"(\x00TOKEN\d+\x00)", out)
        escaped_parts = [p if p.startswith("\x00TOKEN") else html.escape(p) for p in parts]
        out = "".join(escaped_parts)

        # Emphasis & strikethrough
        out = self._format_emphasis(out)

        # Restore stashed tokens (may contain nested tokens? no, but loop once safely)
        for idx, val in enumerate(tokens):
            out = out.replace(f"\x00TOKEN{idx}\x00", val)
        return out

    @staticmethod
    def _format_emphasis(text: str) -> str:
        text = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", text)
        text = re.sub(r"___(.+?)___", r"<strong><em>\1</em></strong>", text)
        text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
        text = re.sub(r"__(.+?)__", r"<strong>\1</strong>", text)
        text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", text)
        text = re.sub(r"(?<![A-Za-z0-9_])_([^_]+?)_(?![A-Za-z0-9_])", r"<em>\1</em>", text)
        text = re.sub(r"~~(.+?)~~", r"<del>\1</del>", text)
        return text


# ---------------------------------------------------------------------------
# HTML Templates & CSS
# ---------------------------------------------------------------------------

DEFAULT_CSS = """\
:root {
  --bg: #ffffff;
  --fg: #1c1c1e;
  --muted: #636366;
  --border: #e5e5ea;
  --link: #0b57d0;
  --code-bg: #f5f5f7;
}

@media (prefers-color-scheme: dark) {
  :root {
    --bg: #161618;
    --fg: #e5e5e7;
    --muted: #98989d;
    --border: #2c2c2e;
    --link: #6ea8fe;
    --code-bg: #232326;
  }
}

* {
  box-sizing: border-box;
}

body {
  margin: 0 auto;
  padding: 2rem 1.25rem 4rem;
  max-width: 72ch;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Georgia, serif;
  font-size: 1.05rem;
  line-height: 1.7;
  color: var(--fg);
  background: var(--bg);
}

header.site-header {
  border-bottom: 1px solid var(--border);
  padding-bottom: 1rem;
  margin-bottom: 2.25rem;
}

.site-title {
  margin: 0 0 0.5rem;
  font-size: 1.35rem;
  font-weight: 700;
}

.site-title a {
  color: var(--fg);
  text-decoration: none;
}

nav.site-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 1rem;
  font-size: 0.95rem;
}

nav.site-nav a {
  color: var(--muted);
  text-decoration: none;
}

nav.site-nav a:hover,
a:hover {
  color: var(--link);
  text-decoration: underline;
}

a {
  color: var(--link);
}

h1, h2, h3, h4 {
  line-height: 1.3;
  margin-top: 2rem;
  margin-bottom: 0.75rem;
}

h1 {
  font-size: 1.9rem;
  margin-top: 0;
}

.meta {
  color: var(--muted);
  font-size: 0.92rem;
  margin-bottom: 1.75rem;
}

.post-list {
  list-style: none;
  padding: 0;
  margin: 1.5rem 0;
}

.post-list li {
  margin-bottom: 1.15rem;
  display: flex;
  gap: 1rem;
  align-items: baseline;
}

.post-list time {
  color: var(--muted);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.88rem;
  flex-shrink: 0;
  min-width: 6.5rem;
}

.post-item-body {
  display: flex;
  flex-direction: column;
  gap: 0.2rem;
}

.post-author {
  color: var(--muted);
  font-size: 0.9rem;
}

blockquote {
  margin: 1.5rem 0;
  padding: 0.25rem 1rem;
  border-left: 3px solid var(--border);
  color: var(--muted);
}

pre {
  background: var(--code-bg);
  padding: 1rem;
  overflow-x: auto;
  border-radius: 6px;
  font-size: 0.9rem;
}

code {
  background: var(--code-bg);
  padding: 0.15em 0.35em;
  border-radius: 4px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.9em;
}

pre code {
  background: transparent;
  padding: 0;
}

table {
  width: 100%;
  border-collapse: collapse;
  margin: 1.5rem 0;
}

th, td {
  border: 1px solid var(--border);
  padding: 0.5rem 0.75rem;
  text-align: left;
}

hr {
  border: 0;
  border-top: 1px solid var(--border);
  margin: 2rem 0;
}

.footnotes {
  font-size: 0.92rem;
  color: var(--muted);
  margin-top: 2.5rem;
}

.footnote-ref {
  text-decoration: none;
}

footer.site-footer {
  margin-top: 3.5rem;
  padding-top: 1rem;
  border-top: 1px solid var(--border);
  color: var(--muted);
  font-size: 0.88rem;
}

@media (max-width: 600px) {
  .post-list li {
    flex-direction: column;
    gap: 0.2rem;
  }
}
"""


def render_layout(
    *,
    site_title: str,
    page_title: str,
    description: str,
    nav_links: list[tuple[str, str]],
    content_html: str,
    footer_text: str,
) -> str:
    full_title = site_title if page_title == site_title else f"{page_title} | {site_title}"
    nav_html = "\n".join(
        f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'
        for label, href in nav_links
    )
    desc_meta = (
        f'<meta name="description" content="{html.escape(description, quote=True)}">'
        if description
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(full_title)}</title>
  {desc_meta}
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <header class="site-header">
    <div class="site-title"><a href="/">{html.escape(site_title)}</a></div>
    <nav class="site-nav">
      {nav_html}
    </nav>
  </header>
  <main>
    {content_html}
  </main>
  <footer class="site-footer">
    {html.escape(footer_text)}
  </footer>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Site builder
# ---------------------------------------------------------------------------

def load_document(path: Path, converter: MarkdownConverter, is_post: bool = False) -> Document:
    raw = path.read_text(encoding="utf-8")
    meta, body_md = split_frontmatter(raw)

    # Derive title
    title = str(meta.get("title", "")).strip()
    if not title:
        for line in body_md.splitlines():
            m = _HEADING_RE.match(line)
            if m:
                title = m.group(2).strip()
                break
    if not title:
        title = path.stem.replace("-", " ").replace("_", " ").title()

    slug = str(meta.get("slug", "")).strip() or slugify(path.stem)
    parsed_dt, date_str = parse_date(meta.get("date"), fallback_path=path if is_post else None)
    author = str(meta.get("author") or meta.get("authors") or "").strip()
    description = str(meta.get("description", "")).strip()
    draft = bool(meta.get("draft", False))
    nav_order = int(meta.get("nav_order", 100))
    show_in_nav = bool(meta.get("nav", True))

    body_html = converter.convert(body_md)
    url = f"/posts/{slug}/" if is_post else f"/{slug}/"

    return Document(
        slug=slug,
        title=title,
        body_md=body_md,
        body_html=body_html,
        date=parsed_dt,
        date_str=date_str,
        author=author,
        description=description,
        draft=draft,
        nav_order=nav_order,
        show_in_nav=show_in_nav,
        url=url,
        source_path=path,
        meta=meta,
    )


def render_post_list(posts: list[Document]) -> str:
    if not posts:
        return "<p>No posts yet.</p>"
    items: list[str] = []
    for post in posts:
        time_tag = f'<time datetime="{post.date_str}">{post.date_str}</time>' if post.date_str else "<time></time>"
        author_html = f'<div class="post-author">{html.escape(post.author)}</div>' if post.author else ""
        items.append(
            f'<li>{time_tag}'
            f'<div class="post-item-body">'
            f'<a href="{html.escape(post.url, quote=True)}">{html.escape(post.title)}</a>'
            f'{author_html}'
            f'</div></li>'
        )
    return '<ul class="post-list">\n' + "\n".join(items) + "\n</ul>"


def load_config(root: Path) -> dict[str, Any]:
    cfg_path = root / "site.toml"
    defaults: dict[str, Any] = {
        "title": "My Static Site",
        "description": "",
        "base_url": "",
        "author": "",
        "home_file": "content/_index.md",
        "posts_dirs": ["content/posts"],
        "pages_dir": "content/pages",
        "output_dir": ".",
        "recent_posts_limit": 10,
    }
    if cfg_path.exists():
        loaded = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        defaults.update(loaded)
    return defaults


def build_site(root: Path, include_drafts: bool = False) -> dict[str, int]:
    cfg = load_config(root)
    converter = MarkdownConverter()
    out_dir = (root / cfg["output_dir"]).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load posts (deduplicating by slug; earlier dirs in posts_dirs take priority)
    posts_by_slug: dict[str, Document] = {}
    for rel_dir in cfg["posts_dirs"]:
        pdir = root / rel_dir
        if not pdir.is_dir():
            continue
        for md_file in sorted(pdir.glob("*.md")):
            doc = load_document(md_file, converter, is_post=True)
            if doc.draft and not include_drafts:
                continue
            if doc.slug not in posts_by_slug:
                posts_by_slug[doc.slug] = doc

    posts = sorted(
        posts_by_slug.values(),
        key=lambda d: d.date or dt.datetime.min,
        reverse=True,
    )

    # 2. Load pages
    pages: list[Document] = []
    pages_dir = root / cfg["pages_dir"]
    if pages_dir.is_dir():
        for md_file in sorted(pages_dir.glob("*.md")):
            doc = load_document(md_file, converter, is_post=False)
            if doc.draft and not include_drafts:
                continue
            pages.append(doc)
    pages.sort(key=lambda p: (p.nav_order, p.title.lower()))

    # 3. Navigation links
    nav_links: list[tuple[str, str]] = [("Home", "/"), ("Posts", "/posts/")]
    for page in pages:
        if page.show_in_nav:
            nav_links.append((page.title, page.url))

    site_title = cfg["title"]
    footer_text = f"© {dt.date.today().year} {cfg.get('author') or site_title}"

    # 4. Write CSS and .nojekyll (so default GitHub Pages serves static files directly)
    (out_dir / "style.css").write_text(DEFAULT_CSS, encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    # 5. Build Homepage (index.html)
    home_path = root / cfg["home_file"]
    home_intro_html = ""
    home_desc = cfg.get("description", "")
    if home_path.exists():
        home_doc = load_document(home_path, converter, is_post=False)
        home_intro_html = home_doc.body_html
        if home_doc.description:
            home_desc = home_doc.description

    limit = int(cfg.get("recent_posts_limit", 10))
    recent_posts = posts[:limit] if limit > 0 else posts
    home_content = (
        f"{home_intro_html}\n"
        f"<h2>Recent Posts</h2>\n"
        f"{render_post_list(recent_posts)}\n"
        f'<p><a href="/posts/">All posts &rarr;</a></p>'
    )
    (out_dir / "index.html").write_text(
        render_layout(
            site_title=site_title,
            page_title=site_title,
            description=home_desc,
            nav_links=nav_links,
            content_html=home_content,
            footer_text=footer_text,
        ),
        encoding="utf-8",
    )

    # 6. Build Posts Archive (posts/index.html)
    posts_root = out_dir / "posts"
    posts_root.mkdir(parents=True, exist_ok=True)
    archive_content = f"<h1>Posts</h1>\n{render_post_list(posts)}"
    (posts_root / "index.html").write_text(
        render_layout(
            site_title=site_title,
            page_title="Posts",
            description=f"All posts on {site_title}",
            nav_links=nav_links,
            content_html=archive_content,
            footer_text=footer_text,
        ),
        encoding="utf-8",
    )

    # 7. Build individual posts (posts/<slug>/index.html)
    for post in posts:
        post_dir = posts_root / post.slug
        post_dir.mkdir(parents=True, exist_ok=True)
        meta_parts = []
        if post.date_str:
            meta_parts.append(f'<time datetime="{post.date_str}">{post.date_str}</time>')
        if post.author:
            meta_parts.append(f"by {html.escape(post.author)}")
        meta_html = f'<div class="meta">{" &middot; ".join(meta_parts)}</div>' if meta_parts else ""
        post_content = (
            f"<article>\n"
            f"<h1>{html.escape(post.title)}</h1>\n"
            f"{meta_html}\n"
            f"{post.body_html}\n"
            f"</article>\n"
            f'<p><a href="/posts/">&larr; Back to all posts</a></p>'
        )
        (post_dir / "index.html").write_text(
            render_layout(
                site_title=site_title,
                page_title=post.title,
                description=post.description or home_desc,
                nav_links=nav_links,
                content_html=post_content,
                footer_text=footer_text,
            ),
            encoding="utf-8",
        )

    # 8. Build individual pages (<slug>/index.html)
    for page in pages:
        page_dir = out_dir / page.slug
        page_dir.mkdir(parents=True, exist_ok=True)
        page_content = f"<article>\n<h1>{html.escape(page.title)}</h1>\n{page.body_html}\n</article>"
        (page_dir / "index.html").write_text(
            render_layout(
                site_title=site_title,
                page_title=page.title,
                description=page.description or home_desc,
                nav_links=nav_links,
                content_html=page_content,
                footer_text=footer_text,
            ),
            encoding="utf-8",
        )

    return {"posts": len(posts), "pages": len(pages)}


def add_markdown_file(
    root: Path,
    source: Path,
    doc_type: str = "post",
    title: str | None = None,
    slug: str | None = None,
) -> Path:
    if not source.is_file():
        raise FileNotFoundError(f"Markdown file not found: {source}")
    cfg = load_config(root)
    if doc_type == "page":
        target_dir = root / cfg["pages_dir"]
    else:
        target_dir = root / cfg["posts_dirs"][0]
    target_dir.mkdir(parents=True, exist_ok=True)

    target_name = f"{slugify(slug)}.md" if slug else f"{slugify(source.stem)}.md"
    dest = target_dir / target_name

    content = source.read_text(encoding="utf-8")
    meta, _ = split_frontmatter(content)
    if not meta:
        inferred_title = title or source.stem.replace("-", " ").replace("_", " ").title()
        today = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        fm = f'+++\ntitle = "{inferred_title}"\ndate = "{today}"\ndraft = false\n+++\n\n'
        dest.write_text(fm + content.lstrip("\n"), encoding="utf-8")
    else:
        shutil.copy2(source, dest)

    return dest


def serve_site(root: Path, port: int) -> None:
    cfg = load_config(root)
    out_dir = (root / cfg["output_dir"]).resolve()
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(out_dir))
    with http.server.ThreadingHTTPServer(("127.0.0.1", port), handler) as httpd:
        print(f"Serving {out_dir} at http://127.0.0.1:{port} (Ctrl+C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Zero-dependency Python static site generator.")
    sub = parser.add_subparsers(dest="command")

    build_p = sub.add_parser("build", help="Build the static site (default).")
    build_p.add_argument("--drafts", action="store_true", help="Include draft posts/pages.")

    add_p = sub.add_parser("add", help="Add a Markdown file as a post or page and rebuild.")
    add_p.add_argument("file", type=Path, help="Path to the .md file to add.")
    add_p.add_argument("--type", choices=["post", "page"], default="post", help="Content type (default: post).")
    add_p.add_argument("--title", help="Optional title if the file has no frontmatter.")
    add_p.add_argument("--slug", help="Optional URL slug.")

    serve_p = sub.add_parser("serve", help="Build and preview the site locally.")
    serve_p.add_argument("--port", type=int, default=8000, help="Port to serve on (default: 8000).")
    serve_p.add_argument("--drafts", action="store_true", help="Include draft posts/pages.")

    args = parser.parse_args()
    root = Path(__file__).resolve().parent

    if args.command == "add":
        dest = add_markdown_file(root, args.file, doc_type=args.type, title=args.title, slug=args.slug)
        counts = build_site(root)
        print(f"Added {args.type}: {dest.relative_to(root)}")
        print(f"Built site: {counts['posts']} posts, {counts['pages']} pages.")
    elif args.command == "serve":
        counts = build_site(root, include_drafts=args.drafts)
        print(f"Built site: {counts['posts']} posts, {counts['pages']} pages.")
        serve_site(root, args.port)
    else:
        include_drafts = getattr(args, "drafts", False)
        counts = build_site(root, include_drafts=include_drafts)
        print(f"Built site: {counts['posts']} posts, {counts['pages']} pages.")


if __name__ == "__main__":
    main()
