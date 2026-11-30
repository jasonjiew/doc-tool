# -*- coding: utf-8 -*-
"""Word(.docx) → 单文件 Markdown + assets 目录。

P2 升级：
- 复杂表格（含合并单元格、嵌套结构等）从 OOXML 解析为**可直接渲染的标准 HTML ``<table>``**
  （带 ``rowspan``/``colspan``）直接嵌入 Markdown 正文（保留可选 ``keep_complex_table_xml`` 兼容参数）；
- 图片链接路径统一进行空格/括号等字符的 URL 安全编码，确保主流 Markdown 编辑器正常出图；
- 丢弃只对工作台构建有意义的注记（``<!-- P: -->``、``<!-- TBL: -->``、``<EMPTY_PAR/>``）。
"""

from __future__ import annotations

import html as _html
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote as _url_quote

_CHAPTER_SIZE_SUFFIX_RE = re.compile(r"\s+=[\dxX]+\s*$")
_CHAPTER_IMG_HEAD_RE = re.compile(r"!\[[^\]]*\]\(images/")


def _rewrite_chapter_images(line: str, assets_name: str) -> str:
    """改写 Markdown 图片链接并安全 URL 编码（支持文件名中含空格及成对括号）。"""
    out: List[str] = []
    pos = 0
    while pos < len(line):
        m = _CHAPTER_IMG_HEAD_RE.search(line, pos)
        if not m:
            out.append(line[pos:])
            break
        out.append(line[pos : m.start()])
        open_paren = m.end() - len("images/") - 1
        prefix_label = line[m.start() : open_paren + 1]
        idx = m.end()
        depth = 1
        while idx < len(line) and depth > 0:
            ch = line[idx]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            idx += 1
        if depth != 0:
            out.append(line[m.start() :])
            break
        raw_target = line[m.end() : idx]
        clean_target = _CHAPTER_SIZE_SUFFIX_RE.sub("", raw_target).strip()
        encoded = _encode_rel_url(f"{assets_name}/images/{clean_target}")
        out.append(f"{prefix_label}{encoded})")
        pos = idx + 1
    return "".join(out)
_COMPLEX_TABLE_RE = re.compile(r"^<!--\s*TABLE:(\d+)(?::([\w.\-]+))?\s*-->\s*$")
_BUILD_NOTE_RE = re.compile(r"^\s*<!--\s*(?:P|TBL):.*-->\s*$")
_EMPTY_PAR_RE = re.compile(r"^\s*<EMPTY_PAR/>\s*$")
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass
class MarkdownExportOutcome:
    """一次 Word→Markdown 的结果。"""

    ok: bool
    reason: str
    detail: str = ""
    error_code: Optional[str] = None
    chapters: int = 0
    images: int = 0
    tables: int = 0
    complex_tables: int = 0
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "detail": self.detail,
            "errorCode": self.error_code,
            "chapters": self.chapters,
            "images": self.images,
            "tables": self.tables,
            "complexTables": self.complex_tables,
            "elapsedSeconds": round(self.elapsed_seconds, 2),
        }


def _ooxml_table_to_html(xml_path: Path) -> Optional[str]:
    """将导出的 OOXML 复杂表格文件解析为带 rowspan/colspan 的标准 HTML <table>。"""
    try:
        from lxml import etree

        root = etree.fromstring(xml_path.read_bytes())
    except Exception:
        return None

    trs = root.findall(f"./{_W_NS}tr")
    if not trs:
        return None

    # 解析每一行单元格的文本、colspan (gridSpan) 与 vMerge 状态
    grid_rows: List[Tuple[bool, List[dict]]] = []
    for r_idx, tr in enumerate(trs):
        tr_pr = tr.find(f"{_W_NS}trPr")
        is_header = (r_idx == 0) or (tr_pr is not None and tr_pr.find(f"{_W_NS}tblHeader") is not None)
        row_cells: List[dict] = []
        col_cursor = 0
        for tc in tr.findall(f"{_W_NS}tc"):
            tc_pr = tc.find(f"{_W_NS}tcPr")
            colspan = 1
            vmerge: Optional[str] = None
            if tc_pr is not None:
                gs = tc_pr.find(f"{_W_NS}gridSpan")
                if gs is not None:
                    try:
                        colspan = max(1, int(gs.get(f"{_W_NS}val") or "1"))
                    except ValueError:
                        colspan = 1
                vm = tc_pr.find(f"{_W_NS}vMerge")
                if vm is not None:
                    val = vm.get(f"{_W_NS}val")
                    vmerge = "restart" if val == "restart" else "continue"

            # 抽取单元格内全部段落文本（包含嵌套表摘要）
            para_texts: List[str] = []
            for p in tc.iter(f"{_W_NS}p"):
                txt = "".join(t.text or "" for t in p.iter(f"{_W_NS}t")).strip()
                if txt:
                    para_texts.append(_html.escape(txt, quote=False))
            cell_html = "<br/>".join(para_texts)

            row_cells.append({
                "col": col_cursor,
                "colspan": colspan,
                "rowspan": 1,
                "vmerge": vmerge,
                "html": cell_html,
                "skip": False,
            })
            col_cursor += colspan
        grid_rows.append((is_header, row_cells))

    # 纵向合并归并：把 continue 单元格合并进上方最近的 restart/起始单元格
    active_anchors: Dict[int, dict] = {}
    for _is_hdr, row_cells in grid_rows:
        for cell in row_cells:
            c = cell["col"]
            if cell["vmerge"] == "continue" and c in active_anchors:
                active_anchors[c]["rowspan"] += 1
                cell["skip"] = True
            else:
                for cc in range(c, c + cell["colspan"]):
                    active_anchors[cc] = cell

    header_end = 0
    while header_end < len(grid_rows) and grid_rows[header_end][0]:
        header_end += 1
    crosses_thead = any(
        r_idx < header_end and not cell["skip"] and r_idx + cell["rowspan"] > header_end
        for r_idx, (_hdr, row_cells) in enumerate(grid_rows)
        for cell in row_cells
    )

    parts: List[str] = ["<table>"]
    thead_open = False
    tbody_open = False
    for r_idx, (is_header, row_cells) in enumerate(grid_rows):
        in_thead = (not crosses_thead) and (r_idx < header_end)
        if in_thead:
            if not thead_open:
                parts.append("<thead>")
                thead_open = True
        else:
            if thead_open:
                parts.append("</thead>")
                thead_open = False
            if not tbody_open:
                parts.append("<tbody>")
                tbody_open = True

        tag = "th" if (in_thead or (crosses_thead and is_header and r_idx == 0)) else "td"
        parts.append("<tr>")
        for cell in row_cells:
            if cell["skip"]:
                continue
            attrs = ""
            if cell["colspan"] > 1:
                attrs += f' colspan="{cell["colspan"]}"'
            if cell["rowspan"] > 1:
                attrs += f' rowspan="{cell["rowspan"]}"'
            parts.append(f"<{tag}{attrs}>{cell['html']}</{tag}>")
        parts.append("</tr>")

    if thead_open:
        parts.append("</thead>")
    if tbody_open:
        parts.append("</tbody>")
    parts.append("</table>")
    return "".join(parts)


_REL_URL_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~/"
)


def _encode_rel_url(path_fragment: str) -> str:
    """对图片/资源相对路径中的 ASCII 特殊字符（空格、括号等）做 URL 编码，保留中文与斜杠。"""
    normalized = path_fragment.replace("\\", "/")
    out: List[str] = []
    for ch in normalized:
        if ord(ch) >= 128 or ch in _REL_URL_UNRESERVED:
            out.append(ch)
        else:
            out.append(_url_quote(ch, safe=""))
    return "".join(out)


def _rewrite_line(
    line: str,
    assets_name: str,
    tables_dir: Optional[Path] = None,
) -> List[str]:
    """把一行提取结果改写为面向读者的 Markdown 行；返回要写出的行列表。"""
    if _BUILD_NOTE_RE.match(line) or _EMPTY_PAR_RE.match(line):
        return []
    complex_match = _COMPLEX_TABLE_RE.match(line)
    if complex_match:
        index, resource = complex_match.group(1), complex_match.group(2)
        if resource and tables_dir is not None:
            xml_path = tables_dir / resource
            if xml_path.is_file():
                html_table = _ooxml_table_to_html(xml_path)
                if html_table:
                    return ["", html_table, ""]
        if resource:
            encoded = _encode_rel_url(f"{assets_name}/tables/{resource}")
            return [
                "> ⚠ 第 {0} 个表格是复杂表格（合并单元格、嵌套等），Markdown 无法表达，"
                "已原样导出为 [{1}]({2})".format(index, resource, encoded)
            ]
        return ["> ⚠ 第 {0} 个表格无法用 Markdown 表示，未导出".format(index)]
    return [_rewrite_chapter_images(line, assets_name)]


def _merge_chapters(
    content_dir: Path,
    chapters: List[dict],
    assets_name: str,
    tables_dir: Optional[Path] = None,
) -> List[str]:
    lines: List[str] = []
    for chapter in chapters:
        path = content_dir / chapter["file"]
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in text:
            lines.extend(_rewrite_line(line, assets_name, tables_dir=tables_dir))
        lines.append("")
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def docx_to_markdown(
    source: Path,
    target: Path,
    assets_dir: Optional[Path] = None,
    *,
    keep_complex_table_xml: bool = True,
) -> MarkdownExportOutcome:
    """把 ``source``(.docx) 转成单文件 ``target``(.md) + 同级 assets 目录。

    复杂表格会自动转换为标准 HTML ``<table>``（含 ``rowspan``/``colspan``）直接嵌入正文；
    ``keep_complex_table_xml=True`` 时同时保留 ``assets/tables/*.xml`` 兼容资产。
    """
    from time import monotonic

    from doc_tool.domain.errors import MissingHeading1Error, WordConvertError

    source = Path(source)
    target = Path(target)
    started = monotonic()
    assets = Path(assets_dir) if assets_dir else target.parent / (target.stem + "_assets")
    assets_name = assets.name

    from doc_tool.adapters.importer import extract_content

    with tempfile.TemporaryDirectory(prefix="doc-tool-md-") as staging:
        stage = Path(staging)
        content_dir = stage / "proj" / "content" / "general"
        content_dir.mkdir(parents=True, exist_ok=True)
        images_dir = stage / "images"
        tables_dir = stage / "tables"
        images_dir.mkdir(parents=True, exist_ok=True)
        tables_dir.mkdir(parents=True, exist_ok=True)
        try:
            result = extract_content(
                source, content_dir, images_dir, tables_dir, "general",
                allow_missing_headings=True,
                retain_pre_title_body=True,
                pre_title_title="前言",
                emit_complex_table_proxy=False,
            )
        except ValueError as exc:
            text = str(exc)
            if "Heading 1" in text:
                return MarkdownExportOutcome(
                    ok=False, reason="no_headings", error_code=MissingHeading1Error.code,
                    detail=MissingHeading1Error().user_message + " " + text,
                    elapsed_seconds=monotonic() - started,
                )
            return MarkdownExportOutcome(
                ok=False, reason="markdown_failed", error_code=WordConvertError.code,
                detail=text[:300], elapsed_seconds=monotonic() - started,
            )
        except Exception as exc:
            return MarkdownExportOutcome(
                ok=False, reason="markdown_failed", error_code=WordConvertError.code,
                detail=repr(exc)[:300], elapsed_seconds=monotonic() - started,
            )

        lines = _merge_chapters(
            content_dir, result.chapters, assets_name, tables_dir=tables_dir
        )
        if not lines:
            return MarkdownExportOutcome(
                ok=False, reason="markdown_failed", error_code=WordConvertError.code,
                detail="提取结果为空：源文档没有可导出的正文章节。",
                elapsed_seconds=monotonic() - started,
            )
        for managed in ("images", "tables"):
            managed_dir = assets / managed
            if managed_dir.is_dir():
                shutil.rmtree(managed_dir, ignore_errors=True)
        copied_images = _mirror_dir(images_dir, assets / "images")
        complex_count = sum(1 for p in tables_dir.rglob("*") if p.is_file())
        if keep_complex_table_xml:
            _mirror_dir(tables_dir, assets / "tables")

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_target = target.with_name(target.name + ".tmp")
        try:
            with open(str(tmp_target), "w", encoding="utf-8", newline="\n") as handle:
                handle.write("\n".join(lines) + "\n")
            try:
                os.replace(str(tmp_target), str(target))
            except OSError:
                shutil.move(str(tmp_target), str(target))
        except OSError:
            try:
                tmp_target.unlink()
            except OSError:
                pass
            raise

    detail = "{0} 章、图片 {1} 张、表格 {2} 个".format(
        result.chapter_count, copied_images, result.simple_table_count + complex_count
    )
    if complex_count:
        detail += "，其中 {0} 个复杂表格已转换为内嵌 HTML 表格".format(complex_count)
    return MarkdownExportOutcome(
        ok=True,
        reason="ok",
        detail=detail,
        chapters=result.chapter_count,
        images=copied_images,
        tables=result.table_count,
        complex_tables=complex_count,
        elapsed_seconds=monotonic() - started,
    )


def _mirror_dir(src: Path, dst: Path) -> int:
    """把暂存目录里的资源拷到目标 assets 子目录，返回拷贝数量。"""
    if not src.is_dir():
        return 0
    files = [path for path in sorted(src.rglob("*")) if path.is_file()]
    if not files:
        return 0
    dst.mkdir(parents=True, exist_ok=True)
    for path in files:
        shutil.copy(str(path), str(dst / path.name))
    return len(files)
