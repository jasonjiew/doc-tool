# -*- coding: utf-8 -*-
"""文档互转窗口用户偏好持久化（~/.doctool/convert_prefs.json）。

遵循与 ``template_fill.py`` 相同的用户配置目录规范，并支持通过环境变量
``DOC_TOOL_CONVERT_PREFS_PATH`` 或显式 ``prefs_path`` 参数注入隔离路径，
确保单元测试不会读写宿主用户的真实配置。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, Path]

ENV_CONVERT_PREFS_PATH = "DOC_TOOL_CONVERT_PREFS_PATH"

VALID_CONFLICT_POLICIES = ("rename", "overwrite", "error")
DEFAULT_WINDOW_WIDTH = 960
DEFAULT_WINDOW_HEIGHT = 680
MIN_WINDOW_WIDTH = 780
MIN_WINDOW_HEIGHT = 560


@dataclass
class ConvertPrefs:
    """文档互转窗口持久化偏好。"""

    output_dir: str = ""
    conflict_policy: str = "rename"
    target_format: str = "pdf"
    advanced_expanded: bool = False
    log_expanded: bool = False
    window_width: int = DEFAULT_WINDOW_WIDTH
    window_height: int = DEFAULT_WINDOW_HEIGHT


def prefs_file_path(prefs_path: Optional[PathLike] = None) -> Path:
    """解析偏好 JSON 文件路径：显式参数 > 环境变量 > 默认用户目录。"""
    if prefs_path is not None:
        return Path(prefs_path)
    env_override = os.environ.get(ENV_CONVERT_PREFS_PATH, "").strip()
    if env_override:
        return Path(env_override)
    from doc_tool.domain.branding import USER_CONFIG_DIR_NAME

    return Path.home() / f".{USER_CONFIG_DIR_NAME}" / "convert_prefs.json"


def _clamp_int(value: object, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def load_convert_prefs(prefs_path: Optional[PathLike] = None) -> ConvertPrefs:
    """读取用户偏好；文件不存在或损坏时安全回退默认值。"""
    path = prefs_file_path(prefs_path)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return ConvertPrefs()
    if not isinstance(data, dict):
        return ConvertPrefs()

    policy = str(data.get("conflict_policy") or "rename").strip().lower()
    if policy not in VALID_CONFLICT_POLICIES:
        policy = "rename"

    target_fmt = str(data.get("target_format") or "pdf").strip().lower() or "pdf"
    output_dir = str(data.get("output_dir") or "").strip()

    return ConvertPrefs(
        output_dir=output_dir,
        conflict_policy=policy,
        target_format=target_fmt,
        advanced_expanded=bool(data.get("advanced_expanded", False)),
        log_expanded=bool(data.get("log_expanded", False)),
        window_width=_clamp_int(
            data.get("window_width"), DEFAULT_WINDOW_WIDTH, MIN_WINDOW_WIDTH, 3840
        ),
        window_height=_clamp_int(
            data.get("window_height"), DEFAULT_WINDOW_HEIGHT, MIN_WINDOW_HEIGHT, 2160
        ),
    )


def save_convert_prefs(
    prefs: ConvertPrefs, prefs_path: Optional[PathLike] = None
) -> bool:
    """持久化用户偏好（尽力而为，写入失败返回 False 而不阻断关闭）。"""
    path = prefs_file_path(prefs_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(prefs)
        if payload.get("conflict_policy") not in VALID_CONFLICT_POLICIES:
            payload["conflict_policy"] = "rename"
        payload["window_width"] = _clamp_int(
            payload.get("window_width"), DEFAULT_WINDOW_WIDTH, MIN_WINDOW_WIDTH, 3840
        )
        payload["window_height"] = _clamp_int(
            payload.get("window_height"), DEFAULT_WINDOW_HEIGHT, MIN_WINDOW_HEIGHT, 2160
        )
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return True
    except OSError:
        return False
