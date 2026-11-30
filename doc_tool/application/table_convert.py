# -*- coding: utf-8 -*-
"""表格互转后端：XLSX/CSV 的读取与 →CSV/→XLSX/→HTML/PDF 输出。

P2 升级：
- ``TableSheet`` 记录可选合并单元格元数据（``merges``）：``XLSX → HTML / PDF`` 输出
  真实 ``rowspan``/``colspan`` 单元格，``XLSX → CSV`` 仍按左上角值展平填充；
- ``XLSX/CSV → PDF`` 自动检测工作表最大列数（>6 列自动附带横向标识，Word 导出切换 A4 横向）；
- ``CSV → XLSX`` 自动美化：首行表头加粗+浅灰底纹、冻结首行、按内容估算列宽（带上下限）；
- ``XLSX → HTML`` 落盘输出采用 ``BROWSER_READER_CSS`` 舒适阅读排版与横向滚动容器。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from doc_tool.domain.errors import TableConvertError


@dataclass
class TableSheet:
    """单个工作表的展平网格（全部为字符串）与可选合并区元数据。"""

    name: str
    rows: List[List[str]] = field(default_factory=list)
    # 0-based (row, col, rowspan, colspan)
    merges: List[Tuple[int, int, int, int]] = field(default_factory=list)


@dataclass
class TableBook:
    """一次表格读取的结果：一个或多个工作表 + 合并单元格计数。"""

    sheets: List[TableSheet] = field(default_factory=list)
    merged_cells: int = 0

    @property
    def total_rows(self) -> int:
        return sum(len(sheet.rows) for sheet in self.sheets)

    @property
    def max_cols(self) -> int:
        return max(
            (max((len(row) for row in sheet.rows), default=0) for sheet in self.sheets),
            default=0,
        )

    def summary(self) -> str:
        parts = [
            "「{0}」{1} 行".format(sheet.name, len(sheet.rows))
            for sheet in self.sheets
        ]
        text = "{0} 个工作表：{1}".format(len(self.sheets), "、".join(parts))
        if self.merged_cells:
            text += "；合并单元格 {0} 处已保留结构".format(self.merged_cells)
        return text


def _cell_text(value) -> str:
    """单元格值转显示文本：整数浮点去尾、None 转空串、日期转 ISO。"""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return str(value).strip()


def _read_xlsx(source: Path) -> TableBook:
    from openpyxl import load_workbook

    book = TableBook()
    try:
        workbook = load_workbook(str(source), data_only=True)
    except Exception as exc:
        raise TableConvertError(details={"source": source.name}) from exc
    try:
        for worksheet in workbook.worksheets:
            merged = 0
            merges: List[Tuple[int, int, int, int]] = []
            for range_obj in list(worksheet.merged_cells.ranges):
                r0 = range_obj.min_row - 1
                c0 = range_obj.min_col - 1
                rspan = range_obj.max_row - range_obj.min_row + 1
                cspan = range_obj.max_col - range_obj.min_col + 1
                merges.append((r0, c0, rspan, cspan))

                top_left = worksheet.cell(
                    range_obj.min_row, range_obj.min_col
                ).value
                worksheet.unmerge_cells(str(range_obj))
                merged += 1
                for row in range(range_obj.min_row, range_obj.max_row + 1):
                    for col in range(range_obj.min_col, range_obj.max_col + 1):
                        worksheet.cell(row, col).value = top_left
            rows = [
                [_cell_text(cell) for cell in row]
                for row in worksheet.iter_rows(values_only=True)
            ]
            while rows and not any(rows[-1]):
                rows.pop()
            if rows:
                valid_merges = [
                    m for m in merges if m[0] < len(rows)
                ]
                book.sheets.append(
                    TableSheet(name=worksheet.title, rows=rows, merges=valid_merges)
                )
            book.merged_cells += merged
    finally:
        workbook.close()
    if not book.sheets:
        raise TableConvertError(details={"source": source.name})
    return book


def _sniff_delimiter(sample_line: str) -> str:
    """按首行各候选分隔符的出现次数取最可能的（内网 CSV 常见逗号/制表符/分号）。"""
    counts = {symbol: sample_line.count(symbol) for symbol in (",", "\t", ";")}
    best = max(counts, key=lambda symbol: counts[symbol])
    return best if counts[best] > 0 else ","


def _read_csv(source: Path) -> TableBook:
    from doc_tool.application.text_convert import read_text_file

    text = read_text_file(source)
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    if not first_line:
        raise TableConvertError(details={"source": source.name})
    delimiter = _sniff_delimiter(first_line)
    rows = [
        [cell.strip() for cell in row]
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        if row
    ]
    while rows and not any(rows[-1]):
        rows.pop()
    while rows and not any(rows[0]):
        rows.pop(0)
    if not rows:
        raise TableConvertError(details={"source": source.name})
    return TableBook(sheets=[TableSheet(name=source.stem, rows=rows)])


def read_table_book(source: Path) -> TableBook:
    """按扩展名读取表格文件；不支持的扩展名与损坏文件都折算成 E6006。"""
    source = Path(source)
    suffix = source.suffix.lower()
    if suffix == ".xlsx":
        return _read_xlsx(source)
    if suffix == ".csv":
        return _read_csv(source)
    raise TableConvertError(details={"source": source.name})


def sheet_to_csv(sheet: TableSheet, target: Path) -> None:
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(str(target), "w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerows(sheet.rows)


def _display_width(text: str) -> int:
    """估算单元格显示宽度（中文/全角按 2 列计算）。"""
    w = 0
    for ch in text:
        w += 2 if ord(ch) > 0x7F else 1
    return w


def rows_to_xlsx(rows: List[List[str]], target: Path, sheet_name: str = "Sheet1") -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    worksheet = workbook.active
    safe_title = re.sub(r"[\\/:*?\[\]]", "_", str(sheet_name or "")).strip()
    worksheet.title = (safe_title or "Sheet1")[:31]

    header_font = Font(bold=True)
    header_fill = PatternFill(start_color="EEF2F7", end_color="EEF2F7", fill_type="solid")
    header_align = Alignment(vertical="center")
    col_widths: Dict[int, int] = {}

    for row_index, row in enumerate(rows, start=1):
        for column_index, value in enumerate(row, start=1):
            cell = worksheet.cell(row=row_index, column=column_index, value=value)
            # CSV 内容一律按文本写入，禁止 openpyxl 把 "=..." 推断成公式
            cell.data_type = "s"
            if row_index == 1:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_align
            line_max = max((_display_width(ln) for ln in str(value or "").splitlines()), default=0)
            col_widths[column_index] = max(col_widths.get(column_index, 0), line_max)

    if len(rows) > 1:
        worksheet.freeze_panes = "A2"

    for col_idx, width in col_widths.items():
        clamped = max(10, min(45, width + 3))
        worksheet.column_dimensions[get_column_letter(col_idx)].width = clamped

    workbook.save(str(target))


def _escape(text: str) -> str:
    import html

    return html.escape(text, quote=False)


def _render_sheet_table(sheet: TableSheet, *, for_browser: bool = False) -> str:
    if not sheet.rows:
        return "<p>（空工作表）</p>"

    merge_anchors: Dict[Tuple[int, int], Tuple[int, int]] = {}
    covered: set = set()
    for r0, c0, rspan, cspan in sheet.merges:
        merge_anchors[(r0, c0)] = (rspan, cspan)
        for rr in range(r0, r0 + rspan):
            for cc in range(c0, c0 + cspan):
                if (rr, cc) != (r0, c0):
                    covered.add((rr, cc))

    parts = ["<table>"]
    # 确定表头结束行（若首行存在跨行合并，则表头覆盖其跨行范围）
    header_rows_end = 1
    for c_idx in range(len(sheet.rows[0])):
        span = merge_anchors.get((0, c_idx))
        if span is not None:
            header_rows_end = max(header_rows_end, span[0])

    parts.append("<thead>")
    for r_idx in range(min(header_rows_end, len(sheet.rows))):
        parts.append("<tr>")
        for c_idx, cell in enumerate(sheet.rows[r_idx]):
            if (r_idx, c_idx) in covered:
                continue
            rspan, cspan = merge_anchors.get((r_idx, c_idx), (1, 1))
            attrs = ""
            if rspan > 1:
                attrs += f' rowspan="{rspan}"'
            if cspan > 1:
                attrs += f' colspan="{cspan}"'
            parts.append("<th{0}>{1}</th>".format(attrs, _escape(cell)))
        parts.append("</tr>")
    parts.append("</thead>")

    if len(sheet.rows) > header_rows_end:
        parts.append("<tbody>")
        for r_idx in range(header_rows_end, len(sheet.rows)):
            parts.append("<tr>")
            for c_idx, cell in enumerate(sheet.rows[r_idx]):
                if (r_idx, c_idx) in covered:
                    continue
                rspan, cspan = merge_anchors.get((r_idx, c_idx), (1, 1))
                attrs = ""
                if rspan > 1:
                    attrs += f' rowspan="{rspan}"'
                if cspan > 1:
                    attrs += f' colspan="{cspan}"'
                parts.append("<td{0}>{1}</td>".format(attrs, _escape(cell)))
            parts.append("</tr>")
        parts.append("</tbody>")

    parts.append("</table>")
    html_tbl = "".join(parts)
    if for_browser:
        return '<div class="table-wrap">{0}</div>'.format(html_tbl)
    return html_tbl


def book_to_word_html(book: TableBook, title: str = "", *, for_browser: bool = False) -> str:
    """把工作簿渲染成完整 HTML（支持合并单元格 rowspan/colspan 与宽表横向 PDF 标记）。"""
    import html

    from doc_tool.application.markdown_word import BROWSER_READER_CSS, WORD_STYLE_CSS

    blocks: List[str] = []
    for sheet in book.sheets:
        blocks.append("<h1>{0}</h1>".format(_escape(sheet.name)))
        blocks.append(_render_sheet_table(sheet, for_browser=for_browser))

    head = "<title>{0}</title>".format(html.escape(title, quote=True)) if title else ""
    body_html = "".join(blocks)
    if for_browser:
        return (
            '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"/>'
            '<meta name="viewport" content="width=device-width, initial-scale=1"/>'
            "{head}<style>{css}</style></head>"
            '<body><main class="reader-main">{body}</main></body></html>'
        ).format(head=head, css=BROWSER_READER_CSS, body=body_html)

    landscape = book.max_cols > 6
    meta_tag = '<meta name="doc-tool-landscape" content="1"/>' if landscape else ""
    extra_css = (
        "\n@page { size: 29.7cm 21.0cm; margin: 1.8cm; }"
        if landscape
        else ""
    )
    return (
        '<html xmlns:o="urn:schemas-microsoft-com:office:office" '
        'xmlns:w="urn:schemas-microsoft-com:office:word" '
        'xmlns="http://www.w3.org/TR/REC-html40">'
        '<head>{head}{meta}<meta charset="utf-8"/>'
        "<style>{css}{extra}</style></head><body>{body}</body></html>"
    ).format(head=head, meta=meta_tag, css=WORD_STYLE_CSS, extra=extra_css, body=body_html)


def write_book_csv(book: TableBook, target: Path) -> str:
    """XLSX→CSV：只导第一个工作表（CSV 没有多表概念），返回产物说明。"""
    sheet = book.sheets[0]
    sheet_to_csv(sheet, target)
    detail = "工作表「{0}」{1} 行已导出".format(sheet.name, len(sheet.rows))
    if len(book.sheets) > 1:
        detail += "；其余 {0} 个工作表未导出（CSV 为单表格式）".format(len(book.sheets) - 1)
    return detail


def write_rows_xlsx(rows: List[List[str]], target: Path, sheet_name: str) -> str:
    rows_to_xlsx(rows, target, sheet_name)
    return "{0} 行 × {1} 列已写入工作表「{2}」".format(
        len(rows), max(len(row) for row in rows), sheet_name
    )
