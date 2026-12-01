# -*- coding: utf-8 -*-
"""Word 导入样式映射记忆服务（按模板样式指纹持久化复用）。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Optional

from doc_tool.application.content.writer import atomic_write


def compute_style_fingerprint(style_names: Iterable[str]) -> str:
    """对模板样式名集合计算稳定 SHA-256 指纹（忽略顺序与空白）。"""
    normalized = sorted({str(s or "").strip() for s in style_names if str(s or "").strip()})
    raw = "\n".join(normalized).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


class StyleMappingMemory:
    """按模板样式指纹保存和召回用户的 Word 标题样式映射。"""

    def __init__(self, store_file: Path) -> None:
        self.store_file = Path(store_file)

    def _read_all(self) -> Dict[str, dict]:
        try:
            data = json.loads(self.store_file.read_text(encoding="utf-8"))
            entries = data.get("entries", {}) if isinstance(data, dict) else {}
            return entries if isinstance(entries, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _save_all(self, entries: Dict[str, dict]) -> None:
        payload = {"schema": 1, "entries": entries}
        atomic_write(self.store_file, json.dumps(payload, ensure_ascii=False, indent=2))

    def remember(
        self,
        style_names: Iterable[str],
        heading_map: Dict[str, int],
        *,
        template_hint: str = "",
    ) -> str:
        """保存一份样式映射并返回其指纹。"""
        fp = compute_style_fingerprint(style_names)
        clean_map = {
            str(k).strip(): int(v)
            for k, v in (heading_map or {}).items()
            if str(k).strip() and int(v) >= 1
        }
        if not clean_map:
            return fp
        entries = self._read_all()
        entries[fp] = {
            "heading_map": clean_map,
            "template_hint": str(template_hint or "").strip(),
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._save_all(entries)
        return fp

    def recall(self, style_names: Iterable[str]) -> Optional[Dict[str, int]]:
        """根据当前 Word 样式集合召回已记住的标题映射；未命中返回 None。"""
        fp = compute_style_fingerprint(style_names)
        entries = self._read_all()
        rec = entries.get(fp)
        if not isinstance(rec, dict):
            return None
        raw_map = rec.get("heading_map")
        if not isinstance(raw_map, dict) or not raw_map:
            return None
        return {str(k): int(v) for k, v in raw_map.items() if str(k).strip()}
