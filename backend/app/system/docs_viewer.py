"""Offline Markdown documentation viewer for Hydra Sound (/help/<name>.md)."""

from __future__ import annotations

import html
import re
from pathlib import Path

DOCS_DIR = Path(__file__).resolve().parents[3] / "docs"
_SAFE_DOC_RE = re.compile(r"^[A-Za-z0-9._\-]+\.md$")


def github_heading_slug(text: str) -> str:
    """Generate a GitHub-compatible heading anchor slug."""
    s = text.strip().lower()
    # Strip inline markdown formatting characters used in links/code/emphasis
    s = s.replace("`", "").replace("*", "")
    # Remove punctuation except spaces, hyphens, underscores
    s = re.sub(r"[^a-z0-9\s\-_]+", "", s)
    # GitHub converts each space to '-' (preserving multiple hyphens from removed symbols)
    s = re.sub(r"\s", "-", s)
    return s


def _render_inline(text: str) -> str:
    escaped = html.escape(text, quote=False)
    # Inline code first (protect its contents from bold/italic regexes)
    parts = re.split(r"(`[^`]+`)", escaped)
    out: list[str] = []
    for p in parts:
        if p.startswith("`") and p.endswith("`") and len(p) >= 2:
            out.append(f"<code>{p[1:-1]}</code>")
        else:
            p = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", p)
            p = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", p)
            out.append(p)
    return "".join(out)


def render_markdown_html(md_text: str, title: str = "Hydra Sound Docs") -> str:
    """Render a subset of GitHub-Flavored Markdown to self-contained dark HTML."""
    lines = md_text.splitlines()
    blocks: list[str] = []
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        if stripped == "---":
            blocks.append("<hr />")
            i += 1
            continue

        if stripped.startswith("```"):
            lang = html.escape(stripped[3:].strip())
            i += 1
            code_lines: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(html.escape(lines[i], quote=False))
                i += 1
            i += 1
            cls = f' class="language-{lang}"' if lang else ""
            blocks.append(f"<pre><code{cls}>" + "\n".join(code_lines) + "</code></pre>")
            continue

        if stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:\-|]+\|\s*$", lines[i + 1]):
            rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                row_s = lines[i].strip().strip("|")
                if not re.match(r"^[\s:\-|]+$", row_s):
                    rows.append([c.strip() for c in row_s.split("|")])
                i += 1
            if rows:
                thead = "<thead><tr>" + "".join(f"<th>{_render_inline(c)}</th>" for c in rows[0]) + "</tr></thead>"
                tbody = "<tbody>" + "".join(
                    "<tr>" + "".join(f"<td>{_render_inline(c)}</td>" for c in r) + "</tr>"
                    for r in rows[1:]
                ) + "</tbody>"
                blocks.append(f'<div class="table-wrap"><table>{thead}{tbody}</table></div>')
            continue

        m_h = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m_h:
            lvl = len(m_h.group(1))
            raw = m_h.group(2).strip()
            slug = github_heading_slug(raw)
            blocks.append(f'<h{lvl} id="{html.escape(slug, quote=True)}">{_render_inline(raw)}</h{lvl}>')
            i += 1
            continue

        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            blocks.append("<blockquote><p>" + "<br />".join(_render_inline(q) for q in q_lines) + "</p></blockquote>")
            continue

        m_ul = re.match(r"^[-*]\s+(.*)$", stripped)
        if m_ul:
            items: list[str] = []
            while i < len(lines) and re.match(r"^\s*[-*]\s+", lines[i]):
                items.append("<li>" + _render_inline(re.sub(r"^\s*[-*]\s+", "", lines[i]).strip()) + "</li>")
                i += 1
            blocks.append("<ul>" + "".join(items) + "</ul>")
            continue

        m_ol = re.match(r"^\d+\.\s+(.*)$", stripped)
        if m_ol:
            items = []
            while i < len(lines) and re.match(r"^\s*\d+\.\s+", lines[i]):
                items.append("<li>" + _render_inline(re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip()) + "</li>")
                i += 1
            blocks.append("<ol>" + "".join(items) + "</ol>")
            continue

        # Collect paragraph lines
        p_lines: list[str] = []
        while i < len(lines):
            s = lines[i].strip()
            if not s or s == "---" or s.startswith(("#", ">", "```", "|")) or re.match(r"^([-*]|\d+\.)\s+", s):
                break
            p_lines.append(s)
            i += 1
        blocks.append("<p>" + " ".join(_render_inline(pl) for pl in p_lines) + "</p>")

    safe_title = html.escape(title)
    body = "\n".join(blocks)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{
      margin: 0; padding: 24px 16px 64px;
      background: #0d1117; color: #e6edf3;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      line-height: 1.6;
    }}
    .wrap {{ max-width: 900px; margin: 0 auto; }}
    .topbar {{
      display: flex; align-items: center; justify-content: space-between;
      padding-bottom: 12px; margin-bottom: 20px; border-bottom: 1px solid #30363d;
      font-size: 13px; color: #8b949e;
    }}
    .topbar a {{ color: #60a5fa; text-decoration: none; }}
    h1, h2, h3, h4 {{ color: #f0f6fc; scroll-margin-top: 16px; margin-top: 1.4em; }}
    h1 {{ margin-top: 0.2em; border-bottom: 1px solid #30363d; padding-bottom: 8px; }}
    h2 {{ border-bottom: 1px solid #21262d; padding-bottom: 6px; }}
    code {{
      background: #161b22; border: 1px solid #30363d; border-radius: 4px;
      padding: 1px 5px; font-family: ui-monospace, Consolas, monospace; font-size: 0.9em;
    }}
    pre {{
      background: #161b22; border: 1px solid #30363d; border-radius: 8px;
      padding: 12px; overflow-x: auto;
    }}
    pre code {{ border: none; padding: 0; background: transparent; }}
    blockquote {{
      margin: 12px 0; padding: 8px 14px;
      background: #161b22; border-left: 4px solid #3b82f6; border-radius: 4px;
      color: #c9d1d9;
    }}
    .table-wrap {{ overflow-x: auto; margin: 12px 0; }}
    table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
    th, td {{ border: 1px solid #30363d; padding: 8px 10px; text-align: left; vertical-align: top; }}
    th {{ background: #161b22; color: #f0f6fc; }}
    hr {{ border: none; border-top: 1px solid #30363d; margin: 24px 0; }}
    li {{ margin: 4px 0; }}
    :target {{ background: rgba(56, 189, 248, 0.14); border-radius: 4px; padding: 2px 6px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <span>Hydra Sound \u00b7 Local Documentation ({safe_title})</span>
      <a href="/v2/">\u2190 Back to Hydra Sound</a>
    </div>
    {body}
  </div>
</body>
</html>"""


def resolve_local_doc(filename: str) -> Path | None:
    """Resolve a safe markdown filename inside `docs/`, preventing path traversal."""
    clean = (filename or "").strip()
    if not _SAFE_DOC_RE.match(clean):
        return None
    target = (DOCS_DIR / clean).resolve()
    try:
        target.relative_to(DOCS_DIR.resolve())
    except ValueError:
        return None
    return target if target.is_file() else None
