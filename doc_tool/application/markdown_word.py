# -*- coding: utf-8 -*-
"""Markdown → Word/HTML 渲染器（纯 Python 状态机 + Mermaid 离线渲染 + 双样式表）。

双样式表解耦：
- ``WORD_STYLE_CSS``：专供 Word HTML 导入（宋体 / Times New Roman、A4 版心、
  Word 兼容表格与标题映射、修复 ``vertical-align: middle`` 与 ``table-layout: fixed``）；
- ``BROWSER_READER_CSS``：专供最终落盘 ``.html`` 产物（``Markdown → HTML`` /
  ``Word → HTML`` / ``Excel → HTML``），提供 920px 阅读版心、H1~H3 目录导航、
  表格横向滚动容器、舒适代码块、自适应暗色模式与 ``@media print``。
"""

from __future__ import annotations

import html as _html
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple
from urllib.parse import quote as _url_quote

# A4 纵向：版心宽 = 21cm - 左右页边距（各 3.0cm）= 15cm。图片按此上限缩放。
PAGE_TEXT_WIDTH_MM = 150.0
_MM_TO_PX = 96.0 / 25.4

_UL_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)\s*([A-Za-z0-9_+\-#.]*)\s*$")
_HR_RE = re.compile(r"^\s*([-*_])\s*(?:\1\s*){2,}$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_EMPTY_PAR_RE = re.compile(r"^\s*<EMPTY_PAR/>\s*$")
_COMMENT_RE = re.compile(r"^\s*<!--.*-->\s*$")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\n]+)\)")

_CODE_MULTI_RE = re.compile(r"(`+)(.+?)\1")
_MATH_BLOCK_RE = re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$")
_MATH_INLINE_RE = re.compile(r"(?<!\\)\$(?!\s)([^\n$]+?)(?<!\s)(?<!\\)\$")
_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|~/$])")
_BOLD_ITALIC_RE = re.compile(r"\*\*\*(.+?)\*\*\*|___(.+?)___")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_EMPHASIS_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)|(?<!_)_([^_\n]+?)_(?!_)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")

WORD_STYLE_CSS = """
@page { size: 21.0cm 29.7cm; margin: 2.54cm 3.0cm; }
html { font-family: 'Times New Roman','宋体',SimSun,serif; }
body { font-family: 'Times New Roman','宋体',SimSun,serif; font-size: 10.5pt;
       line-height: 1.5; color: #000; margin: 0; }
p { margin: 0 0 6.0pt 0; text-align: justify; orphans: 2; widows: 2; }
h1, h2, h3, h4, h5, h6 {
    font-family: '微软雅黑','黑体',SimHei,'Times New Roman',sans-serif;
    color: #1F3864; page-break-after: avoid; line-height: 1.3;
    margin: 12.0pt 0 6.0pt 0; text-align: left; }
h1 { font-size: 18pt; }
h2 { font-size: 15pt; }
h3 { font-size: 13pt; }
h4 { font-size: 12pt; color: #2E5395; }
h5 { font-size: 11pt; color: #404040; }
h6 { font-size: 10.5pt; color: #595959; }
ul, ol { margin: 0 0 6.0pt 0; padding-left: 21.0pt; }
li { margin: 0 0 3.0pt 0; line-height: 1.4; }
table { border-collapse: collapse; width: 100%; table-layout: fixed;
        word-wrap: break-word; margin: 0 0 8.0pt 0; }
th, td { border: 0.5pt solid #8C8C8C; padding: 3.0pt 5.4pt; font-size: 10pt;
         line-height: 1.3; vertical-align: middle; overflow-wrap: break-word; }
th { background: #E8EDF5; font-weight: bold; text-align: center;
     font-family: '微软雅黑','黑体',SimHei,sans-serif; }
tr { page-break-inside: avoid; }
pre { font-family: Consolas,'Courier New',monospace; font-size: 9pt;
      background: #F5F5F5; border: 0.5pt solid #D0D0D0; padding: 6.0pt;
      margin: 0 0 8.0pt 0; line-height: 1.2; white-space: pre-wrap;
      page-break-inside: avoid; }
code { font-family: Consolas,'Courier New',monospace; font-size: 9.5pt; }
blockquote { margin: 0 0 8.0pt 0; padding: 2.0pt 0 2.0pt 12.0pt;
             border-left: 2.25pt solid #BFBFBF; color: #404040; }
img { border: none; }
hr { border: none; border-top: 0.75pt solid #BFBFBF; margin: 12.0pt 0; }
a { color: #000; text-decoration: none; }
.caption { font-size: 9pt; color: #595959; text-align: center; margin: 0 0 8.0pt 0; }
""".strip()

BROWSER_READER_CSS = """
:root {
  --bg: #f8fafc;
  --surface: #ffffff;
  --surface-alt: #f1f5f9;
  --text: #1e293b;
  --text-muted: #64748b;
  --border: #cbd5e1;
  --accent: #2563eb;
  --th-bg: #eef2f7;
  --code-bg: #f1f5f9;
  --quote-border: #94a3b8;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f172a;
    --surface: #1e293b;
    --surface-alt: #273549;
    --text: #e2e8f0;
    --text-muted: #94a3b8;
    --border: #334155;
    --accent: #60a5fa;
    --th-bg: #273549;
    --code-bg: #0f172a;
    --quote-border: #475569;
  }
}
* { box-sizing: border-box; }
html { background: var(--bg); color: var(--text); }
body {
  margin: 0;
  padding: 24px 16px 56px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif;
  font-size: 15.5px;
  line-height: 1.72;
  background: var(--bg);
  color: var(--text);
}
main.reader-main {
  max-width: 920px;
  margin: 0 auto;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 32px 40px;
}
nav.reader-toc {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 16px;
  margin: 0 0 24px 0;
  font-size: 0.92em;
}
nav.reader-toc .toc-title { font-weight: 700; margin-bottom: 6px; color: var(--text); }
nav.reader-toc ul { margin: 0; padding-left: 18px; list-style: disc; }
nav.reader-toc li { margin: 2px 0; }
nav.reader-toc li.toc-l2 { margin-left: 14px; }
nav.reader-toc li.toc-l3 { margin-left: 28px; }
nav.reader-toc a { color: var(--accent); text-decoration: none; }
nav.reader-toc a:hover { text-decoration: underline; }
h1, h2, h3, h4, h5, h6 {
  margin: 1.35em 0 0.55em;
  line-height: 1.35;
  font-weight: 700;
  color: var(--text);
}
h1 { font-size: 1.85em; border-bottom: 1px solid var(--border); padding-bottom: 0.25em; }
h2 { font-size: 1.45em; }
h3 { font-size: 1.2em; }
p { margin: 0 0 0.9em; }
ul, ol { margin: 0 0 0.9em; padding-left: 1.7em; }
li { margin: 0.25em 0; }
.table-wrap { overflow-x: auto; margin: 0 0 1.1em; }
table { border-collapse: collapse; width: 100%; min-width: 320px; font-size: 0.94em; }
th, td {
  border: 1px solid var(--border);
  padding: 7px 11px;
  vertical-align: middle;
  word-wrap: break-word;
}
th { background: var(--th-bg); font-weight: 600; text-align: left; }
pre {
  font-family: Consolas, "Cascadia Mono", "Courier New", monospace;
  font-size: 0.88em;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 12px 14px;
  margin: 0 0 1em;
  overflow-x: auto;
  line-height: 1.5;
  white-space: pre-wrap;
}
code {
  font-family: Consolas, "Cascadia Mono", "Courier New", monospace;
  font-size: 0.9em;
  background: var(--surface-alt);
  padding: 1px 5px;
  border-radius: 4px;
}
pre code { background: transparent; padding: 0; }
blockquote {
  margin: 0 0 1em;
  padding: 6px 14px;
  border-left: 4px solid var(--quote-border);
  background: var(--surface-alt);
  color: var(--text-muted);
  border-radius: 0 6px 6px 0;
}
blockquote > :last-child { margin-bottom: 0; }
.mermaid-diagram {
  text-align: center;
  margin: 1em 0;
  padding: 12px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow-x: auto;
}
.mermaid-diagram svg { max-width: 100%; height: auto; }
img { max-width: 100%; height: auto; border: none; border-radius: 4px; }
hr { border: none; border-top: 1px solid var(--border); margin: 1.5em 0; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.caption { font-size: 0.86em; color: var(--text-muted); text-align: center; margin: -0.4em 0 1em; }
@media print {
  html, body { background: #fff; color: #000; padding: 0; }
  main.reader-main { max-width: none; border: none; padding: 0; border-radius: 0; }
  nav.reader-toc { page-break-after: avoid; }
  pre, tr, .mermaid-diagram { page-break-inside: avoid; }
}
""".strip()


@dataclass
class _ListItem:
    text: str
    indent: int
    ordered: bool


@dataclass
class _ListNode:
    text: str
    ordered: bool
    children: List["_ListNode"] = field(default_factory=list)


@dataclass
class _RenderContext:
    base_dir: Path
    output_dir: Optional[Path]
    reader_mode: bool
    mermaid_dir: Optional[Path] = None
    mermaid_counter: int = 0
    toc_entries: List[Tuple[int, str, str]] = field(default_factory=list)
    heading_counter: int = 0

    def next_mermaid_png_path(self) -> Path:
        self.mermaid_counter += 1
        target_dir = self.mermaid_dir
        if target_dir is None:
            target_dir = Path(tempfile.gettempdir()) / "doc_tool_mermaid"
        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir / f"mermaid_{os.getpid()}_{self.mermaid_counter}.png"

    def next_heading_id(self, level: int, plain_title: str) -> str:
        self.heading_counter += 1
        anchor = f"sec-{self.heading_counter}"
        if 1 <= level <= 3 and plain_title.strip():
            self.toc_entries.append((level, anchor, plain_title.strip()))
        return anchor


def _fit_image_width(declared: Optional[Tuple[int, int]], path: Path) -> Optional[int]:
    """返回不超过版心的显示宽度（px），拿不到尺寸时返回 None。"""
    max_px = int(PAGE_TEXT_WIDTH_MM * _MM_TO_PX)
    if declared:
        return min(max_px, declared[0])
    try:
        from PIL import Image

        with Image.open(str(path)) as image:
            width = int(image.width)
    except Exception:
        return None
    return min(max_px, width)


def _resolve_image(
    raw: str,
    base_dir: Path,
    declared: Optional[Tuple[int, int]],
    *,
    output_dir: Optional[Path] = None,
) -> Tuple[Optional[str], Optional[int]]:
    """把 Markdown 里的图片引用解析成 HTML 可用地址 + 显示宽度。"""
    if raw.startswith(("http://", "https://", "file:", "data:")):
        return raw, None
    from urllib.parse import unquote

    decoded_raw = unquote(raw)
    candidates = [raw, decoded_raw] if decoded_raw != raw else [raw]
    resolved: Optional[Path] = None
    for item in candidates:
        cand = Path(item)
        if not cand.is_absolute():
            cand = base_dir / item.replace("\\", "/")
        if cand.is_file():
            resolved = cand.resolve()
            break
    if resolved is None:
        return None, None
    width = _fit_image_width(declared, resolved)
    if output_dir is None:
        return resolved.as_uri(), width
    try:
        relative = os.path.relpath(str(resolved), str(Path(output_dir).resolve()))
    except (OSError, ValueError):
        return resolved.as_uri(), width
    return _url_quote(relative.replace("\\", "/"), safe="/:"), width


def _parse_link_or_image_target(inner: str, is_image: bool) -> Tuple[str, Optional[Tuple[int, int]]]:
    text = inner.strip()
    declared: Optional[Tuple[int, int]] = None
    if is_image:
        size_m = re.match(r"^(.*?)\s+=(\d+)x(\d+)$", text)
        if size_m:
            text = size_m.group(1).strip()
            declared = (int(size_m.group(2)), int(size_m.group(3)))
    if len(text) >= 2 and text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    return text, declared


def _scan_links_and_images(
    text: str,
    base_dir: Path,
    output_dir: Optional[Path],
    stash_fn,
) -> str:
    """扫描 ![alt](url) 与 [label](url)，支持 URL 含空格与成对括号（如 a (1).png）。"""
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        is_image = False
        if text[i] == "!" and i + 1 < n and text[i + 1] == "[":
            is_image = True
            bracket_start = i + 1
        elif text[i] == "[":
            bracket_start = i
        else:
            out.append(text[i])
            i += 1
            continue

        # 找闭合 ']'
        j = bracket_start + 1
        bracket_depth = 1
        while j < n and bracket_depth > 0:
            if text[j] == "[":
                bracket_depth += 1
            elif text[j] == "]":
                bracket_depth -= 1
                if bracket_depth == 0:
                    break
            j += 1
        if bracket_depth != 0 or j + 1 >= n or text[j + 1] != "(":
            out.append(text[i])
            i += 1
            continue

        # 找平衡的闭合 ')'
        k = j + 2
        paren_depth = 1
        while k < n and paren_depth > 0:
            if text[k] == "(":
                paren_depth += 1
            elif text[k] == ")":
                paren_depth -= 1
                if paren_depth == 0:
                    break
            k += 1
        if paren_depth != 0:
            out.append(text[i])
            i += 1
            continue

        label = text[bracket_start + 1: j]
        raw_target = text[j + 2: k]
        target_url, declared = _parse_link_or_image_target(raw_target, is_image)

        if is_image:
            href, width = _resolve_image(target_url, base_dir, declared, output_dir=output_dir)
            if href is None:
                out.append("[{0}]".format(label))
            else:
                attrs = 'src="{0}" alt="{1}"'.format(
                    _html.escape(href, quote=True),
                    _html.escape(label, quote=True),
                )
                if width:
                    attrs += ' width="{0}"'.format(width)
                out.append(stash_fn("<img {0}/>".format(attrs)))
        else:
            out.append(
                stash_fn(
                    '<a href="{0}">{1}</a>'.format(
                        _html.escape(target_url, quote=True),
                        _html.escape(label, quote=False),
                    )
                )
            )
        i = k + 1
    return "".join(out)


def _inline(
    text: str,
    base_dir: Path,
    output_dir: Optional[Path] = None,
    *,
    allow_br: bool = False,
) -> str:
    """行内元素：保护行内代码、数学公式、反斜杠转义、链接/图片后再解析强调。"""
    guarded_code: List[str] = []
    guarded_math: List[str] = []
    guarded_esc: List[str] = []
    tags: List[str] = []

    def _guard_code(match: re.Match) -> str:
        content = match.group(2)
        if len(content) >= 2 and content.startswith(" ") and content.endswith(" ") and content.strip():
            content = content[1:-1]
        guarded_code.append(content)
        return "\x00C{0}\x00".format(len(guarded_code) - 1)

    def _guard_math_block(match: re.Match) -> str:
        guarded_math.append("$${0}$$".format(match.group(1)))
        return "\x00M{0}\x00".format(len(guarded_math) - 1)

    def _guard_math_inline(match: re.Match) -> str:
        guarded_math.append("${0}$".format(match.group(1)))
        return "\x00M{0}\x00".format(len(guarded_math) - 1)

    def _guard_esc(match: re.Match) -> str:
        guarded_esc.append(match.group(1))
        return "\x00E{0}\x00".format(len(guarded_esc) - 1)

    def _stash(tag: str) -> str:
        tags.append(tag)
        return "\x01T{0}\x01".format(len(tags) - 1)

    work = _CODE_MULTI_RE.sub(_guard_code, text)
    work = _MATH_BLOCK_RE.sub(_guard_math_block, work)
    work = _MATH_INLINE_RE.sub(_guard_math_inline, work)
    work = _ESCAPE_RE.sub(_guard_esc, work)
    if allow_br:
        work = re.sub(r"<br\s*/?>", "\x02BR\x02", work, flags=re.IGNORECASE)

    work = _scan_links_and_images(work, base_dir, output_dir, _stash)
    out = _html.escape(work, quote=False)

    out = _BOLD_ITALIC_RE.sub(
        lambda m: "<b><i>{0}</i></b>".format(m.group(1) or m.group(2)), out
    )
    out = _BOLD_RE.sub(lambda m: "<b>{0}</b>".format(m.group(1) or m.group(2)), out)
    out = _EMPHASIS_RE.sub(lambda m: "<i>{0}</i>".format(m.group(1) or m.group(2)), out)
    out = _STRIKE_RE.sub(lambda m: "<s>{0}</s>".format(m.group(1)), out)

    for index, tag in enumerate(tags):
        out = out.replace("\x01T{0}\x01".format(index), tag)
    for index, esc in enumerate(guarded_esc):
        out = out.replace("\x00E{0}\x00".format(index), _html.escape(esc, quote=False))
    for index, mtext in enumerate(guarded_math):
        out = out.replace("\x00M{0}\x00".format(index), _html.escape(mtext, quote=False))
    for index, code in enumerate(guarded_code):
        out = out.replace(
            "\x00C{0}\x00".format(index),
            "<code>{0}</code>".format(_html.escape(code, quote=False)),
        )
    if allow_br:
        out = out.replace("\x02BR\x02", "<br/>")
    return out


def _split_pipe_row(line: str) -> List[str]:
    """切分 Markdown 表格行：支持转义 \\|、行内代码内含 | 以及无首尾竖线的 GFM 表格。"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]

    cells: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(s)
    code_ticks = 0
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and code_ticks == 0:
            next_ch = s[i + 1]
            if next_ch == "|":
                buf.append("|")
                i += 2
                continue
            buf.append(ch)
            buf.append(next_ch)
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and s[j] == "`":
                j += 1
            tick_len = j - i
            if code_ticks == 0:
                code_ticks = tick_len
            elif code_ticks == tick_len:
                code_ticks = 0
            buf.append(s[i:j])
            i = j
            continue
        if ch == "|" and code_ticks == 0:
            cells.append("".join(buf).strip())
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _is_separator_row(cells: Sequence[str]) -> bool:
    if not cells:
        return False
    has_dash = False
    for cell in cells:
        c = cell.strip()
        if not c or not re.fullmatch(r":?-{2,}:?|:?-+:?", c):
            return False
        if "-" in c:
            has_dash = True
    return has_dash


def _alignments(cells: Sequence[str]) -> List[str]:
    result: List[str] = []
    for cell in cells:
        c = cell.strip()
        left, right = c.startswith(":"), c.endswith(":")
        if left and right:
            result.append("center")
        elif right:
            result.append("right")
        else:
            result.append("left")
    return result


def _render_table(
    lines: Sequence[str], base_dir: Path, output_dir: Optional[Path] = None, *, reader_mode: bool = False
) -> str:
    if len(lines) < 2:
        return ""
    header = _split_pipe_row(lines[0])
    sep = _split_pipe_row(lines[1])
    if not _is_separator_row(sep):
        return ""
    col_count = max(len(header), len(sep))
    aligns = _alignments(sep)
    while len(aligns) < col_count:
        aligns.append("left")
    while len(header) < col_count:
        header.append("")

    parts = ["<table>", "<thead><tr>"]
    for idx, cell in enumerate(header[:col_count]):
        align = aligns[idx]
        style = "" if align == "left" else ' style="text-align:{0}"'.format(align)
        parts.append("<th{0}>{1}</th>".format(
            style, _inline(cell, base_dir, output_dir, allow_br=True)
        ))
    parts.append("</tr></thead>")

    body_rows = [_split_pipe_row(line) for line in lines[2:]]
    if body_rows:
        parts.append("<tbody>")
        for row in body_rows:
            padded = list(row[:col_count])
            while len(padded) < col_count:
                padded.append("")
            parts.append("<tr>")
            for idx, cell in enumerate(padded):
                align = aligns[idx]
                style = "" if align == "left" else ' style="text-align:{0}"'.format(align)
                parts.append("<td{0}>{1}</td>".format(
                    style, _inline(cell, base_dir, output_dir, allow_br=True)
                ))
            parts.append("</tr>")
        parts.append("</tbody>")
    parts.append("</table>")
    html_tbl = "".join(parts)
    if reader_mode:
        return '<div class="table-wrap">{0}</div>'.format(html_tbl)
    return html_tbl


def _format_list_item_text(raw_text: str, base_dir: Path, output_dir: Optional[Path]) -> str:
    task_m = _TASK_RE.match(raw_text)
    if task_m:
        checked = task_m.group(1).lower() == "x"
        mark = "☑" if checked else "☐"
        return "{0} {1}".format(mark, _inline(task_m.group(2), base_dir, output_dir))
    return _inline(raw_text, base_dir, output_dir)


def _render_list(
    items: Sequence[_ListItem], base_dir: Path, output_dir: Optional[Path] = None
) -> str:
    """以树状/栈状态机渲染任意缩进与同级混排有序/无序列表及任务清单。"""
    if not items:
        return ""

    # 将连续列表项按缩进构造成树（每个同级节点组允许 ul/ol 混排切换）
    def _build_nodes(seq: Sequence[_ListItem], start: int, min_indent: int) -> Tuple[List[_ListNode], int]:
        nodes: List[_ListNode] = []
        idx = start
        while idx < len(seq):
            cur = seq[idx]
            if cur.indent < min_indent:
                break
            if cur.indent > min_indent and nodes:
                children, idx = _build_nodes(seq, idx, cur.indent)
                nodes[-1].children.extend(children)
                continue
            node = _ListNode(text=cur.text, ordered=cur.ordered)
            nodes.append(node)
            idx += 1
        return nodes, idx

    def _emit_nodes(nodes: Sequence[_ListNode]) -> str:
        if not nodes:
            return ""
        out: List[str] = []
        i = 0
        while i < len(nodes):
            cur_ordered = nodes[i].ordered
            tag = "ol" if cur_ordered else "ul"
            out.append("<{0}>".format(tag))
            while i < len(nodes) and nodes[i].ordered == cur_ordered:
                node = nodes[i]
                inner = _format_list_item_text(node.text, base_dir, output_dir)
                if node.children:
                    inner += _emit_nodes(node.children)
                out.append("<li>{0}</li>".format(inner))
                i += 1
            out.append("</{0}>".format(tag))
        return "".join(out)

    root_nodes, _ = _build_nodes(items, 0, items[0].indent)
    return _emit_nodes(root_nodes)


def _render_code_block(language: str, code_lines: Sequence[str]) -> str:
    attrs = ' class="language-{0}"'.format(_html.escape(language, quote=True)) if language else ""
    rendered_lines: List[str] = []
    for line in code_lines:
        expanded = line.expandtabs(4)
        leading = len(expanded) - len(expanded.lstrip(" "))
        if leading > 0:
            prefix = "&nbsp;" * leading
            rendered_lines.append(prefix + _html.escape(expanded[leading:], quote=False))
        else:
            rendered_lines.append(_html.escape(expanded, quote=False))
    return "<pre><code{0}>{1}</code></pre>".format(attrs, "<br/>".join(rendered_lines))


def _render_mermaid_block(code_lines: Sequence[str], ctx: _RenderContext) -> str:
    source = "\n".join(code_lines).strip()
    if not source:
        return _render_code_block("mermaid", code_lines)
    try:
        from doc_tool.application.content import mermaid as _mermaid

        want_png = not ctx.reader_mode
        res = _mermaid.render(source, want_png=want_png)
        if res.ok:
            if ctx.reader_mode and res.svg:
                svg_text = res.svg.decode("utf-8", errors="replace")
                # 剥离 XML 声明以免混入 HTML5 DOM
                svg_text = re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", svg_text)
                return '<div class="mermaid-diagram">{0}</div>'.format(svg_text)
            if not ctx.reader_mode and res.png:
                png_path = ctx.next_mermaid_png_path()
                png_path.write_bytes(res.png)
                max_px = int(PAGE_TEXT_WIDTH_MM * _MM_TO_PX)
                width = min(max_px, res.width) if res.width else None
                attrs = 'src="{0}" alt="Mermaid Diagram"'.format(
                    _html.escape(png_path.resolve().as_uri(), quote=True)
                )
                if width:
                    attrs += ' width="{0}"'.format(width)
                return '<p style="text-align:center"><img {0}/></p>'.format(attrs)
    except Exception:
        pass
    # 渲染不可用或语法错误：安全降级为代码块，绝不阻断文档转换
    return _render_code_block("mermaid", code_lines)


def _is_table_start(lines: Sequence[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    cur = lines[index].strip()
    nxt = lines[index + 1].strip()
    if "|" not in cur or "|" not in nxt:
        return False
    return _is_separator_row(_split_pipe_row(nxt))


def _render_blocks(lines: Sequence[str], ctx: _RenderContext, *, collect_toc: bool = True) -> List[str]:
    body: List[str] = []
    paragraph: List[str] = []
    index = 0
    base_dir = ctx.base_dir
    output_dir = ctx.output_dir

    def flush_paragraph() -> None:
        if paragraph:
            text = " ".join(part.strip() for part in paragraph).strip()
            del paragraph[:]
            if text:
                body.append("<p>{0}</p>".format(_inline(text, base_dir, output_dir)))

    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or _EMPTY_PAR_RE.match(raw):
            flush_paragraph()
            index += 1
            continue
        if _COMMENT_RE.match(raw):
            flush_paragraph()
            index += 1
            continue

        # 嵌入的原生 HTML <table> 块（来自 Word→MD 复杂表格还原）
        if stripped.lower().startswith("<table"):
            flush_paragraph()
            tbl_buf: List[str] = [raw]
            if "</table>" not in stripped.lower():
                index += 1
                while index < len(lines):
                    tbl_buf.append(lines[index])
                    if "</table>" in lines[index].lower():
                        break
                    index += 1
            index += 1
            raw_tbl = "\n".join(tbl_buf)
            if ctx.reader_mode:
                body.append('<div class="table-wrap">{0}</div>'.format(raw_tbl))
            else:
                body.append(raw_tbl)
            continue

        fence = _FENCE_RE.match(raw)
        if fence:
            flush_paragraph()
            marker = fence.group(1)[:3]
            language = fence.group(2)
            code: List[str] = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith(marker):
                code.append(lines[index])
                index += 1
            index += 1
            if language.lower() == "mermaid":
                body.append(_render_mermaid_block(code, ctx))
            else:
                body.append(_render_code_block(language, code))
            continue

        heading = _HEADING_RE.match(stripped)
        if heading:
            flush_paragraph()
            level = len(heading.group(1))
            raw_title = heading.group(2)
            rendered_title = _inline(raw_title, base_dir, output_dir)
            if ctx.reader_mode and collect_toc:
                plain_title = re.sub(r"<[^>]+>", "", rendered_title)
                anchor = ctx.next_heading_id(level, plain_title)
                body.append('<h{0} id="{1}">{2}</h{0}>'.format(level, anchor, rendered_title))
            else:
                body.append("<h{0}>{1}</h{0}>".format(level, rendered_title))
            index += 1
            continue

        if _HR_RE.match(stripped) and "|" not in stripped:
            flush_paragraph()
            body.append("<hr/>")
            index += 1
            continue

        if _is_table_start(lines, index):
            flush_paragraph()
            table_lines: List[str] = [lines[index].strip(), lines[index + 1].strip()]
            index += 2
            while index < len(lines):
                cand = lines[index].strip()
                if not cand or "|" not in cand:
                    break
                if _HEADING_RE.match(cand) or _FENCE_RE.match(lines[index]) or _QUOTE_RE.match(lines[index]):
                    break
                table_lines.append(cand)
                index += 1
            table_html = _render_table(
                table_lines, base_dir, output_dir, reader_mode=ctx.reader_mode
            )
            if table_html:
                body.append(table_html)
            continue

        if _QUOTE_RE.match(raw):
            flush_paragraph()
            quoted: List[str] = []
            while index < len(lines):
                match = _QUOTE_RE.match(lines[index])
                if match is None:
                    break
                quoted.append(match.group(1))
                index += 1
            inner_html = "".join(_render_blocks(quoted, ctx, collect_toc=False))
            body.append("<blockquote>{0}</blockquote>".format(inner_html))
            continue

        if _UL_RE.match(raw) or _OL_RE.match(raw):
            flush_paragraph()
            items: List[_ListItem] = []
            while index < len(lines):
                bullet = _UL_RE.match(lines[index])
                number = _OL_RE.match(lines[index]) if bullet is None else None
                if bullet is None and number is None:
                    break
                match = bullet or number
                items.append(_ListItem(
                    text=match.group(3),
                    indent=len(match.group(1).replace("\t", "    ")),
                    ordered=number is not None,
                ))
                index += 1
            body.append(_render_list(items, base_dir, output_dir))
            continue

        # 独立图片行（支持空格与成对括号）
        if stripped.startswith("![") and stripped.endswith(")"):
            solo_tokens: List[str] = []
            probe = _scan_links_and_images(
                stripped, base_dir, output_dir, lambda tag: solo_tokens.append(tag) or "\x01SOLO\x01"
            )
            if probe == "\x01SOLO\x01" and len(solo_tokens) == 1:
                flush_paragraph()
                alt_m = re.match(r"^!\[([^\]]*)\]", stripped)
                alt = alt_m.group(1) if alt_m else ""
                body.append('<p style="text-align:center">{0}</p>'.format(solo_tokens[0]))
                if alt:
                    body.append('<p class="caption">{0}</p>'.format(_html.escape(alt, quote=False)))
                index += 1
                continue
            if stripped.startswith("![") and "]" in stripped and not solo_tokens:
                # 缺失图片独立行
                alt_m = re.match(r"^!\[([^\]]*)\]\(", stripped)
                if alt_m and probe == "[{0}]".format(alt_m.group(1)):
                    flush_paragraph()
                    body.append("<p>{0}</p>".format(_html.escape(probe, quote=False)))
                    index += 1
                    continue

        paragraph.append(stripped)
        index += 1

    flush_paragraph()
    return body


def _build_reader_toc(entries: Sequence[Tuple[int, str, str]]) -> str:
    if len(entries) < 2:
        return ""
    items = [
        '<li class="toc-l{0}"><a href="#{1}">{2}</a></li>'.format(
            level, anchor, _html.escape(title, quote=False)
        )
        for level, anchor, title in entries
    ]
    return '<nav class="reader-toc"><div class="toc-title">目录导航</div><ul>{0}</ul></nav>'.format(
        "".join(items)
    )


def read_markdown_text(path: Path) -> str:
    """读取 Markdown 源文本：UTF-8（含 BOM）优先，失败回退 GBK。"""
    from doc_tool.application.text_convert import read_text_file

    return read_text_file(path)


def markdown_to_word_html(
    md_text: str,
    base_dir: Path,
    title: str = "",
    *,
    output_dir: Optional[Path] = None,
    reader_mode: Optional[bool] = None,
    mermaid_dir: Optional[Path] = None,
) -> str:
    """把 Markdown 渲染成完整 HTML 文档。

    ``output_dir`` 为空且未指定 ``reader_mode=True`` 时走 Word 导入样式（``WORD_STYLE_CSS``，
    图片用绝对 ``file://`` URI，Mermaid 转成 PNG 内嵌）；否则走 ``BROWSER_READER_CSS``
    浏览器阅读模式（居中版心 + 目录导航 + 内联 SVG Mermaid）。
    """
    base_dir = Path(base_dir)
    use_reader = bool(reader_mode) if reader_mode is not None else (output_dir is not None)
    ctx = _RenderContext(
        base_dir=base_dir,
        output_dir=output_dir,
        reader_mode=use_reader,
        mermaid_dir=mermaid_dir,
    )
    lines = md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    body_parts = _render_blocks(lines, ctx, collect_toc=True)
    body_html = "".join(body_parts)
    head = "<title>{0}</title>".format(_html.escape(title, quote=True)) if title else ""

    if use_reader:
        toc_html = _build_reader_toc(ctx.toc_entries)
        return (
            '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"/>'
            '<meta name="viewport" content="width=device-width, initial-scale=1"/>'
            "{head}<style>{css}</style></head>"
            '<body><main class="reader-main">{toc}{body}</main></body></html>'
        ).format(head=head, css=BROWSER_READER_CSS, toc=toc_html, body=body_html)

    return (
        '<html xmlns:o="urn:schemas-microsoft-com:office:office" '
        'xmlns:w="urn:schemas-microsoft-com:office:word" '
        'xmlns="http://www.w3.org/TR/REC-html40">'
        '<head>{head}<meta charset="utf-8"/>'
        "<style>{css}</style></head><body>{body}</body></html>"
    ).format(head=head, css=WORD_STYLE_CSS, body=body_html)


def markdown_word_summary(md_text: str) -> str:
    """导出前的一句话摘要（标题/表格行/代码块/图片），供界面回显体量。"""
    lines = md_text.splitlines()
    headings = sum(1 for line in lines if _HEADING_RE.match(line.strip()))
    table_rows = sum(1 for line in lines if "|" in line and not line.strip().startswith("```"))
    blocks = sum(1 for line in lines if _FENCE_RE.match(line)) // 2
    images = len(_IMAGE_RE.findall(md_text))
    return "标题 {0} 个、表格 {1} 行、代码块 {2} 个、图片 {3} 张".format(
        headings, table_rows, blocks, images
    )
