# -*- coding: utf-8 -*-
"""主流程导出提效辅助服务：修订记录自动建议与追加、文件锁防冲突出稿、一键交付说明。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple

from doc_tool.application.content.writer import atomic_write

_VERSION_NUM_RE = re.compile(r"^(?P<prefix>[Vv]?)(?P<nums>\d+(?:\.\d+)*)(?P<suffix>.*)$")


def suggest_next_version(current_version: str) -> str:
    """基于当前版本号自动建议下一修订号（如 V1.2 -> V1.3、1.2.3 -> 1.2.4）。"""
    cur = str(current_version or "").strip()
    if not cur:
        return "V1.0"
    m = _VERSION_NUM_RE.match(cur)
    if not m:
        return cur + ".1"
    prefix = m.group("prefix")
    parts = [int(p) for p in m.group("nums").split(".")]
    parts[-1] += 1
    return f"{prefix}{'.'.join(str(p) for p in parts)}{m.group('suffix')}"


@dataclass(frozen=True)
class RevisionSuggestion:
    current_version: str
    suggested_version: str
    summary: str
    changed_count: int


def build_revision_suggestion(
    changed_chapters: Sequence[str],
    current_version: str = "",
) -> RevisionSuggestion:
    """根据本次改动章节列表生成建议版本号与修订摘要。"""
    cleaned = [Path(str(p)).stem for p in changed_chapters if str(p).strip()]
    next_ver = suggest_next_version(current_version)
    if not cleaned:
        summary = "常规内容修订与排版更新"
    elif len(cleaned) <= 3:
        summary = "更新 " + "、".join(cleaned)
    else:
        summary = f"更新 {'、'.join(cleaned[:3])} 等 {len(cleaned)} 个章节"
    return RevisionSuggestion(
        current_version=str(current_version or "").strip(),
        suggested_version=next_ver,
        summary=summary,
        changed_count=len(cleaned),
    )


def append_revision_record_row(
    revision_file: Path,
    *,
    version: str,
    summary: str,
    author: str = "",
    date_str: str = "",
) -> str:
    """向 `_revision_record.md` 末尾安全追加一行修订记录（原子写入）。"""
    path = Path(revision_file)
    ver = str(version or "").strip()
    desc = str(summary or "").strip().replace("|", "\\|").replace("\n", " ")
    if not ver or not desc:
        raise ValueError("版本号和修订说明不能为空。")
    who = str(author or "").strip().replace("|", "\\|")
    when = str(date_str or date.today().isoformat()).strip()

    if path.is_file():
        existing = path.read_text(encoding="utf-8")
        lines = existing.splitlines()
        # 检测现有表格列数（常见 4 列：版本|日期|作者|说明，或 3 列：版本|日期|说明）
        col_count = 4
        for ln in lines:
            s = ln.strip()
            if s.startswith("|") and s.endswith("|") and "---" not in s:
                col_count = max(3, len([c for c in s.strip("|").split("|")]))
                break
        if col_count == 3:
            new_row = f"| {ver} | {when} | {desc} |"
        elif col_count == 4:
            new_row = f"| {ver} | {when} | {who or '-'} | {desc} |"
        else:
            extra = " | ".join(["-"] * (col_count - 4))
            new_row = f"| {ver} | {when} | {who or '-'} | {desc} | {extra} |"
        content = existing.rstrip("\r\n") + "\n" + new_row + "\n"
    else:
        new_row = f"| {ver} | {when} | {who or '-'} | {desc} |"
        content = (
            "# 修订记录\n\n"
            "| 版本 | 日期 | 作者 | 修订说明 |\n"
            "| --- | --- | --- | --- |\n"
            + new_row
            + "\n"
        )
    atomic_write(path, content)
    return new_row


def _default_is_locked(path: Path) -> bool:
    """非破坏性检测目标文件是否被外部进程（如 Word）独占锁定。"""
    if not path.exists():
        return False
    try:
        with path.open("r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return True


def resolve_unlocked_output_path(
    target_path: Path,
    *,
    is_locked: Optional[Callable[[Path], bool]] = None,
    max_attempts: int = 50,
) -> Tuple[Path, bool]:
    """当目标输出文件被占用时，自动生成防冲突副本路径（如 `文档_V1.3_(2).docx`）。

    返回 ``(可用路径, 是否发生防冲突改名)``。
    """
    target = Path(target_path)
    probe = is_locked if is_locked is not None else _default_is_locked
    if not probe(target):
        return target, False

    stem = target.stem
    suffix = target.suffix
    parent = target.parent
    for idx in range(2, max_attempts + 2):
        candidate = parent / f"{stem}_({idx}){suffix}"
        if not candidate.exists() or not probe(candidate):
            return candidate, True
    raise RuntimeError(f"目标文件 {target.name} 及其防冲突副本均被占用，请先关闭已打开的 Word 文档。")


def format_delivery_note(
    *,
    project_name: str,
    version: str,
    changed_chapters: Sequence[str] = (),
    output_files: Sequence[str] = (),
    refreshed: bool = True,
) -> str:
    """生成可直接粘贴至交付邮件或工作群的出稿说明。"""
    title = str(project_name or "文档").strip()
    ver = str(version or "").strip()
    header = f"【文档交付】{title}" + (f" {ver}" if ver else "")
    lines = [header]
    if changed_chapters:
        ch_names = [Path(str(c)).stem for c in changed_chapters if str(c).strip()]
        preview = "、".join(ch_names[:5]) + (f" 等 {len(ch_names)} 章" if len(ch_names) > 5 else "")
        lines.append(f"- 本次变动：{preview}")
    status = "已完成 Word 目录与页码刷新" if refreshed else "可读交付稿（待本机 Word 刷新目录/页码）"
    lines.append(f"- 交付状态：{status}")
    if output_files:
        names = "、".join(Path(str(f)).name for f in output_files if str(f).strip())
        lines.append(f"- 交付产物：{names}")
    return "\n".join(lines)
