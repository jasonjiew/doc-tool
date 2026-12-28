"""桌面和局域网共用的只读审查快照。旧文仅供本地展示。"""
from __future__ import annotations

import difflib
import hashlib
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from doc_tool.domain.content_index import path_natural_sort_key
from doc_tool.domain.blocks import parse_pipe_table
from .changes import compute_word_diff_spans
from .index import ContentIndexService
from .snapshot import ContentSnapshot
from .vcs_changes import ChangeDetectionService, git_review_texts, UNTRACKED_PROJECT_NOTICE


@dataclass(frozen=True)
class Change:
    path: str
    line: int
    end: int
    kind: str
    old: str = ''
    # Unicode 码点，相对可见段落或单元格，-1 表示整段。
    spans: tuple = ()
    after: bool = False
    old_part: str = ""

    def public(self):
        return dict(path=self.path, line=self.line, end=self.end, kind=self.kind,
                    spans=self.spans)


@dataclass(frozen=True)
class Review:
    texts: Mapping[str, str]
    source: str
    revision: str = ''
    changes: tuple[Change, ...] = ()
    styles: tuple[str, ...] = ()
    unavailable: tuple[str, ...] = ()
    drafts: tuple[str, ...] = ()
    error: str = ''

    @property
    def summary(self):
        if self.error:
            return '暂无法比较 · ' + self.error + (' · 含未保存内容' if self.drafts else '')
        parts = [self.source]
        if self.changes:
            parts.append(f'{len(self.changes)} 处改动')
        if self.styles:
            parts.append(f'{len(self.styles)} 章排版变化')
        if self.unavailable:
            parts.append(f'{len(self.unavailable)} 章暂无法比较')
        if len(parts) == 1:
            parts.append('未发现改动')
        if self.drafts:
            parts.append('含未保存内容')
        return ' · '.join(parts)

    def public(self):
        locatable = [c.public() for c in self.changes if c.path in self.texts and c.kind != '删除']
        return dict(summary=self.summary, positions=locatable, deleted=len(self.changes)-len(locatable),
                    drafts=bool(self.drafts), unavailable=len(self.unavailable))


def capture_review(project, root, state, buffers, mode='vcs', trusted=True):
    root = Path(root).resolve()
    texts = {}
    if not root.is_dir():
        return Review(MappingProxyType(texts), '', error='正文目录不可读')
    unavailable = set()
    for rel, path in ContentIndexService(root).discover_files():
        try:
            path.resolve().relative_to(root)
            texts[rel] = buffers[rel] if rel in buffers else path.read_text(encoding='utf-8-sig')
        except (OSError, ValueError):
            unavailable.add(rel)
    for rel, text in buffers.items():
        if (rel in texts or (not Path(rel).is_absolute() and '..' not in Path(rel).parts
                            and (root / rel).resolve().is_relative_to(root)
                            and Path(rel).suffix.lower() in ('.md', '.markdown')
                            and not any(p.startswith('.') or p in ('output', 'logs', 'node_modules')
                                        for p in Path(rel).parts[:-1]))):
            texts[rel] = text
    texts = MappingProxyType(texts)
    drafts = tuple(p for p in buffers if p in texts)
    vcs = ChangeDetectionService(Path(project), root)
    chapters = []
    try:
        report = vcs.detect() if mode != 'local' else None
        if report and report.error and report.error != UNTRACKED_PROJECT_NOTICE:
            return Review(texts, '', drafts=drafts, error='版本检测失败')
        if report and report.source in ('git', 'svn'):
            chapters = vcs.chapters(report, list(texts))
            if report.source == 'svn':
                paths = {c.path for c in chapters if c.path in texts} | set(buffers)
                return Review(texts, 'SVN · 暂无原文对照', changes=tuple(
                    Change(p, 1, 1, '章节有改动') for p in texts if p in paths),
                    unavailable=tuple(unavailable | {c.path for c in chapters if c.path not in texts}), drafts=drafts)
            source = '与上次提交相比'
            revision, old = git_review_texts(Path(report.repository_root), root)
        else:
            snapshot = ContentSnapshot(state)
            snapshot.load()
            if not trusted or not snapshot.has_baseline:
                return Review(texts, '', drafts=drafts, error='缺少已有基线')
            source = '与本地基线相比'
            revision = hashlib.sha256(snapshot.file.read_bytes()).hexdigest()
            old = {}
            for rel in snapshot.entries:
                try:
                    old[rel] = snapshot.verified_content(rel)
                except (OSError, ValueError):
                    unavailable.add(rel)
    except (OSError, ValueError, subprocess.SubprocessError):
        return Review(texts, '', drafts=drafts, error='无法读取比较版本')
    unavailable.update(p for p, text in old.items() if text is None)
    changes, styles = [], []
    added, removed = texts.keys() - old.keys(), old.keys() - texts.keys()
    moves = {}
    for chapter in chapters:
        if chapter.old_path and chapter.path in added:
            prev = (Path(report.repository_root) / chapter.old_path).resolve()
            if prev.is_relative_to(root) and prev.relative_to(root).as_posix() in removed:
                moves[chapter.path] = prev.relative_to(root).as_posix()
        if chapter.is_asset and chapter.path in texts:
            changes.append(Change(chapter.path, 1, 1, '资源变化'))
    for path in added - moves.keys() - unavailable:
        matches = [p for p in removed - unavailable if old[p] == texts[path]]
        if len(matches) == 1 and sum(texts[p] == texts[path] for p in added) == 1:
            moves[path] = matches[0]
    for path in (texts.keys() | old.keys()) - unavailable - set(moves.values()):
        if path in moves:
            changes.append(Change(path, 1, 1, '章节移动', moves[path]))
        elif path in added:
            changes.append(Change(path, 1, max(1, len(texts[path].splitlines())), '新增章节'))
            continue
        elif path in removed:
            changes.append(Change(path, 0, 0, '删除', old[path]))
            continue
        before = old[moves.get(path, path)]
        if before != texts[path]:
            items, style = compare_blocks(path, before, texts[path])
            changes.extend(items)
            if style:
                styles.append(path)
    changes.sort(key=lambda c: (path_natural_sort_key(c.path), c.line))
    return Review(texts, source, revision, tuple(changes), tuple(styles), tuple(sorted(unavailable)), drafts)


_COMMENT = re.compile(r'(?<!\\)<!--.*?-->')
_STYLE = re.compile(r'<!--\s*(?:P|TBL):|<EMPTY_PAR/>')
_FENCE = re.compile(r'^(`{3,}|~{3,})')


def _visible(text):
    text = re.sub(r'^\s*(?:#{1,6}|[-*+] |\d+\.)\s*', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'(\*\*|__|~~|`)(.+?)\1', r'\2', text)
    return re.sub(r'<br\s*/?>', '\n', text, flags=re.I).strip()


def _strip_comments_outside_code(line):
    spans = []

    def _hold(match):
        spans.append(match.group(0))
        return f'\x00CODE_{len(spans) - 1}\x00'

    protected = re.sub(r'(`+)(.+?)\1', _hold, line)
    found = _COMMENT.findall(protected)
    cleaned = _COMMENT.sub('', protected)
    for idx, raw in enumerate(spans):
        cleaned = cleaned.replace(f'\x00CODE_{idx}\x00', raw)
    return found, cleaned.strip()


def _blocks(text):
    blocks, links, styles = [], [], []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        start = index + 1
        raw_line = lines[index]
        line = raw_line.strip()
        index += 1
        if not line:
            continue
        if raw_line.startswith(('    ', '\t')):
            blocks.append((start, index, '代码变化', raw_line))
            continue
        fence = _FENCE.match(line)
        if fence:
            while index < len(lines):
                index += 1
                if lines[index-1].strip().startswith(fence.group()):
                    break
            blocks.append((start, index, '资源变化' if 'mermaid' in line else '代码变化',
                           '\n'.join(lines[start-1:index])))
            continue
        if line.startswith('|'):
            while index < len(lines) and lines[index].strip().startswith('|'):
                index += 1
            line = '\n'.join(lines[start-1:index])
        found, line = _strip_comments_outside_code(line)
        for marker in found:
            (styles if _STYLE.match(marker) else links).append((start, marker))
        if line == '<EMPTY_PAR/>':
            styles.append((start, line))
        elif line:
            kind = '表格' if line.startswith('|') else '资源变化' if '![' in line else '改写'
            if (kind == '改写' and blocks and blocks[-1][1] == start - 1 and blocks[-1][2] == kind
                    and not re.match(r'^(?:#|[-+*>] |\d+\. )', line)
                    and not blocks[-1][3].startswith('#')):
                start, _, _, prev = blocks.pop()
                line = prev + '\n' + line
            blocks.append((start, index, kind, line))
    return blocks, links, [s for _, s in styles]


def _spans(before, current, column=-1):
    old, new = _visible(before), _visible(current)
    if max(len(old), len(new)) > 8000:
        return ()
    _, ranges = compute_word_diff_spans(old, new)
    result = []
    for span in ranges:
        start, end = span.start, span.end
        if span.tag == 'replace' and new[start:end].isdigit():
            while start and new[start-1].isdigit():
                start -= 1
            while end < len(new) and new[end].isdigit():
                end += 1
        value = (column, start, end, new[start:end])
        if not result or result[-1] != value:
            result.append(value)
    return tuple(result)


def _replaced_text(old, new, spans):
    if len(spans) != 1:
        return ''
    _, start, end, _ = spans[0]
    tail = len(new) - end
    if old[:start] != new[:start] or (tail and old[-tail:] != new[end:]):
        return ''
    return old[start:len(old)-tail]


def _table(path, before, current):
    start, end, _, text = current
    a, b = (parse_pipe_table(block[3].splitlines()) for block in (before, current))
    fallback = [Change(path, start, end, '表格变化 · 未精确定位', before[3])]
    if not a or not b or a[0] != b[0] or len(set(b[0])) != len(b[0]):
        return fallback
    col = next((i for i, h in enumerate(b[0]) if re.search('编号|标识|ID', h, re.I)), 0)
    if any(len(row) != len(b[0]) or not row[col] for row in a + b):
        return fallback
    left, right = ({r[col]: r for r in rows[1:]} for rows in (a,b))
    repeated = len(left) != len(a)-1 or len(right) != len(b)-1
    if repeated:
        # 分组表常含重复标签。仅在键序列不变且改动行的键唯一时逐行定位。
        keys = [row[col] for row in b[1:]]
        if keys != [row[col] for row in a[1:]]:
            return fallback
        counts = Counter(keys)
        if any(x != y and counts[y[col]] > 1 for x, y in zip(a[1:], b[1:])):
            return fallback
    elif [k for k in left if k in right] != [k for k in right if k in left]:
        return fallback
    changes = []
    for offset, row in enumerate(b[1:]):
        line = start + 2 + offset
        prev = a[offset + 1] if repeated else left.get(row[col])
        if prev == row:
            continue
        spans = tuple(span for i, cell in enumerate(row) if prev and prev[i] != cell
                      for span in _spans(prev[i], cell, i))
        removed = ''
        if len(spans) == 1 and prev and sum(x != y for x, y in zip(prev, row)) == 1:
            col_index = spans[0][0]
            removed = _replaced_text(_visible(prev[col_index]), _visible(row[col_index]), spans)
        changes.append(Change(path, line, line, '表格行改写' if prev else '新增行',
                              ' | '.join(prev or []), spans, old_part=removed))
    for key in left.keys() - right.keys():
        changes.append(Change(path, start, end, '删除', ' | '.join(left[key]), after=True))
    return changes or fallback


def compare_blocks(path, before, current):
    a, old_links, old_styles = _blocks(before)
    b, links, styles = _blocks(current)
    changes = []
    if [v for _,v in links] != [v for _,v in old_links]:
        index = next((i for i, (a1, b1) in enumerate(zip(old_links, links)) if a1[1] != b1[1]),
                     min(len(old_links), len(links)))
        line = (links if index < len(links) else old_links)[index][0]
        line = next((block[0] for block in b if block[1] >= line), b[-1][0] if b else 1)
        changes.append(Change(path, line, line, '追踪或表格关联变化'))
    match = difflib.SequenceMatcher(None, [x[2:] for x in a], [x[2:] for x in b], autojunk=False)
    for tag, i, j, k, l in match.get_opcodes():
        if tag == 'equal':
            continue
        for n in range(max(j-i, l-k)):
            old = a[i+n] if i+n < j else None
            if k+n >= l:
                anchor = b[l][0] if l < len(b) else b[-1][0] if b else 1
                changes.append(Change(path, anchor, anchor, '删除', old[3], after=l == len(b)))
                continue
            block = b[k+n]
            start, end, kind, text = block
            if not old:
                changes.append(Change(path, start, end, '新增表格' if kind == '表格' else '新增'))
            elif kind == old[2] == '表格':
                changes.extend(_table(path, old, block))
            elif kind == old[2] == '改写':
                spans = _spans(old[3], text)
                previous = _visible(old[3])
                if spans and _visible(text).startswith(previous):
                    previous, kind = '', '新增'
                removed = _replaced_text(previous, _visible(text), spans)
                changes.append(Change(path, start, end, kind, previous, spans, old_part=removed))
            else:
                changes.append(Change(path, start, end, kind, old[3]))
    return changes, old_styles != styles or (not changes and before != current)
