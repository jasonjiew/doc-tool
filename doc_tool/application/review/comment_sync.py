# -*- coding: utf-8 -*-
"""局域网网页评审批注收件箱、行号防漂移重定位与离线 JSON 回流。"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from doc_tool.application.content.writer import _resolve_inside, atomic_write
from doc_tool.application.review.review_store import ReviewComment, ReviewStore


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compute_text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class InboxComment:
    comment_id: str
    author: str
    text: str
    rel_path: str
    line_no: int = 1
    line_end: int = 1
    quote: str = ""
    content_hash: str = ""
    chapter_no: str = ""
    created_at: str = ""
    session_id: str = ""
    source: str = "lan_web"
    synced: bool = False


@dataclass(frozen=True)
class SyncResult:
    imported_count: int
    skipped_count: int
    relocated_count: int
    stale_count: int
    comments: List[ReviewComment]


def relocate_line_no(
    current_text: Optional[str],
    line_no: int,
    quote: str = "",
    content_hash: str = "",
) -> Tuple[int, bool, bool, str]:
    """在章节正文变更后尝试基于原文摘录重定位行号。

    返回 ``(resolved_line_no, relocated, association_changed, stale_reason)``。
    """
    orig_line = max(1, int(line_no or 1))
    if current_text is None:
        return orig_line, False, True, "目标章节文件不存在，请人工核对定位"

    current_hash = compute_text_sha256(current_text)
    if content_hash and current_hash == content_hash:
        return orig_line, False, False, ""

    lines = current_text.splitlines()
    if not lines:
        return 1, False, True, "目标章节正文已清空，请人工核对定位"

    needle = (quote or "").strip()
    if not needle:
        clamped = min(orig_line, len(lines))
        if content_hash and current_hash != content_hash:
            return clamped, False, True, "章节内容已变更且缺少原文摘录，请人工核对行号"
        return clamped, False, False, ""

    # 取首行非空片段（多行摘录时优先定位首行）
    needle_lines = [ln.strip() for ln in needle.splitlines() if ln.strip()]
    primary = needle_lines[0] if needle_lines else needle

    exact_hits: List[int] = []
    substr_hits: List[int] = []
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped == primary:
            exact_hits.append(idx)
        elif primary in stripped:
            substr_hits.append(idx)

    candidates = exact_hits + substr_hits
    if len(candidates) > 1:
        return min(orig_line, len(lines)), False, True, "摘录有多处匹配，请人工核对定位"
    if candidates:
        best = candidates[0]
        return best, (best != orig_line), False, ""

    clamped = min(orig_line, len(lines))
    return clamped, False, True, "对应原文已修改或删除，请人工核对定位"


class ReviewInbox:
    """线程安全的局域网网页评审批注收件箱（原子落盘）。"""

    def __init__(self, state_dir: Path, session_id: str) -> None:
        self.state_dir = Path(state_dir)
        self.session_id = str(session_id or "default")
        self.root = self.state_dir / "reviews" / "lan_inbox"
        self.inbox_file = self.root / f"{self.session_id}.json"
        self._lock = threading.Lock()

    def _read_unlocked(self) -> List[InboxComment]:
        valid = {f.name for f in fields(InboxComment)}
        try:
            payload = json.loads(self.inbox_file.read_text(encoding="utf-8"))
            raw_items = payload.get("comments", []) if isinstance(payload, dict) else []
        except (OSError, ValueError, TypeError):
            return []
        result: List[InboxComment] = []
        for item in raw_items:
            if isinstance(item, dict):
                filtered = {k: v for k, v in item.items() if k in valid}
                result.append(InboxComment(**filtered))
        return result

    def _save_unlocked(self, items: Sequence[InboxComment]) -> None:
        payload = {
            "session_id": self.session_id,
            "updated_at": _now(),
            "comments": [asdict(item) for item in items],
        }
        atomic_write(self.inbox_file, json.dumps(payload, ensure_ascii=False, indent=2))

    def list_comments(self, *, only_unsynced: bool = False) -> List[InboxComment]:
        with self._lock:
            items = self._read_unlocked()
            if only_unsynced:
                return [c for c in items if not c.synced]
            return items

    def unsynced_count(self) -> int:
        return len(self.list_comments(only_unsynced=True))

    def add_comment(
        self,
        *,
        author: str,
        text: str,
        rel_path: str,
        line_no: int = 1,
        line_end: Optional[int] = None,
        quote: str = "",
        content_hash: str = "",
        chapter_no: str = "",
        source: str = "lan_web",
        comment_id: str = "",
    ) -> InboxComment:
        author_s = str(author or "").strip()
        text_s = str(text or "").strip()
        rel_s = str(rel_path or "").strip().replace("\\", "/")
        if not author_s or not text_s:
            raise ValueError("评审人与批注内容不能为空。")
        start_ln = max(1, int(line_no or 1))
        end_ln = max(start_ln, int(line_end or start_ln))
        item = InboxComment(
            comment_id=str(comment_id or uuid.uuid4()),
            author=author_s,
            text=text_s,
            rel_path=rel_s,
            line_no=start_ln,
            line_end=end_ln,
            quote=str(quote or "").strip()[:500],
            content_hash=str(content_hash or "").strip(),
            chapter_no=str(chapter_no or "").strip(),
            created_at=_now(),
            session_id=self.session_id,
            source=str(source or "lan_web").strip(),
            synced=False,
        )
        with self._lock:
            items = self._read_unlocked()
            if any(c.comment_id == item.comment_id for c in items):
                return item
            items.append(item)
            self._save_unlocked(items)
        return item

    def mark_synced(self, comment_ids: Sequence[str]) -> int:
        target = set(comment_ids)
        if not target:
            return 0
        with self._lock:
            items = self._read_unlocked()
            changed = 0
            for item in items:
                if item.comment_id in target and not item.synced:
                    item.synced = True
                    changed += 1
            if changed:
                self._save_unlocked(items)
            return changed


def parse_offline_comments_json(raw_text: str) -> List[InboxComment]:
    """解析离线导出的网页批注 JSON 文件（兼容 ``{"comments": [...]}`` 与裸列表）。"""
    try:
        data = json.loads(raw_text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"离线批注 JSON 解析失败：{exc}") from exc

    if isinstance(data, dict):
        raw_list = data.get("comments")
        session_id = str(data.get("session_id") or "offline")
        if not isinstance(raw_list, list):
            raise ValueError("离线批注 JSON 缺少有效的 comments 列表。")
    elif isinstance(data, list):
        raw_list = data
        session_id = "offline"
    else:
        raise ValueError("离线批注 JSON 顶层结构必须为对象或数组。")

    parsed: List[InboxComment] = []
    for idx, entry in enumerate(raw_list):
        if not isinstance(entry, dict):
            raise ValueError(f"第 {idx + 1} 条批注格式无效（应为对象）。")
        author = str(entry.get("author") or "").strip()
        text = str(entry.get("text") or "").strip()
        if not author or not text:
            continue
        rel_path = str(entry.get("rel_path") or "").strip().replace("\\", "/")
        try:
            line_no = max(1, int(entry.get("line_no") or 1))
        except (TypeError, ValueError):
            line_no = 1
        try:
            line_end = max(line_no, int(entry.get("line_end") or line_no))
        except (TypeError, ValueError):
            line_end = line_no
        parsed.append(
            InboxComment(
                comment_id=str(entry.get("comment_id") or uuid.uuid4()),
                author=author,
                text=text,
                rel_path=rel_path,
                line_no=line_no,
                line_end=line_end,
                quote=str(entry.get("quote") or "").strip()[:500],
                content_hash=str(entry.get("content_hash") or "").strip(),
                chapter_no=str(entry.get("chapter_no") or "").strip(),
                created_at=str(entry.get("created_at") or _now()),
                session_id=str(entry.get("session_id") or session_id),
                source=str(entry.get("source") or "offline_json"),
                synced=False,
            )
        )
    return parsed


def sync_comments_to_store(
    inbox_comments: Sequence[InboxComment],
    store: ReviewStore,
    content_root: Path,
    *,
    text_loader: Optional[Callable[[str], Optional[str]]] = None,
) -> SyncResult:
    """将收件箱或离线 JSON 批注幂等同步至 ReviewStore，并执行行号防漂移重定位。"""
    content_root = Path(content_root)
    existing = store.comments()
    existing_ids = {c.comment_id for c in existing if c.comment_id}
    existing_sigs = {(c.author, c.text, c.chapter_no, c.rel_path) for c in existing}

    to_import: List[ReviewComment] = []
    skipped = 0
    relocated_count = 0
    stale_count = 0

    for item in inbox_comments:
        if not item.text.strip() or not item.author.strip():
            skipped += 1
            continue
        sig = (item.author, item.text, item.chapter_no, item.rel_path)
        if (item.comment_id and item.comment_id in existing_ids) or sig in existing_sigs:
            skipped += 1
            continue

        current_text: Optional[str] = None
        if text_loader is not None and item.rel_path:
            try:
                current_text = text_loader(item.rel_path)
            except Exception:
                current_text = None
        if current_text is None and item.rel_path:
            try:
                target = _resolve_inside(content_root, item.rel_path)
                if target.is_file():
                    current_text = target.read_text(encoding="utf-8-sig")
            except (OSError, ValueError):
                current_text = None

        resolved_line, relocated, assoc_changed, stale_reason = relocate_line_no(
            current_text,
            item.line_no,
            quote=item.quote,
            content_hash=item.content_hash,
        )
        if relocated:
            relocated_count += 1
        if assoc_changed:
            stale_count += 1

        changed_version = bool(item.content_hash and (
            current_text is None or item.content_hash != compute_text_sha256(current_text)))
        rc = ReviewComment(
            comment_id=item.comment_id or str(uuid.uuid4()),
            text=item.text.strip(),
            author=item.author.strip(),
            created_at=item.created_at or _now(),
            rel_path=item.rel_path,
            line_no=resolved_line,
            status="unresolved",
            association_changed=assoc_changed,
            seq=0,
            chapter_no=item.chapter_no,
            confirm_status="待复核" if changed_version else "未确认",
            content_hash=compute_text_sha256(current_text) if changed_version and current_text is not None else item.content_hash,
            lifecycle_status="待复核" if changed_version else "待修改",
            stale_reason=stale_reason,
            quote=item.quote,
            source=item.source or "lan_web",
            session_id=item.session_id,
        )
        to_import.append(rc)
        existing_ids.add(rc.comment_id)
        existing_sigs.add(sig)

    imported_count = store.import_comments(to_import)
    return SyncResult(
        imported_count=imported_count,
        skipped_count=skipped,
        relocated_count=relocated_count,
        stale_count=stale_count,
        comments=to_import,
    )
