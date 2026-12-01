# -*- coding: utf-8 -*-
"""文档互转工作窗：Word / PDF / Markdown / 表格 / HTML / TXT / RTF / ODT 批量互转。

P0/P1 架构：
- 非模态独立工具窗（``Qt.WindowType.Window``），不阻塞主窗口写作与浏览；
- 统一经 ``TaskRunner`` 带 ``run_id`` 事件队列消费 ``file_started`` / ``file_stage`` / ``file_done``；
- 四层清爽工作区与渐进式披露：空态大气拖放画布 + 本机 Word 状态胶囊，工作态
  「工具栏 → 摘要筛选与 Delegate 富行卡片表格 → 可折叠底模/高级区与输出/冲突条 →
  可折叠诊断抽屉与底栏」；
- 同名冲突三态策略（默认「自动递增改名」）、配置持久化与跨模块快捷衔接。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from PySide6.QtCore import QEvent, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QDragMoveEvent,
    QFont,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStyledItemDelegate,
    QStyle,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from doc_tool.application.convert import (
    CONFLICT_ERROR,
    CONFLICT_OVERWRITE,
    CONFLICT_RENAME,
    ConversionRecord,
    DIRECTION_BY_KIND,
    KIND_LABELS,
    MARKDOWN_SUFFIXES,
    SUPPORTED_SUFFIXES,
    TARGET_DOCX,
    TARGET_FORMATS,
    TARGET_LABELS,
    TARGET_PDF,
    WORD_MODE_BY_KIND,
    available_targets_for,
    convert_paths,
    default_target_for,
    default_timeout_for,
    detect_kind,
    direction_requires_word,
    error_resolution_guide,
    expand_sources,
    format_file_size,
    inspect_source_signature,
    parse_page_range,
    resolve_unique_target,
    target_for,
)
from doc_tool.application.convert_prefs import (
    ConvertPrefs,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    load_convert_prefs,
    save_convert_prefs,
)
from doc_tool.application.template_fill import (
    TemplateStyles,
    parse_template_styles,
)
from doc_tool.domain.errors import (
    PageRangeError,
    TextEncodingError,
    UnsupportedConversionError,
)
from doc_tool.domain.word_operations import STAGE_LABELS
from doc_tool.ui.styles import semantic_colors, theme_events, theme_tokens
from doc_tool.ui.task_bridge import (
    ERR_WATCHDOG_TIMEOUT,
    POLL_INTERVAL_MS,
    TaskEvent,
    TaskRunner,
    TaskSpec,
)
from doc_tool.ui.template_style_map_dialog import TemplateStyleMapDialog

# 拖放区与告警里的类型提示：主扩展名
DISPLAY_SUFFIXES = (
    ".docx", ".doc", ".pdf", ".md", ".html", ".txt", ".xlsx", ".csv", ".rtf", ".odt"
)
FILE_FILTER = "可转换文档 ({0});;所有文件 (*)".format(
    " ".join("*" + suffix for suffix in SUPPORTED_SUFFIXES)
)
SUPPORTED_HINT = " ".join(DISPLAY_SUFFIXES)

_ROLE_TONE = Qt.ItemDataRole.UserRole + 1
_ROLE_META = Qt.ItemDataRole.UserRole + 2
_ROLE_RUNNING = Qt.ItemDataRole.UserRole + 3

_BADGE_COLORS = {
    ".docx": ("#dbeafe", "#1d4ed8"),
    ".doc": ("#dbeafe", "#1e40af"),
    ".pdf": ("#fee2e2", "#b91c1c"),
    ".md": ("#ede9fe", "#6d28d9"),
    ".markdown": ("#ede9fe", "#6d28d9"),
    ".xlsx": ("#dcfce7", "#15803d"),
    ".csv": ("#dcfce7", "#166534"),
    ".html": ("#fef3c7", "#b45309"),
    ".htm": ("#fef3c7", "#b45309"),
    ".txt": ("#f3f4f6", "#374151"),
    ".rtf": ("#e0f2fe", "#0369a1"),
    ".odt": ("#e0e7ff", "#4338ca"),
}


def _norm_path_key(key: Union[str, os.PathLike]) -> str:
    """将路径规范化为跨斜杠/大小写一致的键（兼容 Windows 路径大小写差异）。"""
    return os.path.normcase(os.path.normpath(str(key)))


class _NormalizedPathDict(dict):
    """按键自动归一化路径的字典，兼容 Path 与 str 的任意大小写/斜杠查询。"""

    def __init__(self, initial=None) -> None:
        super().__init__()
        if initial:
            self.update(initial)

    def __getitem__(self, key):
        return super().__getitem__(_norm_path_key(key))

    def __setitem__(self, key, value) -> None:
        super().__setitem__(_norm_path_key(key), value)

    def __delitem__(self, key) -> None:
        super().__delitem__(_norm_path_key(key))

    def __contains__(self, key) -> bool:
        try:
            return super().__contains__(_norm_path_key(key))
        except TypeError:
            return False

    def get(self, key, default=None):
        try:
            return super().get(_norm_path_key(key), default)
        except TypeError:
            return default

    def pop(self, key, *args):
        return super().pop(_norm_path_key(key), *args)

    def setdefault(self, key, default=None):
        return super().setdefault(_norm_path_key(key), default)

    def update(self, other=(), **kwargs) -> None:
        if hasattr(other, "items"):
            for k, v in other.items():
                self[k] = v
        else:
            for k, v in other:
                self[k] = v
        for k, v in kwargs.items():
            self[k] = v

    def copy(self):
        return _NormalizedPathDict(self)


def _probe_word_env_lightweight() -> Tuple[str, str]:
    """轻量探测本机 Word 环境（仅查 pywin32/交互会话/HKCR CLSID，不冷启 Word 进程）。"""
    try:
        from doc_tool.application.word_check import (
            check_interactive_session,
            check_pywin32,
            is_wps_replacing_word,
            word_progid_clsid,
        )

        if not check_pywin32():
            return ("offline", "仅离线模式（未安装 pywin32）")
        if not check_interactive_session():
            return ("offline", "仅离线模式（非交互式会话）")
        clsid = word_progid_clsid()
        if not clsid:
            return ("offline", "仅离线模式（未检测到 Word）")
        if is_wps_replacing_word(clsid):
            return ("warning", "检测到 WPS 接管 Word（建议仅用离线方向）")
        return ("ready", "Microsoft Word 就绪")
    except Exception:
        return ("offline", "仅离线模式（Word 环境未知）")


class _RichFileCellDelegate(QStyledItemDelegate):
    """自定义富行卡片绘制器：渲染格式角标、双行元数据与运行高亮，不破坏 item.text() 契约。"""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index,
    ) -> None:  # noqa: N802
        col = index.column()
        if col not in (0, 2, 3):
            super().paint(painter, option, index)
            return

        app = QApplication.instance()
        tokens = theme_tokens(app)
        sem = semantic_colors(app)

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        is_selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        is_running = bool(index.data(_ROLE_RUNNING))

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if is_selected:
            painter.fillRect(opt.rect, QColor(tokens["selection_bg"]))
        elif is_running:
            painter.fillRect(opt.rect, QColor(tokens["running_hl"]))
            if col == 0:
                painter.fillRect(
                    QRect(opt.rect.left(), opt.rect.top() + 3, 3, opt.rect.height() - 6),
                    QColor(tokens["accent"]),
                )

        rect = opt.rect.adjusted(8, 5, -8, -5)
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        meta = index.data(_ROLE_META)
        if not isinstance(meta, dict):
            meta = {}

        base_font = QFont(opt.font)
        bold_font = QFont(opt.font)
        bold_font.setBold(True)
        small_font = QFont(opt.font)
        small_font.setPointSizeF(max(8.0, opt.font.pointSizeF() - 1.0))

        primary_color = QColor(tokens["selection_fg"] if is_selected else tokens["text"])
        muted_color = QColor(tokens["text_muted"])

        if col == 0:
            path = Path(text) if text else Path("")
            suffix = path.suffix.lower()
            badge_text = (suffix.lstrip(".") or "FILE").upper()[:4]
            badge_bg, badge_fg = _BADGE_COLORS.get(
                suffix, (tokens["panel_alt"], tokens["text_muted"])
            )
            badge_rect = QRect(rect.left(), rect.top() + max(0, (rect.height() - 22) // 2), 42, 22)
            painter.setBrush(QColor(badge_bg))
            painter.setPen(QPen(QColor(tokens["border"]), 0.6))
            painter.drawRoundedRect(badge_rect, 4, 4)
            painter.setFont(small_font)
            painter.setPen(QColor(badge_fg))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

            text_left = badge_rect.right() + 9
            top_rect = QRect(text_left, rect.top(), max(20, rect.right() - text_left), rect.height() // 2 + 2)
            sub_rect = QRect(text_left, top_rect.bottom(), max(20, rect.right() - text_left), rect.bottom() - top_rect.bottom())

            painter.setFont(bold_font)
            painter.setPen(primary_color)
            fm_top = painter.fontMetrics()
            title = fm_top.elidedText(path.name or text, Qt.TextElideMode.ElideMiddle, top_rect.width())
            painter.drawText(top_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)

            sub_text = str(meta.get("subline") or path.parent.name or str(path.parent))
            painter.setFont(small_font)
            painter.setPen(muted_color)
            fm_sub = painter.fontMetrics()
            sub_elided = fm_sub.elidedText(sub_text, Qt.TextElideMode.ElideMiddle, sub_rect.width())
            painter.drawText(sub_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, sub_elided)

        elif col == 2:
            top_title = str(meta.get("display_name") or "")
            sub_text = str(meta.get("subline") or "")
            if not top_title:
                if text.startswith("（待转换: ") and text.endswith("）"):
                    top_title = "预计: " + text[len("（待转换: "):-1]
                elif text and not text.startswith(("（", "(")):
                    p_out = Path(text)
                    top_title = p_out.name or text
                    if not sub_text and p_out.parent:
                        sub_text = str(p_out.parent)
                else:
                    top_title = text

            if sub_text:
                top_rect = QRect(rect.left(), rect.top(), rect.width(), rect.height() // 2 + 2)
                sub_rect = QRect(rect.left(), top_rect.bottom(), rect.width(), rect.bottom() - top_rect.bottom())
                painter.setFont(base_font)
                painter.setPen(muted_color if text.startswith("（") else primary_color)
                painter.drawText(
                    top_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(top_title, Qt.TextElideMode.ElideMiddle, top_rect.width()),
                )
                painter.setFont(small_font)
                painter.setPen(muted_color)
                painter.drawText(
                    sub_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(sub_text, Qt.TextElideMode.ElideMiddle, sub_rect.width()),
                )
            else:
                painter.setFont(base_font)
                painter.setPen(muted_color if text.startswith("（") else primary_color)
                painter.drawText(
                    rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(top_title, Qt.TextElideMode.ElideMiddle, rect.width()),
                )

        elif col == 3:
            tone = index.data(_ROLE_TONE)
            tone_color = QColor(sem[tone]) if (tone and tone in sem) else primary_color
            sub_text = str(meta.get("subline") or "")
            if sub_text:
                top_rect = QRect(rect.left(), rect.top(), rect.width(), rect.height() // 2 + 2)
                sub_rect = QRect(rect.left(), top_rect.bottom(), rect.width(), rect.bottom() - top_rect.bottom())
                painter.setFont(bold_font if tone in ("success", "failure", "warning") else base_font)
                painter.setPen(tone_color)
                painter.drawText(
                    top_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, top_rect.width()),
                )
                painter.setFont(small_font)
                painter.setPen(muted_color)
                painter.drawText(
                    sub_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(sub_text, Qt.TextElideMode.ElideRight, sub_rect.width()),
                )
            else:
                painter.setFont(bold_font if tone in ("success", "failure", "warning") else base_font)
                painter.setPen(tone_color)
                painter.drawText(
                    rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, rect.width()),
                )

        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        base = super().sizeHint(option, index)
        h = max(46, option.fontMetrics.height() * 2 + 16)
        return QSize(base.width(), max(base.height(), h))


class _DropZone(QFrame):
    """拖放区域：空态大气画布（含格式分类徽标与快捷选择按钮）与工作态紧凑追加条。"""

    clicked = Signal()
    add_files_requested = Signal()
    add_folder_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("dropZone")
        self.setProperty("card", True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(24, 24, 24, 22)
        self._layout.setSpacing(10)

        # 头部标题行（兼容既有测试 dlg._drop_zone._title.text()）
        self._title_row = QHBoxLayout()
        self._title_row.setContentsMargins(0, 0, 0, 0)
        self._title_row.setSpacing(10)
        self._title_row.addStretch(1)
        self._title = QLabel("把文件拖到这里，或点击选择", self)
        self._title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = self._title.font()
        font.setPointSize(12)
        font.setBold(True)
        self._title.setFont(font)
        self._title_row.addWidget(self._title)
        self._title_row.addStretch(1)
        self._layout.addLayout(self._title_row)

        # 提示文案（兼容既有测试 dlg._drop_zone._hint）
        self._hint = QLabel(
            "支持 {0} —— 可多选，也可拖入整个文件夹".format(SUPPORTED_HINT),
            self,
        )
        self._hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint.setWordWrap(True)
        self._hint.setProperty("statusTone", "neutral")
        self._layout.addWidget(self._hint)

        # 格式分类徽标行
        self._chips_row = QWidget(self)
        chips_layout = QHBoxLayout(self._chips_row)
        chips_layout.setContentsMargins(0, 2, 0, 2)
        chips_layout.setSpacing(6)
        chips_layout.addStretch(1)
        for text in ("Word (.docx/.doc)", "PDF (.pdf)", "Markdown (.md)", "表格 (.xlsx/.csv)", "网页/文本 (.html/.txt/.rtf/.odt)"):
            chip = QLabel(text, self._chips_row)
            chip.setProperty("formatChip", "true")
            chips_layout.addWidget(chip)
        chips_layout.addStretch(1)
        self._layout.addWidget(self._chips_row)

        # 空态显式快捷按钮与子文件夹开关
        self._empty_btns_row = QWidget(self)
        self._btns_layout = QHBoxLayout(self._empty_btns_row)
        self._btns_layout.setContentsMargins(0, 4, 0, 2)
        self._btns_layout.setSpacing(10)
        self._btns_layout.addStretch(1)
        self._empty_add_files_btn = QPushButton("＋ 添加文件…", self._empty_btns_row)
        self._empty_add_files_btn.setProperty("btnRole", "primary")
        self._empty_add_files_btn.setAutoDefault(False)
        self._empty_add_files_btn.clicked.connect(lambda _c=False: self.add_files_requested.emit())
        self._empty_add_folder_btn = QPushButton("📁 添加文件夹…", self._empty_btns_row)
        self._empty_add_folder_btn.setProperty("btnRole", "secondary")
        self._empty_add_folder_btn.setAutoDefault(False)
        self._empty_add_folder_btn.clicked.connect(lambda _c=False: self.add_folder_requested.emit())
        self._recursive_cb = QCheckBox("包含子文件夹", self)
        self._recursive_cb.setCursor(Qt.CursorShape.ArrowCursor)
        self._recursive_cb.setToolTip("拖入或选择文件夹时，递归收集所有子目录内的可转换文档")
        self._btns_layout.addWidget(self._empty_add_files_btn)
        self._btns_layout.addWidget(self._empty_add_folder_btn)
        self._btns_layout.addWidget(self._recursive_cb)
        self._btns_layout.addStretch(1)
        self._layout.addWidget(self._empty_btns_row)

        # 隐私安全承诺徽标（样式走 QSS #dropSecurityBadge 与 statusTone）
        self._security_badge = QLabel(
            "🛡️ 100% 本地纯离线互转 · 无网络上传 · 严格保护文档隐私安全",
            self,
        )
        self._security_badge.setObjectName("dropSecurityBadge")
        self._security_badge.setProperty("statusTone", "success")
        self._security_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._security_badge.setWordWrap(True)
        badge_font = self._security_badge.font()
        badge_font.setPointSizeF(8.5)
        self._security_badge.setFont(badge_font)
        self._layout.addWidget(self._security_badge)

    def set_compact_mode(self, compact: bool) -> None:
        """已有文件时切为紧凑条形，空列表时恢复大气画布。"""
        if compact:
            self._layout.setContentsMargins(14, 6, 14, 6)
            self._layout.setSpacing(2)
            self._security_badge.setVisible(False)
            self._chips_row.setVisible(False)
            self._empty_btns_row.setVisible(False)
            if self._title_row.indexOf(self._recursive_cb) < 0:
                self._btns_layout.removeWidget(self._recursive_cb)
                self._recursive_cb.setParent(self)
                self._title_row.addWidget(self._recursive_cb)
                self._recursive_cb.setVisible(True)
            self._title.setText("📄 拖入更多文件至此追加，或点击继续选择")
            font = self._title.font()
            font.setPointSizeF(9.5)
            font.setBold(False)
            self._title.setFont(font)
            self._hint.setVisible(False)
        else:
            self._layout.setContentsMargins(24, 24, 24, 22)
            self._layout.setSpacing(10)
            self._security_badge.setVisible(True)
            self._chips_row.setVisible(True)
            if self._btns_layout.indexOf(self._recursive_cb) < 0:
                self._title_row.removeWidget(self._recursive_cb)
                self._recursive_cb.setParent(self._empty_btns_row)
                self._btns_layout.insertWidget(self._btns_layout.count() - 1, self._recursive_cb)
                self._recursive_cb.setVisible(True)
            self._empty_btns_row.setVisible(True)
            self._title.setText("把文件拖到这里，或点击选择")
            font = self._title.font()
            font.setPointSize(12)
            font.setBold(True)
            self._title.setFont(font)
            self._hint.setVisible(True)
            self._hint.setText("支持 {0} —— 可多选，也可拖入整个文件夹".format(SUPPORTED_HINT))

    def set_drag_over(self, active: bool) -> None:
        """拖悬高亮：读取当前主题色板并同步 QSS 属性，兼容浅色/深色主题。"""
        self.setProperty("dragOver", "true" if active else "false")
        self.style().unpolish(self)
        self.style().polish(self)
        if active:
            tokens = theme_tokens(QApplication.instance())
            self._title.setText("松开鼠标，添加这些文件")
            self.setStyleSheet(
                "#dropZone {{ border: 2px dashed {0}; background-color: {1}; }}".format(
                    tokens["accent"], tokens["accent_soft"]
                )
            )
        else:
            self.setStyleSheet("")
            if self._security_badge.isVisible():
                self._title.setText("把文件拖到这里，或点击选择")
            else:
                self._title.setText("📄 拖入更多文件至此追加，或点击继续选择")

    def set_interactive(self, enabled: bool) -> None:
        """运行期禁用点击与拖悬交互，避免并发追加撕裂队列。"""
        self.setEnabled(enabled)
        self.setAcceptDrops(enabled)
        self.setCursor(
            Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor
        )
        if not enabled:
            self.set_drag_over(False)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if self.isEnabled() and event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.set_drag_over(True)
        else:
            event.ignore()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if not self.isEnabled():
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _RowActionWidget(QWidget):
    """行级操作按钮条：移除、打开产物、打开目录、重试。"""

    remove_clicked = Signal(Path)
    retry_clicked = Signal(Path)

    def __init__(self, path: Path, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._path = path
        self._target_path: Optional[Path] = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(4)

        self._remove_btn = QPushButton("✕ 移除", self)
        self._remove_btn.setProperty("btnRole", "compact")
        self._remove_btn.setAutoDefault(False)
        self._remove_btn.setToolTip("从转换列表中移除此文件")
        self._remove_btn.clicked.connect(lambda _c=False: self.remove_clicked.emit(self._path))
        layout.addWidget(self._remove_btn)

        self._open_btn = QPushButton("📄 打开", self)
        self._open_btn.setProperty("btnRole", "compact")
        self._open_btn.setAutoDefault(False)
        self._open_btn.setToolTip("直接打开转换生成的产物文件")
        self._open_btn.setVisible(False)
        self._open_btn.clicked.connect(lambda _c=False: self._on_open_file())
        layout.addWidget(self._open_btn)

        self._folder_btn = QPushButton("📁 目录", self)
        self._folder_btn.setProperty("btnRole", "compact")
        self._folder_btn.setAutoDefault(False)
        self._folder_btn.setToolTip("打开产物所在文件夹")
        self._folder_btn.setVisible(False)
        self._folder_btn.clicked.connect(lambda _c=False: self._on_open_folder())
        layout.addWidget(self._folder_btn)

        self._retry_btn = QPushButton("🔄 重试", self)
        self._retry_btn.setProperty("btnRole", "compact")
        self._retry_btn.setAutoDefault(False)
        self._retry_btn.setToolTip("重新尝试转换此文件")
        self._retry_btn.setVisible(False)
        self._retry_btn.clicked.connect(lambda _c=False: self.retry_clicked.emit(self._path))
        layout.addWidget(self._retry_btn)

        layout.addStretch(1)

    def set_target(self, target: Optional[Path]) -> None:
        self._target_path = target

    def set_status_succeeded(self, target: Path) -> None:
        self._target_path = target
        self._remove_btn.setVisible(False)
        self._open_btn.setVisible(True)
        self._folder_btn.setVisible(True)
        self._retry_btn.setVisible(False)

    def set_status_failed(self) -> None:
        self._remove_btn.setVisible(True)
        self._open_btn.setVisible(False)
        self._folder_btn.setVisible(False)
        self._retry_btn.setVisible(True)

    def set_status_idle(self) -> None:
        self._remove_btn.setVisible(True)
        self._open_btn.setVisible(False)
        self._folder_btn.setVisible(False)
        self._retry_btn.setVisible(False)

    def set_running(self, running: bool) -> None:
        self.setEnabled(not running)

    def _on_open_file(self) -> None:
        if self._target_path and self._target_path.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._target_path)))
        else:
            QMessageBox.warning(
                self,
                "无法打开产物",
                "产物文件不存在或已被移动：\n{0}".format(self._target_path or "（路径为空）"),
            )

    def _on_open_folder(self) -> None:
        if self._target_path and self._target_path.parent.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._target_path.parent)))
        else:
            QMessageBox.warning(
                self,
                "无法打开文件夹",
                "产物所在文件夹不存在或无法访问：\n{0}".format(
                    getattr(self._target_path, "parent", "")
                ),
            )


class ConvertDialog(QDialog):
    """Word ↔ PDF ↔ Markdown ↔ 表格 ↔ HTML ↔ 纯文本批量互转非模态工作窗。"""

    _word_probe_ready = Signal(str, str)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        busy_check: Optional[Callable[[], bool]] = None,
        prefs_path: Optional[Union[str, Path]] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.setModal(False)

        self._busy_check = busy_check
        self._prefs_path = prefs_path
        self._on_import_project: Optional[Callable[[object], None]] = None
        self._on_send_to_pdf_toolbox: Optional[Callable[[object], None]] = None

        self._sources: List[Path] = []
        self._rows: Dict[str, int] = _NormalizedPathDict()
        self._row_combos: Dict[str, QComboBox] = _NormalizedPathDict()
        self._row_actions: Dict[str, _RowActionWidget] = _NormalizedPathDict()
        self._summarized: set = set()
        self._encrypted_suspects: set = set()
        self._last_records: List[object] = []
        self._current_run_sources: List[Path] = []
        self._run_completed_records: Dict[str, object] = {}
        self._active_row_source: Optional[Path] = None
        self._active_stage_name: str = ""
        self._active_stage_detail: str = ""
        self._active_row_started_at: float = 0.0
        self._filter_mode: str = "all"  # "all" | "failed"
        self._log_unread_count: int = 0
        self._cancel_mode: str = "cancel"  # "cancel" | "force"
        self._current_run_uses_word: bool = False

        self._runner = TaskRunner()
        self._run_state: str = "idle"
        self._closing: bool = False
        self._last_run_time: float = 0.0

        prefs = load_convert_prefs(self._prefs_path)

        self.setWindowTitle("文档互转（Word / PDF / Markdown / 表格等）")
        self.resize(prefs.window_width, prefs.window_height)
        self.setMinimumSize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(6)

        # 0. 空态右上角本机 Word 状态条（空态显示，工作态收入摘要栏）
        self._empty_header = QWidget(self)
        self._empty_header.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        empty_hdr_layout = QHBoxLayout(self._empty_header)
        empty_hdr_layout.setContentsMargins(0, 2, 0, 2)
        empty_hdr_layout.setSpacing(6)
        empty_title = QLabel("批量文档格式互转", self._empty_header)
        hdr_font = empty_title.font()
        hdr_font.setPointSize(11)
        hdr_font.setBold(True)
        empty_title.setFont(hdr_font)
        empty_hdr_layout.addWidget(empty_title)
        empty_hdr_layout.addStretch(1)
        self._empty_word_pill = QLabel("● 检测本机 Word 中…", self._empty_header)
        self._empty_word_pill.setProperty("pill", True)
        self._empty_word_pill.setProperty("pillTone", "neutral")
        self._empty_word_pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        empty_hdr_layout.addWidget(self._empty_word_pill)
        layout.addWidget(self._empty_header)

        # 1. 顶部大块 / 紧凑拖放区（空态前后留白居中，避免标签被垂直拉伸）
        self._empty_top_spacer = QWidget(self)
        self._empty_top_spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout.addWidget(self._empty_top_spacer, 1)

        self._drop_zone = _DropZone(self)
        self._drop_zone.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._drop_zone.clicked.connect(self._on_add_files)
        self._drop_zone.add_files_requested.connect(self._on_add_files)
        self._drop_zone.add_folder_requested.connect(self._on_add_folder)
        layout.addWidget(self._drop_zone)

        self._empty_bottom_spacer = QWidget(self)
        self._empty_bottom_spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout.addWidget(self._empty_bottom_spacer, 2)

        # 2. Layer 1: 批量操作工具栏
        self._toolbar_widget = QWidget(self)
        toolbar = QHBoxLayout(self._toolbar_widget)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)
        self._add_files_btn = QPushButton("添加文件…", self._toolbar_widget)
        self._add_files_btn.setProperty("btnRole", "secondary")
        self._add_files_btn.clicked.connect(self._on_add_files)
        self._add_folder_btn = QPushButton("添加文件夹…", self._toolbar_widget)
        self._add_folder_btn.setProperty("btnRole", "secondary")
        self._add_folder_btn.clicked.connect(self._on_add_folder)
        self._remove_btn = QPushButton("移除选中", self._toolbar_widget)
        self._remove_btn.clicked.connect(self._on_remove_selected)
        self._clear_btn = QPushButton("清空", self._toolbar_widget)
        self._clear_btn.clicked.connect(self._on_clear)
        for button in (self._add_files_btn, self._add_folder_btn, self._remove_btn, self._clear_btn):
            toolbar.addWidget(button)
        toolbar.addStretch(1)

        toolbar.addWidget(QLabel("全部转换为：", self._toolbar_widget))
        self._format_combo = QComboBox(self._toolbar_widget)
        for target_format in TARGET_FORMATS:
            self._format_combo.addItem(
                TARGET_LABELS.get(target_format, target_format), target_format
            )
        self._format_combo.setToolTip(
            "整批的目标格式。某源不存在该方向时按缺省方向转换（方向列显示实际走向）；\n"
            "如选 PDF 时 .docx 出 PDF、.pdf/.md 源仍按缺省转 Word。"
        )
        idx_fmt = self._format_combo.findData(prefs.target_format)
        if idx_fmt >= 0:
            self._format_combo.setCurrentIndex(idx_fmt)
        self._format_combo.currentIndexChanged.connect(self._on_format_changed)
        toolbar.addWidget(self._format_combo)

        self._advanced_toggle = QToolButton(self._toolbar_widget)
        self._advanced_toggle.setObjectName("convertSectionToggle")
        self._advanced_toggle.setCheckable(True)
        self._advanced_toggle.setChecked(prefs.advanced_expanded)
        self._advanced_toggle.setText("⚙ 底模与高级设置")
        self._advanced_toggle.toggled.connect(self._on_advanced_toggled)
        toolbar.addWidget(self._advanced_toggle)
        layout.addWidget(self._toolbar_widget)

        # 3. Layer 2: 摘要与筛选栏 + 内联批量联动提示 + 富行卡片表格
        self._summary_bar = QFrame(self)
        self._summary_bar.setObjectName("convertSummaryBar")
        summary_layout = QHBoxLayout(self._summary_bar)
        summary_layout.setContentsMargins(8, 4, 8, 4)
        summary_layout.setSpacing(8)
        self._summary_label = QLabel("共 0 项", self._summary_bar)
        summary_layout.addWidget(self._summary_label)

        self._filter_all_btn = QPushButton("全部", self._summary_bar)
        self._filter_all_btn.setProperty("filterPill", "true")
        self._filter_all_btn.setCheckable(True)
        self._filter_all_btn.setChecked(True)
        self._filter_all_btn.clicked.connect(lambda _c=False: self._set_filter_mode("all"))
        summary_layout.addWidget(self._filter_all_btn)

        self._filter_failed_btn = QPushButton("失败 (0)", self._summary_bar)
        self._filter_failed_btn.setProperty("filterPill", "true")
        self._filter_failed_btn.setCheckable(True)
        self._filter_failed_btn.clicked.connect(lambda _c=False: self._set_filter_mode("failed"))
        summary_layout.addWidget(self._filter_failed_btn)

        summary_layout.addStretch(1)
        self._word_env_pill = QLabel("● 检测本机 Word 中…", self._summary_bar)
        self._word_env_pill.setProperty("pill", True)
        self._word_env_pill.setProperty("pillTone", "neutral")
        self._word_env_pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        summary_layout.addWidget(self._word_env_pill)
        layout.addWidget(self._summary_bar)

        self._feedback_banner = QFrame(self)
        self._feedback_banner.setObjectName("convertFeedbackBanner")
        fb_layout = QHBoxLayout(self._feedback_banner)
        fb_layout.setContentsMargins(8, 4, 8, 4)
        fb_layout.setSpacing(8)
        self._feedback_label = QLabel("", self._feedback_banner)
        self._feedback_label.setWordWrap(True)
        fb_layout.addWidget(self._feedback_label, 1)
        self._feedback_close_btn = QPushButton("✕", self._feedback_banner)
        self._feedback_close_btn.setProperty("btnRole", "compact")
        self._feedback_close_btn.clicked.connect(lambda _c=False: self._feedback_banner.setVisible(False))
        fb_layout.addWidget(self._feedback_close_btn)
        self._feedback_banner.setVisible(False)
        layout.addWidget(self._feedback_banner)

        # 文件列表表格（5 列，保持既有项文本契约，Delegate 绘制富卡片）
        self._table = QTableWidget(0, 5, self)
        self._table.setObjectName("convertFileTable")
        self._table.setHorizontalHeaderLabels(["源文件", "方向", "输出", "结果", "操作"])
        self._table.verticalHeader().setVisible(False)
        row_height = max(50, self.fontMetrics().height() * 2 + 18)
        self._table.setMinimumHeight(168)
        self._table.verticalHeader().setDefaultSectionSize(row_height)
        self._table.verticalHeader().setMinimumSectionSize(row_height)
        header = self._table.horizontalHeader()
        header.setMinimumSectionSize(95)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(1, 165)
        self._table.setColumnWidth(3, 185)
        self._table.setColumnWidth(4, 165)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._table.setAlternatingRowColors(True)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._on_table_context_menu)
        self._table.cellDoubleClicked.connect(self._on_row_double_clicked)
        self._table.viewport().setAcceptDrops(True)
        self._table.viewport().installEventFilter(self)

        self._delegate = _RichFileCellDelegate(self._table)
        self._table.setItemDelegateForColumn(0, self._delegate)
        self._table.setItemDelegateForColumn(2, self._delegate)
        self._table.setItemDelegateForColumn(3, self._delegate)
        layout.addWidget(self._table, 1)

        # 4. Layer 3: 上下文感知「底模与高级设置」可折叠面板 + 输出与冲突条 + 诊断抽屉
        self._advanced_panel = QFrame(self)
        self._advanced_panel.setObjectName("convertCollapsiblePanel")
        adv_layout = QVBoxLayout(self._advanced_panel)
        adv_layout.setContentsMargins(10, 8, 10, 8)
        adv_layout.setSpacing(6)

        template_row = QHBoxLayout()
        template_row.setSpacing(8)
        template_row.addWidget(QLabel("Word 底模（可选）：", self._advanced_panel))
        self._template_edit = QLineEdit(self._advanced_panel)
        self._template_edit.setClearButtonEnabled(True)
        self._template_edit.setPlaceholderText(
            "选择 .docx 底模后，Markdown → Word 按模板的样式/封面/页眉出稿（离线，无需 Word）"
        )
        self._template_edit.textChanged.connect(self._on_template_changed)
        template_row.addWidget(self._template_edit, 1)
        self._template_browse_btn = QPushButton("选择底模…", self._advanced_panel)
        self._template_browse_btn.setProperty("btnRole", "secondary")
        self._template_browse_btn.clicked.connect(self._on_choose_template)
        template_row.addWidget(self._template_browse_btn)
        self._style_map_btn = QPushButton("样式映射…", self._advanced_panel)
        self._style_map_btn.setProperty("btnRole", "secondary")
        self._style_map_btn.setEnabled(False)
        self._style_map_btn.setToolTip("查看/手动指定底模样式与标题级别的对应关系（仅本次转换生效）")
        self._style_map_btn.clicked.connect(self._on_open_style_map)
        template_row.addWidget(self._style_map_btn)
        adv_layout.addLayout(template_row)
        self._template_style_map: Optional[Dict[str, int]] = None
        self._parsed_template_styles: Optional[TemplateStyles] = None
        self._parsed_template_source: Optional[str] = None

        extras = QHBoxLayout()
        extras.setSpacing(8)
        self._with_toc = QCheckBox("Word 产物文首生成目录（1~3 级）", self._advanced_panel)
        self._with_toc.setToolTip(
            "仅对「转为 Word」的文件生效：用内置标题样式生成目录并自动刷新页码。\n"
            "选定「Word 底模」后，该选项表示出稿后用本机 Word 刷新模板里的目录/域。"
        )
        self._with_toc.toggled.connect(lambda _c: self._refresh_advanced_toggle_text())
        extras.addWidget(self._with_toc)
        extras.addStretch(1)

        extras.addWidget(QLabel("页范围（转 PDF）：", self._advanced_panel))
        self._pages_edit = QLineEdit(self._advanced_panel)
        self._pages_edit.setClearButtonEnabled(True)
        self._pages_edit.setPlaceholderText("如 1-5，留空全部")
        self._pages_edit.setMinimumWidth(140)
        self._pages_edit.setMaximumWidth(170)
        self._pages_edit.setToolTip(
            "仅对转出 PDF 的方向生效（Word 导出参数级支持）；格式如 1-5 或 3。"
        )
        self._pages_edit.textChanged.connect(lambda _t: self._refresh_advanced_toggle_text())
        extras.addWidget(self._pages_edit)

        extras.addWidget(QLabel("单文件超时（秒）：", self._advanced_panel))
        self._timeout = QSpinBox(self._advanced_panel)
        self._timeout.setRange(0, 7200)
        self._timeout.setSingleStep(60)
        self._timeout.setButtonSymbols(QSpinBox.ButtonSymbols.PlusMinus)
        self._timeout.setSpecialValueText("自动（按方向）")
        self._timeout.setMinimumWidth(145)
        self._timeout.setValue(0)
        self._timeout.setToolTip("0 表示按各转换方向的缺省安全预算自动设定。")
        self._timeout.valueChanged.connect(lambda _v: self._refresh_advanced_toggle_text())
        extras.addWidget(self._timeout)
        adv_layout.addLayout(extras)
        self._advanced_panel.setVisible(prefs.advanced_expanded)
        layout.addWidget(self._advanced_panel)

        # 输出目录与同名冲突策略栏
        self._output_bar = QWidget(self)
        options = QHBoxLayout(self._output_bar)
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(8)
        options.addWidget(QLabel("输出到：", self._output_bar))
        self._output_edit = QLineEdit(self._output_bar)
        self._output_edit.setClearButtonEnabled(True)
        self._output_edit.setPlaceholderText("留空 = 与各源文件同目录")
        if prefs.output_dir:
            self._output_edit.setText(prefs.output_dir)
        self._output_edit.textChanged.connect(self._on_output_dir_changed)
        options.addWidget(self._output_edit, 1)
        self._output_browse_btn = QPushButton("浏览…", self._output_bar)
        self._output_browse_btn.clicked.connect(self._on_choose_output)
        options.addWidget(self._output_browse_btn)

        options.addWidget(QLabel("同名冲突：", self._output_bar))
        self._conflict_combo = QComboBox(self._output_bar)
        self._conflict_combo.addItem("自动递增改名（默认）", CONFLICT_RENAME)
        self._conflict_combo.addItem("覆盖同名文件", CONFLICT_OVERWRITE)
        self._conflict_combo.addItem("报错跳过 (E6002)", CONFLICT_ERROR)
        idx_pol = self._conflict_combo.findData(prefs.conflict_policy)
        if idx_pol >= 0:
            self._conflict_combo.setCurrentIndex(idx_pol)
        self._conflict_combo.currentIndexChanged.connect(self._on_conflict_policy_changed)
        options.addWidget(self._conflict_combo)

        # 兼容既有单测对 _overwrite QCheckBox 的读写（与 _conflict_combo 双向同步）
        self._overwrite = QCheckBox("覆盖同名文件", self)
        self._recursive_cb = self._drop_zone._recursive_cb
        self._overwrite.setVisible(False)
        self._overwrite.setChecked(self._conflict_policy() == CONFLICT_OVERWRITE)
        self._overwrite.toggled.connect(self._on_legacy_overwrite_toggled)
        layout.addWidget(self._output_bar)

        # 可折叠诊断抽屉
        self._log_section = QWidget(self)
        log_sec_layout = QVBoxLayout(self._log_section)
        log_sec_layout.setContentsMargins(0, 0, 0, 0)
        log_sec_layout.setSpacing(4)

        log_hdr = QHBoxLayout()
        log_hdr.setSpacing(6)
        self._log_toggle = QToolButton(self._log_section)
        self._log_toggle.setObjectName("convertSectionToggle")
        self._log_toggle.setCheckable(True)
        self._log_toggle.setChecked(prefs.log_expanded)
        self._log_toggle.setText("▸ 执行详情与诊断（点击展开）")
        self._log_toggle.toggled.connect(self._on_log_toggled)
        self._log_toggle.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        log_hdr.addWidget(self._log_toggle)

        self._log_unread_badge = QLabel("", self._log_section)
        self._log_unread_badge.setProperty("pill", True)
        self._log_unread_badge.setProperty("pillTone", "warning")
        self._log_unread_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._log_unread_badge.setVisible(False)
        log_hdr.addWidget(self._log_unread_badge)
        log_hdr.addStretch(1)

        self._copy_log_btn = QPushButton("复制诊断", self._log_section)
        self._copy_log_btn.setProperty("btnRole", "compact")
        self._copy_log_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._copy_log_btn.clicked.connect(lambda _c=False: self._on_copy_logs())
        log_hdr.addWidget(self._copy_log_btn)

        self._clear_log_btn = QPushButton("清空日志", self._log_section)
        self._clear_log_btn.setProperty("btnRole", "compact")
        self._clear_log_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._clear_log_btn.clicked.connect(lambda _c=False: self._on_clear_logs())
        log_hdr.addWidget(self._clear_log_btn)
        log_sec_layout.addLayout(log_hdr)

        self._log_drawer = QFrame(self._log_section)
        self._log_drawer.setObjectName("convertCollapsiblePanel")
        drawer_layout = QVBoxLayout(self._log_drawer)
        drawer_layout.setContentsMargins(6, 6, 6, 6)
        self._details = QPlainTextEdit(self._log_drawer)
        self._details.setReadOnly(True)
        self._details.setAcceptDrops(False)
        self._details.setMaximumHeight(92)
        self._details.setPlaceholderText("逐文件结果、结构核验说明及故障排查建议会列在这里。")
        drawer_layout.addWidget(self._details)
        self._log_drawer.setVisible(prefs.log_expanded)
        log_sec_layout.addWidget(self._log_drawer)
        layout.addWidget(self._log_section)

        # 5. Layer 4: 总体进度条 + 状态栏 + 底部主控制按钮
        self._progress = QProgressBar(self)
        self._progress.setVisible(False)
        self._progress.setFormat("%v / %m (%p%)")
        layout.addWidget(self._progress)

        self._status = QLabel("就绪。", self)
        self._status.setProperty("statusTone", "neutral")
        layout.addWidget(self._status)

        buttons = QDialogButtonBox(self)
        self._run_button = QPushButton("开始转换", self)
        self._run_button.setProperty("btnRole", "primary")
        self._run_button.setEnabled(False)
        self._run_button.clicked.connect(lambda _checked=False: self._on_run())
        buttons.addButton(self._run_button, QDialogButtonBox.ButtonRole.ActionRole)

        self._retry_failed_button = QPushButton("重试失败项", self)
        buttons.addButton(self._retry_failed_button, QDialogButtonBox.ButtonRole.ActionRole)
        self._retry_failed_button.setVisible(False)
        self._retry_failed_button.clicked.connect(lambda _c=False: self._on_retry_failed())

        self._cancel_button = QPushButton("取消", self)
        self._cancel_button.clicked.connect(lambda _c=False: self._on_cancel_or_force_abort())
        self._cancel_button.setEnabled(False)
        buttons.addButton(self._cancel_button, QDialogButtonBox.ButtonRole.DestructiveRole)

        self._open_output_button = QPushButton("打开输出文件夹", self)
        self._open_output_button.setEnabled(False)
        self._open_output_button.clicked.connect(lambda _c=False: self._on_open_output_folder())
        buttons.addButton(self._open_output_button, QDialogButtonBox.ButtonRole.ActionRole)

        self._close_btn = buttons.addButton(QDialogButtonBox.StandardButton.Close)
        self._close_btn.setText("关闭")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
            btn.setDefault(False)

        # 定时器：任务队列轮询 / 500ms 阶段秒表心跳 / 取消 3s 后切换强杀 Word
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_INTERVAL_MS)
        self._timer.timeout.connect(self._poll)

        self._stopwatch_timer = QTimer(self)
        self._stopwatch_timer.setInterval(500)
        self._stopwatch_timer.timeout.connect(self._on_stopwatch_tick)

        self._force_kill_timer = QTimer(self)
        self._force_kill_timer.setSingleShot(True)
        self._force_kill_timer.setInterval(3000)
        self._force_kill_timer.timeout.connect(self._on_cancel_grace_elapsed)

        self._theme_connected = False
        app = QApplication.instance()
        if app is not None:
            theme_events(app).changed.connect(self._on_theme_changed)
            self._theme_connected = True

        self._word_probe_ready.connect(self._apply_word_env_status)
        self._start_word_env_probe()
        self._sync_workspace_state()
        self._refresh_advanced_toggle_text()
        self._refresh_log_toggle_text()

    # --- 外部跨模块回调与目标格式设置 ---

    def set_cross_module_callbacks(
        self,
        *,
        on_import_project: Optional[Callable[[object], None]] = None,
        on_send_to_pdf_toolbox: Optional[Callable[[object], None]] = None,
    ) -> None:
        self._on_import_project = on_import_project
        self._on_send_to_pdf_toolbox = on_send_to_pdf_toolbox

    def set_target_format(self, target_format: str) -> None:
        idx = self._format_combo.findData(target_format)
        if idx >= 0:
            self._format_combo.setCurrentIndex(idx)

    # --- 轻量 Word 环境异步探测 ---

    def _start_word_env_probe(self) -> None:
        def _worker() -> None:
            tone, text = _probe_word_env_lightweight()
            if not self._closing:
                try:
                    self._word_probe_ready.emit(tone, text)
                except RuntimeError:
                    pass

        threading.Thread(
            target=_worker, name="doc-tool-word-probe", daemon=True
        ).start()

    def _apply_word_env_status(self, tone: str, text: str) -> None:
        if self._closing:
            return
        pill_tone = "success" if tone == "ready" else ("warning" if tone == "warning" else "neutral")
        display = f"● {text}"
        for pill in (self._empty_word_pill, self._word_env_pill):
            pill.setText(display)
            pill.setProperty("pillTone", pill_tone)
            pill.style().unpolish(pill)
            pill.style().polish(pill)

    # --- 工作区空态 / 工作态与渐进式披露同步 ---

    def _sync_workspace_state(self) -> None:
        has_files = bool(self._sources)
        self._drop_zone.set_compact_mode(has_files)
        self._empty_header.setVisible(not has_files)
        self._empty_top_spacer.setVisible(not has_files)
        self._empty_bottom_spacer.setVisible(not has_files)
        self._toolbar_widget.setVisible(has_files)
        self._summary_bar.setVisible(has_files)
        self._table.setVisible(has_files)
        self._advanced_panel.setVisible(has_files and self._advanced_toggle.isChecked())
        self._output_bar.setVisible(has_files)
        self._log_section.setVisible(has_files)
        if not has_files:
            self._feedback_banner.setVisible(False)
        self._refresh_summary_bar()
        self._refresh_advanced_toggle_text()

    def _refresh_summary_bar(self) -> None:
        total = len(self._sources)
        word_count = 0
        offline_count = 0
        template = self._template_path()
        with_toc = self._with_toc.isChecked()
        for path in self._sources:
            tf = self._row_target(path)
            try:
                kind = detect_kind(path, tf)
                row_tpl = template if kind == "markdown_to_docx" else None
                if direction_requires_word(kind, template_path=row_tpl, with_toc=with_toc):
                    word_count += 1
                else:
                    offline_count += 1
            except UnsupportedConversionError:
                offline_count += 1

        self._summary_label.setText(
            f"共 {total} 项 · {offline_count} 离线 / {word_count} 需Word"
        )
        failed_count = sum(1 for r in self._last_records if not getattr(r, "ok", False))
        self._filter_failed_btn.setText(f"失败 ({failed_count})")
        self._apply_row_filter()

    def _set_filter_mode(self, mode: str) -> None:
        self._filter_mode = mode if mode in ("all", "failed") else "all"
        self._filter_all_btn.setChecked(self._filter_mode == "all")
        self._filter_failed_btn.setChecked(self._filter_mode == "failed")
        self._apply_row_filter()

    def _apply_row_filter(self) -> None:
        failed_keys = {
            _norm_path_key(getattr(r, "source", ""))
            for r in self._last_records
            if not getattr(r, "ok", False) and getattr(r, "source", None) is not None
        }
        for row in range(self._table.rowCount()):
            if self._filter_mode == "all":
                self._table.setRowHidden(row, False)
            else:
                item0 = self._table.item(row, 0)
                key = _norm_path_key(item0.text()) if item0 else ""
                self._table.setRowHidden(row, key not in failed_keys)

    def _on_advanced_toggled(self, checked: bool) -> None:
        self._advanced_panel.setVisible(bool(self._sources) and checked)
        self._refresh_advanced_toggle_text()

    def _refresh_advanced_toggle_text(self) -> None:
        expanded = self._advanced_toggle.isChecked()
        arrow = "▾" if expanded else "▸"
        pills: List[str] = []
        tpl = self._template_path()
        if tpl is not None:
            pills.append(f"底模: {tpl.name}")
        elif self._md_to_docx_sources(self._sources):
            pills.append("支持 Word 底模")
        pages = self._pages_edit.text().strip()
        if pages:
            pills.append(f"页范围: {pages}")
        if self._with_toc.isChecked():
            pills.append("含目录")
        if self._timeout.value() > 0:
            pills.append(f"超时: {self._timeout.value()}s")
        suffix = f"  ({' · '.join(pills)})" if pills else ""
        self._advanced_toggle.setText(f"{arrow} ⚙ 底模与高级设置{suffix}")

    def _on_log_toggled(self, checked: bool) -> None:
        self._log_drawer.setVisible(checked)
        if checked:
            self._log_unread_count = 0
            self._log_unread_badge.setVisible(False)
        self._refresh_log_toggle_text()

    def _refresh_log_toggle_text(self) -> None:
        arrow = "▾" if self._log_toggle.isChecked() else "▸"
        if self._log_toggle.isChecked():
            self._log_toggle.setText(f"{arrow} 执行详情与诊断（点击收起）")
        else:
            self._log_toggle.setText(f"{arrow} 执行详情与诊断（就绪 · 点击展开）")

    def _append_log_line(self, text: str, *, important: bool = False) -> None:
        self._details.appendPlainText(text)
        if not self._log_toggle.isChecked() and important:
            self._log_unread_count += 1
            self._log_unread_badge.setText(f"{self._log_unread_count} 条待查看")
            self._log_unread_badge.setVisible(True)

    def _on_copy_logs(self) -> None:
        content = self._details.toPlainText().strip()
        if not content:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(content)
            self._set_status("已复制全部执行详情与诊断日志。", "success")

    def _on_clear_logs(self) -> None:
        self._details.clear()
        self._log_unread_count = 0
        self._log_unread_badge.setVisible(False)

    # --- 冲突策略读写与同步 ---

    def _conflict_policy(self) -> str:
        data = self._conflict_combo.currentData()
        return str(data) if data in (CONFLICT_RENAME, CONFLICT_OVERWRITE, CONFLICT_ERROR) else CONFLICT_RENAME

    def _on_conflict_policy_changed(self, _idx: int) -> None:
        policy = self._conflict_policy()
        self._overwrite.blockSignals(True)
        self._overwrite.setChecked(policy == CONFLICT_OVERWRITE)
        self._overwrite.blockSignals(False)
        self._refresh_all_predicted_outputs()
        self._refresh_summary_bar()

    def _on_legacy_overwrite_toggled(self, checked: bool) -> None:
        target_policy = CONFLICT_OVERWRITE if checked else CONFLICT_ERROR
        idx = self._conflict_combo.findData(target_policy)
        if idx >= 0 and self._conflict_combo.currentIndex() != idx:
            self._conflict_combo.blockSignals(True)
            self._conflict_combo.setCurrentIndex(idx)
            self._conflict_combo.blockSignals(False)
            self._refresh_all_predicted_outputs()

    def _predicted_output_for_row(self, path: Path, kind: str, out_dir: Optional[str]) -> Tuple[Path, str]:
        """计算预估输出路径与副标题标注（体现自动改名避让/覆盖/报错策略）。"""
        base_target = target_for(path, kind, out_dir)
        policy = self._conflict_policy()
        if policy == CONFLICT_RENAME:
            unique = resolve_unique_target(base_target, kind)
            if unique != base_target:
                return unique, "存在同名 · 将自动改名"
            return unique, "同源目录" if not out_dir else str(unique.parent)
        if policy == CONFLICT_OVERWRITE:
            note = "同名将覆盖" if base_target.exists() else ("同源目录" if not out_dir else str(base_target.parent))
            return base_target, note
        note = "⚠ 同名将跳过(E6002)" if base_target.exists() else ("同源目录" if not out_dir else str(base_target.parent))
        return base_target, note

    def _refresh_all_predicted_outputs(self) -> None:
        out_dir = self._output_edit.text().strip() or None
        for row in range(self._table.rowCount()):
            item0 = self._table.item(row, 0)
            if not item0:
                continue
            path = Path(item0.text())
            tf = self._row_target(path)
            status_item = self._table.item(row, 3)
            if status_item and status_item.text().startswith("待转换"):
                try:
                    kind = detect_kind(path, tf)
                    predicted, out_sub = self._predicted_output_for_row(path, kind, out_dir)
                    self._set_item(
                        row, 2, f"（待转换: {predicted.name}）",
                        meta={"display_name": f"预计: {predicted.name}", "subline": out_sub},
                    )
                    if self._table.item(row, 2):
                        self._table.item(row, 2).setToolTip(f"预估产物路径: {predicted}")
                except Exception:
                    pass

    # --- 拖放事件处理（支持窗口与表格整区拖放） ---

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self._table.viewport():
            etype = event.type()
            if etype in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                if event.mimeData().hasUrls() and not self._runner.is_running:
                    event.acceptProposedAction()
                    self._drop_zone.set_drag_over(True)
                    return True
                event.ignore()
                return True
            if etype == QEvent.Type.DragLeave:
                self._drop_zone.set_drag_over(False)
                return False
            if etype == QEvent.Type.Drop:
                self._drop_zone.set_drag_over(False)
                if self._runner.is_running:
                    event.ignore()
                    return True
                paths = [
                    Path(url.toLocalFile())
                    for url in event.mimeData().urls()
                    if url.isLocalFile()
                ]
                if paths:
                    event.acceptProposedAction()
                    self._ingest_paths(paths)
                    return True
        return super().eventFilter(watched, event)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and not self._runner.is_running:
            event.acceptProposedAction()
            self._drop_zone.set_drag_over(True)
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and not self._runner.is_running:
            event.acceptProposedAction()
            self._drop_zone.set_drag_over(True)
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._drop_zone.set_drag_over(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        self._drop_zone.set_drag_over(False)
        if self._runner.is_running:
            event.ignore()
            return
        paths = [
            Path(url.toLocalFile())
            for url in event.mimeData().urls()
            if url.isLocalFile()
        ]
        if paths:
            event.acceptProposedAction()
            self._ingest_paths(paths)

    def _ingest_paths(self, paths: List[Path]) -> None:
        """拖放入口：按递归开关展开文件夹内的可转换文件，文件原样交清单。"""
        recursive = self._recursive_cb.isChecked()
        collected: List[Path] = []
        for path in paths:
            if path.is_dir():
                collected.extend(expand_sources([path], recursive=recursive))
            else:
                collected.append(path)
        if collected:
            self._append([str(path) for path in collected])

    # --- 文件清单管理 ---

    def _target_format(self) -> Optional[str]:
        return self._format_combo.currentData()

    def _on_add_files(self) -> None:
        picked, _ = QFileDialog.getOpenFileNames(self, "添加待转换文件", "", FILE_FILTER)
        if picked:
            self._append(picked)

    def _on_add_folder(self) -> None:
        recursive = self._recursive_cb.isChecked()
        title = "添加文件夹（含子文件夹内的可转换文件）" if recursive else "添加文件夹（一层内的可转换文件）"
        folder = QFileDialog.getExistingDirectory(self, title)
        if folder:
            files = [str(path) for path in expand_sources([folder], recursive=recursive)]
            if not files:
                QMessageBox.information(
                    self,
                    "未发现支持的文档",
                    "所选文件夹内未发现可转换的文档格式。\n支持格式：{0}".format(SUPPORTED_HINT),
                )
                return
            self._append(files)

    def _source_meta(self, path: Path, kind: str, *, encrypted: bool = False) -> Dict[str, str]:
        parts: List[str] = []
        parent_name = path.parent.name or str(path.parent)
        if parent_name:
            parts.append(parent_name)
        try:
            parts.append(format_file_size(path.stat().st_size))
        except OSError:
            pass
        tpl = self._template_path() if kind == "markdown_to_docx" else None
        if direction_requires_word(kind, template_path=tpl, with_toc=self._with_toc.isChecked()):
            parts.append("需本机 Word")
        else:
            parts.append("纯离线")
        if encrypted:
            parts.append("受管密文")
        return {"subline": " · ".join(parts)}

    def _append(self, paths) -> None:
        if len(self._sources) >= 500:
            QMessageBox.warning(self, "数量超出建议上限", "列表中已有 500 个文件，单次批量转换建议不超过 500 个文件。")
            return
        skipped = []
        out_dir = self._output_edit.text().strip() or None
        for raw in paths:
            if len(self._sources) >= 500:
                self._append_log_line("⚠️ 已达到 500 个文件建议上限，其余文件已跳过。", important=True)
                break
            path = Path(raw)
            if not path.is_file():
                continue
            norm_key = _norm_path_key(path)
            if norm_key in self._rows:
                self._append_log_line(f"ℹ️ {path.name}：已在转换列表中，跳过重复添加。")
                continue
            sig_state, sig_msg = inspect_source_signature(path)
            if sig_state == "invalid":
                self._append_log_line(f"⚠️ {path.name}：跳过无效文件（{sig_msg}）", important=True)
                skipped.append(f"{path.name} ({sig_msg})")
                continue
            req_target = self._target_format()
            try:
                kind = detect_kind(path, req_target)
            except UnsupportedConversionError:
                try:
                    kind = detect_kind(path)
                except UnsupportedConversionError:
                    skipped.append(path.name)
                    continue
            supported_targets = {fmt for fmt, _ in available_targets_for(path)}
            if req_target and req_target not in supported_targets:
                self._append_log_line(
                    "ℹ️ {0}：当前转出格式不可用，已按默认方向（{1}）加入。".format(
                        path.name, KIND_LABELS.get(kind, kind)
                    )
                )

            try:
                size = path.stat().st_size
                if size > 500 * 1024 * 1024:
                    self._append_log_line(
                        f"⚠️ {path.name}：文件较大（{format_file_size(size)}），转换可能耗时较长，建议在高级选项中增加超时时间。",
                        important=True,
                    )
            except OSError:
                pass

            row_idx = self._table.rowCount()
            self._rows[str(path)] = row_idx
            self._table.insertRow(row_idx)
            self._sources.append(path)

            size_str = ""
            try:
                size_str = format_file_size(path.stat().st_size)
            except OSError:
                pass
            is_encrypted = sig_state == "encrypted_suspect"
            item0 = QTableWidgetItem(str(path))
            tip0 = f"文件名称：{path.name}\n完整路径：{path}"
            if size_str:
                tip0 += f"\n文件大小：{size_str}"
            item0.setToolTip(tip0)
            item0.setData(_ROLE_META, self._source_meta(path, kind, encrypted=is_encrypted))
            self._table.setItem(row_idx, 0, item0)

            label = KIND_LABELS.get(kind, kind)
            self._set_item(row_idx, 1, label)

            combo = self._create_row_combo(path, kind)
            self._row_combos[str(path)] = combo
            combo_wrap = QWidget(self._table)
            combo_wrap.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            combo_wrap_layout = QHBoxLayout(combo_wrap)
            combo_wrap_layout.setContentsMargins(6, 0, 6, 0)
            combo_wrap_layout.addWidget(combo, 1, Qt.AlignmentFlag.AlignVCenter)
            self._table.setCellWidget(row_idx, 1, combo_wrap)

            predicted, out_sub = self._predicted_output_for_row(path, kind, out_dir)
            self._set_item(
                row_idx, 2, f"（待转换: {predicted.name}）",
                meta={"display_name": f"预计: {predicted.name}", "subline": out_sub},
            )
            if self._table.item(row_idx, 2):
                self._table.item(row_idx, 2).setToolTip(f"预估产物路径: {predicted}")

            if is_encrypted:
                self._encrypted_suspects.add(norm_key)
                if kind in WORD_MODE_BY_KIND:
                    self._append_log_line(
                        f"🔒 {path.name}：疑似受管密文（{sig_msg}），已软放行（Word 方向可尝试透明解密）。"
                    )
                    self._set_item(
                        row_idx, 3, "待转换 · 受管密文", tone="warning",
                        meta={"subline": "Word 可透明解密"},
                    )
                else:
                    self._append_log_line(
                        f"⚠️ {path.name}：文件可能已被加密系统加密（{sig_msg}），纯 Python 离线读取可能失败，建议改用 Word 方向。",
                        important=True,
                    )
                    self._set_item(
                        row_idx, 3, "待转换 · 疑似加密", tone="warning",
                        meta={"subline": "离线读取可能失败"},
                    )
            else:
                self._set_item(row_idx, 3, "待转换")

            actions = _RowActionWidget(path, self._table)
            actions.remove_clicked.connect(self._on_remove_single_row)
            actions.retry_clicked.connect(self._on_retry_single)
            self._row_actions[str(path)] = actions
            self._table.setCellWidget(row_idx, 4, actions)

        self._sync_workspace_state()
        self._refresh_count_status()
        self._log_markdown_summaries()
        self._apply_template_row_labels()
        self._run_button.setEnabled(bool(self._sources))
        self._run_button.setText("开始转换")
        if skipped:
            QMessageBox.warning(
                self,
                "已跳过不支持的文件",
                "当前转出格式下可转换 {0}，以下 {1} 个文件未加入：\n{2}".format(
                    SUPPORTED_HINT,
                    len(skipped),
                    "\n".join(skipped[:10]) + ("\n…" if len(skipped) > 10 else ""),
                ),
            )

    def _create_row_combo(self, path: Path, kind: str) -> QComboBox:
        combo = QComboBox(self._table)
        combo.setProperty("btnRole", "compact")
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        targets = available_targets_for(path)

        current_target_format = self._target_format()
        selected_idx = 0
        for idx, (fmt, lbl) in enumerate(targets):
            combo.addItem(f"转为 {lbl}", fmt)
            if current_target_format and fmt == current_target_format:
                selected_idx = idx

        if targets and selected_idx < len(targets):
            combo.setCurrentIndex(selected_idx)

        combo.currentIndexChanged.connect(lambda _idx, p=path: self._on_row_target_changed(p))
        return combo

    def _on_row_target_changed(self, path: Path) -> None:
        p_str = str(path)
        row = self._rows.get(p_str)
        combo = self._row_combos.get(p_str)
        if row is None or combo is None or row < 0 or row >= self._table.rowCount():
            return
        if combo.currentIndex() < 0:
            return
        target_fmt = combo.currentData()
        try:
            kind = detect_kind(path, target_fmt)
            label = KIND_LABELS[kind]
            self._set_item(row, 1, label)
            item0 = self._table.item(row, 0)
            if item0 is not None:
                is_enc = _norm_path_key(path) in self._encrypted_suspects
                item0.setData(_ROLE_META, self._source_meta(path, kind, encrypted=is_enc))
            out_dir = self._output_edit.text().strip() or None
            predicted, out_sub = self._predicted_output_for_row(path, kind, out_dir)
            self._set_item(
                row, 2, f"（待转换: {predicted.name}）",
                meta={"display_name": f"预计: {predicted.name}", "subline": out_sub},
            )
            if self._table.item(row, 2):
                self._table.item(row, 2).setToolTip(f"预估产物路径: {predicted}")
            self._set_item(row, 3, "待转换", tone="neutral")
            actions = self._row_actions.get(str(path))
            if actions is not None:
                actions.set_status_idle()
            self._last_records = [
                r for r in self._last_records
                if _norm_path_key(getattr(r, "source", "")) != _norm_path_key(path)
            ]
            failed_count = sum(1 for r in self._last_records if not getattr(r, "ok", False))
            if failed_count > 0:
                self._retry_failed_button.setText(f"重试失败项 ({failed_count})")
                self._retry_failed_button.setVisible(True)
            else:
                self._retry_failed_button.setVisible(False)
            self._run_button.setText("开始转换")
            self._refresh_summary_bar()
            self._refresh_advanced_toggle_text()
        except UnsupportedConversionError:
            self._set_item(row, 1, "不支持该转出格式", tone="failure")

    def _log_markdown_summaries(self) -> None:
        from doc_tool.application.markdown_word import (
            markdown_word_summary,
            read_markdown_text,
        )

        for path in self._sources:
            if path.suffix.lower() not in (".md", ".markdown"):
                continue
            norm_key = _norm_path_key(path)
            if norm_key in self._summarized:
                continue
            self._summarized.add(norm_key)
            try:
                summary = markdown_word_summary(read_markdown_text(path))
                self._append_log_line("{0}：{1}。".format(path.name, summary))
                row = self._rows.get(path)
                if row is not None and self._table.item(row, 0):
                    old_meta = dict(self._table.item(row, 0).data(_ROLE_META) or {})
                    old_sub = old_meta.get("subline", "")
                    old_meta["subline"] = f"{old_sub} · {summary}" if old_sub else summary
                    self._table.item(row, 0).setData(_ROLE_META, old_meta)
            except OSError as exc:
                self._append_log_line("{0}：读取失败（{1}）".format(path.name, exc), important=True)
            except TextEncodingError:
                self._append_log_line(
                    "{0}：编码无法识别（E6007），请另存为 UTF-8 后再加入。".format(path.name),
                    important=True,
                )

    def _on_format_changed(self, _index: int) -> None:
        if self._runner.is_running:
            return
        target_fmt = self._target_format()
        out_dir = self._output_edit.text().strip() or None
        any_changed = False
        switched_count = 0
        kept_details: List[str] = []
        for row in range(self._table.rowCount()):
            item0 = self._table.item(row, 0)
            if not item0:
                continue
            path = Path(item0.text())
            combo = self._row_combos.get(str(path))
            if combo is not None:
                idx = combo.findData(target_fmt)
                if idx >= 0:
                    combo.blockSignals(True)
                    combo.setCurrentIndex(idx)
                    combo.blockSignals(False)
                    combo.setToolTip("")
                    switched_count += 1
                else:
                    cur_lbl = TARGET_LABELS.get(combo.currentData(), str(combo.currentData()))
                    req_lbl = TARGET_LABELS.get(target_fmt, str(target_fmt))
                    combo.setToolTip(f"该源文件（{path.suffix}）不支持转为 {req_lbl}，保持为 {cur_lbl}")
                    kept_details.append(f"{path.name} 保持为 {cur_lbl}")
            effective_tf = combo.currentData() if combo else target_fmt
            try:
                kind = detect_kind(path, effective_tf)
                self._set_item(row, 1, KIND_LABELS.get(kind, kind))
                is_enc = _norm_path_key(path) in self._encrypted_suspects
                item0.setData(_ROLE_META, self._source_meta(path, kind, encrypted=is_enc))
                predicted, out_sub = self._predicted_output_for_row(path, kind, out_dir)
                self._set_item(
                    row, 2, f"（待转换: {predicted.name}）",
                    meta={"display_name": f"预计: {predicted.name}", "subline": out_sub},
                )
                if self._table.item(row, 2):
                    self._table.item(row, 2).setToolTip(f"预估产物路径: {predicted}")
                self._set_item(row, 3, "待转换", tone="neutral")
                actions = self._row_actions.get(str(path))
                if actions is not None:
                    actions.set_status_idle()
                any_changed = True
            except UnsupportedConversionError:
                pass

        if any_changed:
            self._last_records = []
            self._retry_failed_button.setVisible(False)
            self._run_button.setText("开始转换")
            self._refresh_count_status()
            self._refresh_summary_bar()
            self._refresh_advanced_toggle_text()

            req_lbl = TARGET_LABELS.get(target_fmt, str(target_fmt))
            if kept_details:
                preview = "；".join(kept_details[:2]) + (" 等" if len(kept_details) > 2 else "")
                self._feedback_label.setText(
                    f"已将 {switched_count} 个文件切换为 {req_lbl}；{len(kept_details)} 个文件不支持该目标格式（{preview}）。"
                )
                self._feedback_banner.setVisible(True)
            else:
                self._feedback_banner.setVisible(False)

    def _on_output_dir_changed(self, _text: str) -> None:
        self._refresh_all_predicted_outputs()

    def _set_controls_enabled(self, enabled: bool) -> None:
        self._drop_zone.set_interactive(enabled)
        self._add_files_btn.setEnabled(enabled)
        self._add_folder_btn.setEnabled(enabled)
        self._remove_btn.setEnabled(enabled)
        self._clear_btn.setEnabled(enabled)
        self._format_combo.setEnabled(enabled)
        self._output_edit.setEnabled(enabled)
        self._output_browse_btn.setEnabled(enabled)
        self._conflict_combo.setEnabled(enabled)
        self._overwrite.setEnabled(enabled)
        self._with_toc.setEnabled(enabled)
        self._pages_edit.setEnabled(enabled)
        self._timeout.setEnabled(enabled)
        self._template_edit.setEnabled(enabled)
        self._template_browse_btn.setEnabled(enabled)
        self._style_map_btn.setEnabled(enabled and bool(self._template_edit.text().strip()))
        for combo in self._row_combos.values():
            combo.setEnabled(enabled)
        for actions in self._row_actions.values():
            actions.set_running(not enabled)

    def _on_remove_selected(self) -> None:
        if self._runner.is_running:
            return
        rows = sorted({index.row() for index in self._table.selectedIndexes()}, reverse=True)
        for row in rows:
            item0 = self._table.item(row, 0)
            if item0:
                p_str = item0.text()
                combo = self._row_combos.pop(p_str, None)
                if combo is not None:
                    try:
                        combo.deleteLater()
                    except Exception:
                        pass
                actions = self._row_actions.pop(p_str, None)
                if actions is not None:
                    try:
                        actions.deleteLater()
                    except Exception:
                        pass
            self._table.removeRow(row)
        self._rebuild_rows()

    def _on_remove_single_row(self, path: Path) -> None:
        if self._runner.is_running:
            return
        p_str = str(path)
        row = self._rows.get(p_str)
        if row is not None:
            combo = self._row_combos.pop(p_str, None)
            if combo is not None:
                try:
                    combo.deleteLater()
                except Exception:
                    pass
            actions = self._row_actions.pop(p_str, None)
            if actions is not None:
                try:
                    actions.deleteLater()
                except Exception:
                    pass
            self._table.removeRow(row)
            self._rebuild_rows()

    def _on_clear(self) -> None:
        if self._runner.is_running:
            return
        for w in list(self._row_combos.values()):
            try:
                w.deleteLater()
            except Exception:
                pass
        for w in list(self._row_actions.values()):
            try:
                w.deleteLater()
            except Exception:
                pass
        self._table.setRowCount(0)
        self._sources = []
        self._rows = _NormalizedPathDict()
        self._row_combos = _NormalizedPathDict()
        self._row_actions = _NormalizedPathDict()
        self._last_records = []
        self._summarized = set()
        self._encrypted_suspects = set()
        self._details.clear()
        self._log_unread_count = 0
        self._log_unread_badge.setVisible(False)
        self._run_button.setEnabled(False)
        self._run_button.setText("开始转换")
        self._retry_failed_button.setVisible(False)
        self._open_output_button.setEnabled(False)
        self._sync_workspace_state()
        self._set_status("就绪。", "neutral")

    def _rebuild_rows(self) -> None:
        old_combos = _NormalizedPathDict(self._row_combos)
        old_actions = _NormalizedPathDict(self._row_actions)
        self._rows = _NormalizedPathDict()
        self._sources = []
        self._row_combos = _NormalizedPathDict()
        self._row_actions = _NormalizedPathDict()
        for row in range(self._table.rowCount()):
            path_str = self._table.item(row, 0).text()
            self._rows[path_str] = row
            self._sources.append(Path(path_str))
            if path_str in old_combos:
                self._row_combos[path_str] = old_combos[path_str]
            if path_str in old_actions:
                self._row_actions[path_str] = old_actions[path_str]

        active_keys = {_norm_path_key(path) for path in self._sources}
        self._summarized &= active_keys
        self._encrypted_suspects &= active_keys
        self._last_records = [
            r for r in self._last_records
            if _norm_path_key(getattr(r, "source", "")) in active_keys
        ]
        failed_count = sum(1 for r in self._last_records if not getattr(r, "ok", False))
        if failed_count > 0:
            self._retry_failed_button.setText(f"重试失败项 ({failed_count})")
            self._retry_failed_button.setVisible(True)
        else:
            self._retry_failed_button.setVisible(False)
        self._sync_workspace_state()
        self._refresh_count_status()
        self._run_button.setEnabled(bool(self._sources))

    def _refresh_count_status(self) -> None:
        if self._runner.is_running:
            return
        if self._sources:
            self._set_status("已选 {0} 个文件，点击「开始转换」处理。".format(len(self._sources)), "neutral")
        else:
            self._set_status("就绪。", "neutral")

    def _on_choose_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if folder:
            self._output_edit.setText(folder)

    # --- 模板填充（Word 底模） ---

    def _on_choose_template(self) -> None:
        picked, _ = QFileDialog.getOpenFileName(
            self, "选择 Word 底模（模板填充）", "", "Word 文档 (*.docx)"
        )
        if picked:
            self._template_edit.setText(picked)

    def _template_path(self) -> Optional[Path]:
        text = self._template_edit.text().strip()
        return Path(text) if text else None

    def _apply_template_row_labels(self) -> None:
        has_template = bool(self._template_edit.text().strip())
        for path_str, combo in self._row_combos.items():
            index = combo.findData(TARGET_DOCX)
            if index < 0:
                continue
            if Path(path_str).suffix.lower() in MARKDOWN_SUFFIXES:
                combo.setItemText(
                    index, "转为 Word 文档（模板填充）" if has_template else "转为 Word 文档"
                )

    def _on_template_changed(self, text: str) -> None:
        self._style_map_btn.setEnabled(bool(text.strip()))
        self._template_style_map = None
        self._parsed_template_styles = None
        self._parsed_template_source = None
        self._apply_template_row_labels()
        self._refresh_summary_bar()
        self._refresh_advanced_toggle_text()
        template = self._template_path()
        if template is None:
            return
        if not template.is_file():
            self._append_log_line("⚠️ 底模文件不存在：{0}".format(template), important=True)
            return
        try:
            styles = parse_template_styles(template)
        except Exception as exc:
            self._append_log_line("⚠️ 底模无法解析：{0}".format(exc), important=True)
            return
        self._parsed_template_styles = styles
        self._parsed_template_source = str(template)
        from doc_tool.application.template_fill import save_last_template

        save_last_template(str(template))
        if styles.raw_heading_styles:
            levels = "、".join(
                "{0} 级→{1}".format(level, style_id)
                for level, style_id in sorted(styles.raw_heading_styles.items())
            )
            self._append_log_line(
                "✓ 底模样式解析成功：标题 {0}；正文样式：{1}。".format(
                    levels, styles.body_style or "（默认正文）"
                )
            )
        else:
            self._append_log_line(
                "⚠️ 底模未识别到标题样式：开始转换时会先弹出「样式映射」，也可点击「样式映射…」手动指定。",
                important=True,
            )

    def _md_to_docx_sources(self, sources: List[Path]) -> List[Path]:
        result: List[Path] = []
        for path in sources:
            if path.suffix.lower() not in MARKDOWN_SUFFIXES:
                continue
            combo = self._row_combos.get(str(path))
            tf = combo.currentData() if combo else self._target_format()
            if tf == TARGET_DOCX:
                result.append(path)
        return result

    def _on_open_style_map(self) -> None:
        template = self._template_path()
        if template is None:
            return
        if (
            self._parsed_template_styles is None
            or self._parsed_template_source != str(template)
        ):
            try:
                styles = parse_template_styles(template)
            except Exception as exc:
                QMessageBox.warning(self, "样式映射", "底模无法解析：{0}".format(exc))
                return
            self._parsed_template_styles = styles
            self._parsed_template_source = str(template)
        styles = self._parsed_template_styles
        if not styles.paragraph_styles:
            QMessageBox.information(
                self, "样式映射", "该模板没有可映射的段落样式。"
            )
            return
        preset = dict(self._template_style_map or {})
        if not preset:
            preset = {
                style_id: level
                for level, style_id in styles.raw_heading_styles.items()
            }
        dialog = TemplateStyleMapDialog(styles.paragraph_styles, preset, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._template_style_map = dialog.mapping()
            if self._template_style_map:
                self._append_log_line(
                    "✓ 已设置标题样式映射（{0} 个样式），仅对本次转换生效。".format(
                        len(self._template_style_map)
                    )
                )

    def _ensure_template_ready_for_run(self, active_sources: List[Path]) -> bool:
        template = self._template_path()
        if template is None:
            return True
        if not self._md_to_docx_sources(active_sources):
            return True
        styles = self._parsed_template_styles
        if styles is None:
            try:
                styles = parse_template_styles(template)
                self._parsed_template_styles = styles
            except Exception as exc:
                QMessageBox.warning(
                    self,
                    "模板填充",
                    "底模无法解析，本次转换将按原链路尝试或失败：\n{0}".format(exc),
                )
                return True
        if not styles.raw_heading_styles and not self._template_style_map:
            QMessageBox.information(
                self,
                "模板填充",
                "该底模未识别出标题样式，需要先完成「样式映射」才能按模板填充。",
            )
            self._on_open_style_map()
            if not self._template_style_map:
                self._append_log_line("✗ 未完成样式映射，已取消本次转换。", important=True)
                return False
        return True

    def _set_item(
        self,
        row: int,
        column: int,
        text: str,
        tone: Optional[str] = None,
        meta: Optional[Dict[str, str]] = None,
    ) -> None:
        item = QTableWidgetItem(text)
        item.setToolTip(text)
        item.setData(_ROLE_TONE, tone)
        if meta is not None:
            item.setData(_ROLE_META, meta)
        colors = semantic_colors(QApplication.instance())
        if column == 1:
            # 方向列由 QComboBox 承载视觉显示，隐藏底层 item 文字避免透出重影，同时保留 item.text() 契约
            item.setForeground(QColor(0, 0, 0, 0))
        elif tone and tone in colors:
            item.setForeground(QColor(colors[tone]))
        self._table.setItem(row, column, item)

    def _set_row_running_highlight(self, path: Optional[Path], active: bool) -> None:
        if path is None:
            return
        row = self._rows.get(path)
        if row is None or row < 0 or row >= self._table.rowCount():
            return
        for col in range(self._table.columnCount()):
            item = self._table.item(row, col)
            if item is not None:
                item.setData(_ROLE_RUNNING, bool(active))
        self._table.viewport().update()

    def _on_theme_changed(self, _dark: bool) -> None:
        if self._closing:
            return
        colors = semantic_colors(QApplication.instance())
        default_brush = self._table.palette().text()
        for row in range(self._table.rowCount()):
            for col in range(self._table.columnCount()):
                item = self._table.item(row, col)
                if item is None:
                    continue
                tone = item.data(_ROLE_TONE)
                if tone and tone in colors:
                    item.setForeground(QColor(colors[tone]))
                elif tone is None:
                    item.setForeground(default_brush)
        self._table.viewport().update()

    def _set_status(self, text: str, tone: str = "neutral") -> None:
        self._status.setText(text)
        self._status.setProperty("statusTone", tone)
        self._status.style().unpolish(self._status)
        self._status.style().polish(self._status)

    # --- 转换编排与执行 ---

    def _batch_requires_word(
        self,
        sources: List[Path],
        target_format_map: Dict[Path, Optional[str]],
        template_path: Optional[Path],
    ) -> bool:
        with_toc = self._with_toc.isChecked()
        for path in sources:
            tf = target_format_map.get(path)
            try:
                kind = detect_kind(path, tf)
            except UnsupportedConversionError:
                continue
            row_tpl = template_path if kind == "markdown_to_docx" else None
            if direction_requires_word(kind, template_path=row_tpl, with_toc=with_toc):
                return True
        return False

    def _on_run(
        self,
        targets_to_run: Optional[List[Path]] = None,
        *,
        conflict_policy_override: Optional[str] = None,
        timeout_override: Optional[float] = None,
    ) -> None:
        """开始转换：防抖、校验、收集行级目标格式与冲突策略并投递任务。"""
        if isinstance(targets_to_run, bool):
            targets_to_run = None
        now = time.monotonic()
        if now - self._last_run_time < 0.5:
            return

        if self._runner.is_running:
            return

        active_sources = list(targets_to_run) if targets_to_run is not None else list(self._sources)
        if not active_sources:
            QMessageBox.information(self, "开始转换", "请先添加要转换的文件。")
            return

        target_format_map = {}
        for path in active_sources:
            combo = self._row_combos.get(str(path))
            tf = combo.currentData() if combo else self._target_format()
            target_format_map[path] = tf

        template_path = self._template_path()
        uses_word = self._batch_requires_word(active_sources, target_format_map, template_path)
        if uses_word and self._busy_check is not None and self._busy_check():
            QMessageBox.warning(
                self, "开始转换", "主窗口已有 Word 任务正在运行，请等待其完成后再进行需要 Word 的互转。"
            )
            return

        output_dir = self._output_edit.text().strip() or None
        if output_dir:
            try:
                out_p = Path(output_dir)
                if out_p.is_file():
                    QMessageBox.warning(self, "输出目录无效", "指定的输出目录是一个已有文件，请输入有效的文件夹路径。")
                    return
                out_p.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(self, "输出目录无效", f"无法创建或访问输出目录：\n{exc}\n请检查路径格式与写入权限。")
                return
        requested = float(timeout_override if timeout_override is not None else self._timeout.value())
        timeout = requested if requested > 0 else None
        pages_text = self._pages_edit.text().strip() or None
        try:
            parse_page_range(pages_text)
        except PageRangeError:
            QMessageBox.warning(
                self,
                "开始转换",
                "页范围格式不正确：请填「1-5」或「3」（1 起，起始页不大于结束页），"
                "留空表示全部页面。",
            )
            return

        global_target = self._target_format()
        if all(tf == global_target for tf in target_format_map.values()):
            effective_target = global_target
        else:
            effective_target = target_format_map

        if not self._ensure_template_ready_for_run(active_sources):
            return

        policy = conflict_policy_override or self._conflict_policy()
        overwrite_flag = policy == CONFLICT_OVERWRITE

        self._current_run_sources = active_sources
        self._current_run_uses_word = uses_word
        per_file = requested or max(
            self._estimate_timeout(path, self._row_target(path)) for path in active_sources
        )
        started = self._runner.start(
            TaskSpec(
                name="convert",
                target=convert_paths,
                args=(list(active_sources), output_dir),
                kwargs={
                    "overwrite": overwrite_flag,
                    "conflict_policy": policy,
                    "target_format": effective_target,
                    "with_toc": self._with_toc.isChecked(),
                    "page_range": pages_text,
                    "timeout_seconds": timeout,
                    "template_path": template_path,
                    "template_style_map": self._template_style_map,
                },
                timeout_seconds=per_file * (len(active_sources) + 1) + 60,
            ),
            on_event=self._on_task_event,
            on_done=self._on_done,
        )
        if not started:
            QMessageBox.warning(self, "开始转换", "已有转换任务正在运行。")
            return

        self._last_run_time = time.monotonic()
        self._run_state = "running"
        self._run_completed_records = {}
        self._active_row_source = None
        self._active_stage_name = ""
        self._active_stage_detail = ""
        self._active_row_started_at = 0.0
        self._cancel_mode = "cancel"
        self._cancel_button.setText("取消")
        self._force_kill_timer.stop()

        if targets_to_run is None:
            self._details.clear()
            self._log_unread_count = 0
            self._log_unread_badge.setVisible(False)
        else:
            self._append_log_line("\n—— 开始重试 " + str(len(active_sources)) + " 个文件 ——")

        self._retry_failed_button.setVisible(False)

        for src in active_sources:
            path_str = str(src)
            row = self._rows.get(path_str)
            if row is not None:
                self._set_row_running_highlight(Path(path_str), False)
                self._set_item(row, 3, "排队中", tone="neutral")
                combo = self._row_combos.get(path_str)
                tf = combo.currentData() if combo else self._target_format()
                try:
                    kind = detect_kind(Path(path_str), tf)
                    predicted, out_sub = self._predicted_output_for_row(Path(path_str), kind, output_dir)
                    self._set_item(
                        row, 2, f"（待转换: {predicted.name}）",
                        meta={"display_name": f"预计: {predicted.name}", "subline": out_sub},
                    )
                    self._table.item(row, 2).setToolTip(f"预估产物路径: {predicted}")
                except Exception:
                    pass

        self._progress.setRange(0, max(1, len(active_sources)))
        self._progress.setValue(0)
        self._progress.setVisible(True)
        self._set_controls_enabled(False)
        self._open_output_button.setEnabled(False)
        self._run_button.setEnabled(False)
        self._cancel_button.setEnabled(True)
        status_hint = (
            "转换中…（Word 在后台运行，可最小化或继续使用主窗口）"
            if uses_word
            else "离线转换中…（纯 Python 本地处理，可继续使用主窗口）"
        )
        self._set_status(status_hint, "warning")
        self._timer.start()
        self._stopwatch_timer.start()

    def _row_target(self, path: Path) -> Optional[str]:
        combo = self._row_combos.get(str(path))
        return combo.currentData() if combo is not None else self._target_format()

    def _estimate_timeout(self, path: Path, target_format: Optional[str] = None) -> float:
        target = target_format if target_format is not None else self._row_target(path)
        try:
            return float(default_timeout_for(detect_kind(path, target)))
        except UnsupportedConversionError:
            return float(default_timeout_for("docx_to_pdf"))

    def _stage_display_text(self, stage_name: str, detail: str, elapsed_s: int) -> Tuple[str, str]:
        label = STAGE_LABELS.get(stage_name, stage_name) or "转换中"
        top = f"🔄 {label} {elapsed_s}s" if elapsed_s > 0 else f"🔄 {label}…"
        return top, detail

    def _on_stopwatch_tick(self) -> None:
        if self._closing or self._run_state != "running" or self._active_row_source is None:
            return
        row = self._rows.get(self._active_row_source)
        if row is None or row >= self._table.rowCount():
            return
        elapsed = int(max(0.0, time.monotonic() - self._active_row_started_at))
        top, sub = self._stage_display_text(
            self._active_stage_name or "process",
            self._active_stage_detail,
            elapsed,
        )
        self._set_item(row, 3, top, tone="warning", meta={"subline": sub} if sub else None)

    def _on_progress(self, done: int, total: int, record) -> None:
        if self._closing:
            return
        self._run_completed_records[_norm_path_key(record.source)] = record
        if self._active_row_source is not None and _norm_path_key(self._active_row_source) == _norm_path_key(record.source):
            self._set_row_running_highlight(self._active_row_source, False)
            self._active_row_source = None

        self._progress.setRange(0, max(1, total))
        self._progress.setValue(done)
        self._progress.setFormat(f"%v / %m ({int(done / max(1, total) * 100)}%)")

        row = self._rows.get(str(record.source))
        if record.ok:
            text = "{0} · {1:.1f}s".format(record.status, record.elapsed_seconds)
            tone = "success"
            sub_note = getattr(record, "note", "") or getattr(record, "detail", "") or ""
            tip = f"转换成功\n耗时：{record.elapsed_seconds:.2f} 秒\n产物路径：{record.target}"
        else:
            tone = "failure"
            short_title, guide = error_resolution_guide(record.error_code, record.detail)
            if record.error_code:
                text = f"{record.error_code} · {short_title}"
            else:
                text = f"失败 · {short_title}"
            sub_note = guide
            tip = f"状态：转换失败\n错误码：{record.error_code or '无'}\n详情：{record.detail or record.reason}\n💡 解决指引：{guide}"

        if row is not None and row < self._table.rowCount():
            self._set_row_running_highlight(Path(record.source), False)
            self._set_item(
                row, 3, text, tone=tone,
                meta={"subline": sub_note} if sub_note else None,
            )
            if self._table.item(row, 3):
                self._table.item(row, 3).setToolTip(tip)
            target_str = str(record.target) if record.target.name else "（未生成）"
            out_meta = (
                {"display_name": record.target.name, "subline": str(record.target.parent)}
                if record.target.name
                else {"display_name": "（未生成）", "subline": ""}
            )
            self._set_item(row, 2, target_str, meta=out_meta)
            if self._table.item(row, 2) and record.target.name:
                self._table.item(row, 2).setToolTip(f"产物完整路径: {record.target}")

            actions = self._row_actions.get(str(record.source))
            if actions is not None:
                actions.set_running(False)
                if record.ok:
                    actions.set_status_succeeded(record.target)
                else:
                    actions.set_status_failed()

        self._log_record(record)
        if self._run_state in ("idle", "running"):
            self._set_status("转换中… {0}/{1}".format(done, total), "warning")

    def _log_record(self, record) -> None:
        line = "{0}  {1} → {2}".format(
            "✓" if record.ok else "✗", record.source.name, record.target.name or "（未生成）"
        )
        if not record.ok:
            line += "  [{0}] {1}".format(record.error_code or "?", record.detail)
            desc, guide = error_resolution_guide(record.error_code, record.detail)
            line += f"\n    💡 解决指引: {guide}"
        self._append_log_line(line, important=not record.ok)
        if getattr(record, "note", None):
            self._append_log_line("    {0}".format(record.note), important=True)

    def _on_cancel_or_force_abort(self) -> None:
        if self._cancel_mode == "force":
            killed = self._runner.force_abort()
            self._cancel_button.setEnabled(False)
            self._set_status(
                "已强制中止专用 Word 实例，正在等待回收…" if killed else "已发送中止请求，正在等待回收…",
                "warning",
            )
            return
        self._on_cancel()

    def _on_cancel(self) -> None:
        self._run_state = "cancelling"
        self._runner.cancel()
        self._cancel_button.setEnabled(False)
        self._set_status("正在取消：当前文件的 Word 调用会先跑完。", "warning")
        if self._current_run_uses_word:
            self._force_kill_timer.start()

    def _on_cancel_grace_elapsed(self) -> None:
        if self._closing or not self._runner.is_running:
            return
        self._cancel_mode = "force"
        self._cancel_button.setText("强制中止 Word")
        self._cancel_button.setEnabled(True)
        self._set_status("Word 仍在响应中；可继续等待或点击「强制中止 Word」结束专用实例。", "warning")

    def _on_task_event(self, event: TaskEvent) -> None:
        if self._closing:
            return
        if event.run_id and self._runner.active_run_id and event.run_id != self._runner.active_run_id:
            return
        if event.kind == "stage":
            metrics = event.metrics or {}
            if event.stage == "file_started":
                src = metrics.get("source")
                if src is not None and self._run_state == "running":
                    if self._active_row_source is not None:
                        self._set_row_running_highlight(self._active_row_source, False)
                    self._active_row_source = Path(src)
                    self._active_stage_name = "start"
                    self._active_stage_detail = ""
                    self._active_row_started_at = time.monotonic()
                    self._set_row_running_highlight(self._active_row_source, True)
                    row = self._rows.get(src)
                    if row is not None and row < self._table.rowCount():
                        self._set_item(row, 3, "转换中…", tone="warning")
            elif event.stage == "file_stage":
                src = metrics.get("source")
                if src is not None and self._run_state == "running":
                    stage_name = str(metrics.get("stage") or "process")
                    stage_detail = str(metrics.get("detail") or "")
                    self._active_row_source = Path(src)
                    self._active_stage_name = stage_name
                    self._active_stage_detail = stage_detail
                    if self._active_row_started_at <= 0.0:
                        self._active_row_started_at = time.monotonic()
                    elapsed = int(max(0.0, time.monotonic() - self._active_row_started_at))
                    row = self._rows.get(src)
                    if row is not None and row < self._table.rowCount():
                        top, sub = self._stage_display_text(stage_name, stage_detail, elapsed)
                        self._set_item(
                            row, 3, top, tone="warning",
                            meta={"subline": sub} if sub else None,
                        )
            elif event.stage == "file_done":
                record = metrics.get("record")
                if record is not None:
                    self._on_progress(
                        int(metrics.get("done", 0)),
                        int(metrics.get("total", 1)),
                        record,
                    )
        elif event.kind == "failed" and event.error_code == ERR_WATCHDOG_TIMEOUT:
            self._append_log_line("转换任务超时，已停止界面跟踪；后台 Word 进程可能仍在回收。", important=True)

    def _poll(self) -> None:
        if self._closing:
            self._timer.stop()
            self._stopwatch_timer.stop()
            return
        self._runner.poll()
        if not self._runner.is_running:
            self._timer.stop()
            self._stopwatch_timer.stop()

    def _merge_records(self, incoming_records: List[object]) -> None:
        new_records_by_source = {}
        for i, r in enumerate(incoming_records):
            src = getattr(r, "source", None)
            key = _norm_path_key(src) if src is not None else f"__rec_{i}"
            new_records_by_source[key] = r
        merged_records = []
        seen_sources = set()
        for old_rec in self._last_records:
            src = getattr(old_rec, "source", None)
            key = _norm_path_key(src) if src is not None else ""
            if key in new_records_by_source:
                merged_records.append(new_records_by_source[key])
                seen_sources.add(key)
            else:
                merged_records.append(old_rec)
                if key:
                    seen_sources.add(key)
        for i, r in enumerate(incoming_records):
            src = getattr(r, "source", None)
            key = _norm_path_key(src) if src is not None else f"__rec_{i}"
            if key not in seen_sources:
                merged_records.append(r)
                seen_sources.add(key)
        self._last_records = merged_records

    def _on_done(self, result) -> None:
        if self._closing:
            return
        self._run_state = "done"
        self._stopwatch_timer.stop()
        self._force_kill_timer.stop()
        self._cancel_mode = "cancel"
        self._cancel_button.setText("取消")
        if self._active_row_source is not None:
            self._set_row_running_highlight(self._active_row_source, False)
            self._active_row_source = None

        self._set_controls_enabled(True)
        self._run_button.setEnabled(bool(self._sources))
        self._cancel_button.setEnabled(False)
        self._progress.setVisible(False)

        if result is None:
            self._set_status("转换未正常结束（可能发生看门狗超时或后台异常终止），请查看日志。", "failure")
            active_set = list(getattr(self, "_current_run_sources", None) or self._sources)
            out_dir = self._output_edit.text().strip() or None
            timeout_records: List[object] = []
            for idx, src in enumerate(active_set):
                norm_key = _norm_path_key(src)
                completed = self._run_completed_records.get(norm_key)
                if completed is not None:
                    timeout_records.append(completed)
                    continue
                tf = self._row_target(Path(src))
                try:
                    kind = detect_kind(Path(src), tf)
                    pred = target_for(Path(src), kind, out_dir)
                except Exception:
                    kind = ""
                    pred = Path("")
                timeout_records.append(
                    ConversionRecord(
                        source=Path(src),
                        target=pred,
                        kind=kind,
                        position=idx,
                        ok=False,
                        reason="timeout",
                        detail="任务超时或异常终止",
                        error_code="E6004",
                    )
                )
                row = self._rows.get(src)
                if row is not None:
                    self._set_row_running_highlight(Path(src), False)
                    curr_item = self._table.item(row, 3)
                    if curr_item and (
                        curr_item.text() in ("待转换", "排队中")
                        or curr_item.text().startswith(("待转换", "转换中", "🔄"))
                    ):
                        self._set_item(row, 3, "E6004 · 任务超时或异常终止", tone="failure")
                    actions = self._row_actions.get(src)
                    if actions is not None:
                        actions.set_status_failed()
            self._merge_records(timeout_records)
            self._open_output_button.setEnabled(
                any(getattr(r, "ok", False) for r in self._last_records)
                or bool(self._output_edit.text().strip())
            )
            failed_count = sum(1 for r in self._last_records if not getattr(r, "ok", False))
            if failed_count > 0:
                self._retry_failed_button.setText(f"重试失败项 ({failed_count})")
                self._retry_failed_button.setVisible(True)
            else:
                self._retry_failed_button.setVisible(False)
            self._refresh_summary_bar()
            return

        self._merge_records(list(result.records))
        new_keys = {
            _norm_path_key(getattr(r, "source", ""))
            for r in result.records
            if getattr(r, "source", None) is not None
        }

        if getattr(result, "cancelled", False):
            active_set = getattr(self, "_current_run_sources", self._sources)
            for src in active_set:
                src_str = str(src)
                if _norm_path_key(src_str) not in new_keys:
                    row = self._rows.get(src_str)
                    if row is not None:
                        self._set_row_running_highlight(Path(src_str), False)
                        self._set_item(row, 3, "已取消", tone="neutral")
                    actions = self._row_actions.get(src_str)
                    if actions is not None:
                        actions.set_status_idle()

        succeeded_dirs = sorted(
            {record.target.parent for record in self._last_records if record.ok and record.target.parent.is_dir()}
        )
        self._open_output_button.setEnabled(bool(succeeded_dirs) or bool(self._output_edit.text().strip()))

        failed_count = sum(1 for r in self._last_records if not r.ok)
        if failed_count > 0:
            self._retry_failed_button.setText(f"重试失败项 ({failed_count})")
            self._retry_failed_button.setVisible(True)
        else:
            self._retry_failed_button.setVisible(False)

        total_count = len(self._last_records)
        succeeded_count = sum(1 for r in self._last_records if r.ok)

        batch_summary = f"成功 {succeeded_count} 个，失败 {failed_count} 个。"
        error_codes = sorted({r.error_code for r in self._last_records if not r.ok and getattr(r, "error_code", None)})
        if error_codes:
            batch_summary += f" 涉及错误码：{'、'.join(error_codes)}。"

        if getattr(result, "cancelled", False):
            self._set_status(f"转换已取消。已完成 {succeeded_count}/{total_count} 项。", "warning")
        elif failed_count == 0 and total_count > 0:
            self._set_status(batch_summary + " 双击列表行可打开对应输出文件夹。", "success")
            self._run_button.setText("重新转换全部")
        else:
            self._set_status(batch_summary, "failure" if failed_count else "neutral")

        pending = [record for record in self._last_records if record.ok and record.note]
        if pending:
            self._append_log_line("—— 结构核验 ——", important=True)
            for record in pending:
                self._append_log_line(
                    "{0}: {1}".format(record.target.name, record.note),
                    important=True,
                )
        self._refresh_summary_bar()

    def _on_retry_failed(self) -> None:
        if self._runner.is_running or not self._last_records:
            return
        failed_sources = [r.source for r in self._last_records if not r.ok]
        if not failed_sources:
            return
        self._on_run(targets_to_run=failed_sources)

    def _on_retry_single(self, path: Path) -> None:
        if self._runner.is_running:
            return
        self._on_run(targets_to_run=[path])

    def _on_open_output_folder(self) -> None:
        dirs = sorted(
            {record.target.parent for record in self._last_records if record.ok and record.target.parent.is_dir()}
        )
        if dirs:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dirs[0])))
            return
        out_text = self._output_edit.text().strip()
        if out_text:
            out_dir = Path(out_text)
            if out_dir.is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(out_dir)))
                return
        QMessageBox.information(
            self,
            "打开输出文件夹",
            "未找到可访问的输出文件夹，请确认转换已成功生成产物或指定的输出目录存在。",
        )

    def _record_for_source(self, source: Path) -> Optional[object]:
        key = _norm_path_key(source)
        for rec in self._last_records:
            src = getattr(rec, "source", None)
            if src is not None and _norm_path_key(src) == key:
                return rec
        return None

    def _on_table_context_menu(self, pos) -> None:
        item = self._table.itemAt(pos)
        if item is None:
            return
        row = item.row()
        item0 = self._table.item(row, 0)
        if item0 is None:
            return
        source = Path(item0.text())
        record = self._record_for_source(source)
        target_path: Optional[Path] = None
        if record is not None and getattr(record, "ok", False) and getattr(record, "target", None):
            target_path = Path(record.target)
        else:
            item2 = self._table.item(row, 2)
            if item2:
                txt = item2.text().strip()
                if txt and not txt.startswith(("（", "(")):
                    candidate = Path(txt)
                    if candidate.is_absolute():
                        target_path = candidate

        menu = QMenu(self)
        if target_path and target_path.is_file():
            act_open = QAction("打开产物文件", menu)
            act_open.triggered.connect(lambda _c=False, p=target_path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
            menu.addAction(act_open)

            act_copy = QAction("复制产物路径", menu)
            act_copy.triggered.connect(lambda _c=False, p=target_path: QApplication.clipboard().setText(str(p)) if QApplication.clipboard() else None)
            menu.addAction(act_copy)

        folder = target_path.parent if target_path else source.parent
        if folder.is_dir():
            act_dir = QAction("打开所在文件夹", menu)
            act_dir.triggered.connect(lambda _c=False, d=folder: QDesktopServices.openUrl(QUrl.fromLocalFile(str(d))))
            menu.addAction(act_dir)

        preview_target = target_path if (target_path and target_path.is_file() and target_path.suffix.lower() in (".html", ".htm", ".md")) else (
            source if source.suffix.lower() in (".html", ".htm", ".md") else None
        )
        if preview_target is not None:
            act_preview = QAction("预览 HTML / Markdown", menu)
            act_preview.triggered.connect(lambda _c=False, p=preview_target: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
            menu.addAction(act_preview)

        menu.addSeparator()
        if self._on_import_project is not None:
            import_candidate = target_path if (target_path and target_path.is_file() and target_path.suffix.lower() in (".docx", ".doc", ".md", ".markdown")) else (
                source if source.suffix.lower() in (".docx", ".doc", ".md", ".markdown") else None
            )
            if import_candidate is not None:
                act_imp = QAction("导入为项目…", menu)
                act_imp.triggered.connect(lambda _c=False, p=import_candidate: self._on_import_project([p]))
                menu.addAction(act_imp)

        if self._on_send_to_pdf_toolbox is not None:
            pdf_candidate = target_path if (target_path and target_path.is_file() and target_path.suffix.lower() == ".pdf") else (
                source if source.suffix.lower() == ".pdf" else None
            )
            if pdf_candidate is not None:
                act_pdf = QAction("送入 PDF 工具箱…", menu)
                act_pdf.triggered.connect(lambda _c=False, p=pdf_candidate: self._on_send_to_pdf_toolbox([p]))
                menu.addAction(act_pdf)

        if not self._runner.is_running:
            menu.addSeparator()
            if record is not None and not getattr(record, "ok", True):
                act_rename = QAction("改名重试（自动避让同名）", menu)
                act_rename.triggered.connect(
                    lambda _c=False, p=source: self._on_run([p], conflict_policy_override=CONFLICT_RENAME)
                )
                menu.addAction(act_rename)

                act_overwrite = QAction("覆盖重试", menu)
                act_overwrite.triggered.connect(
                    lambda _c=False, p=source: self._on_run([p], conflict_policy_override=CONFLICT_OVERWRITE)
                )
                menu.addAction(act_overwrite)

                cur_timeout = max(600.0, float(self._timeout.value() or 300.0) * 2.0)
                act_timeout = QAction(f"调大超时重试（{int(cur_timeout)}s）", menu)
                act_timeout.triggered.connect(
                    lambda _c=False, p=source, t=cur_timeout: self._on_run([p], timeout_override=t)
                )
                menu.addAction(act_timeout)

            act_retry = QAction("重新转换此文件", menu)
            act_retry.triggered.connect(lambda _c=False, p=source: self._on_retry_single(p))
            menu.addAction(act_retry)

            act_remove = QAction("从列表移除", menu)
            act_remove.triggered.connect(lambda _c=False, p=source: self._on_remove_single_row(p))
            menu.addAction(act_remove)

        menu.exec(self._table.viewport().mapToGlobal(pos))

    def _on_row_double_clicked(self, row: int, column: int) -> None:
        if column in (1, 4):
            return
        item = self._table.item(row, 2)
        if item is None:
            return
        text = item.text().strip()
        if not text or text.startswith(("（", "(", "【", "[", "—")):
            return
        target = Path(text)
        if not target.is_absolute():
            return
        folder = target.parent
        if target.suffix and folder.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                if self._run_button.isEnabled() and not self._runner.is_running:
                    self._on_run()
                    return
            super().keyPressEvent(event)
            return
        elif event.key() == Qt.Key.Key_Escape:
            if self._runner.is_running:
                self._on_cancel()
                return
        elif event.key() == Qt.Key.Key_Delete:
            if not self._runner.is_running:
                focus = self.focusWidget()
                in_table = (
                    (focus is None and bool(self._table.selectedIndexes()))
                    or (focus is not None and (focus is self._table or self._table.isAncestorOf(focus)))
                )
                if in_table:
                    self._on_remove_selected()
                    return
        super().keyPressEvent(event)

    def _save_prefs(self) -> None:
        save_convert_prefs(
            ConvertPrefs(
                output_dir=self._output_edit.text().strip(),
                conflict_policy=self._conflict_policy(),
                target_format=str(self._target_format() or "pdf"),
                advanced_expanded=bool(self._advanced_toggle.isChecked()),
                log_expanded=bool(self._log_toggle.isChecked()),
                window_width=max(MIN_WINDOW_WIDTH, self.width()),
                window_height=max(MIN_WINDOW_HEIGHT, self.height()),
            ),
            prefs_path=self._prefs_path,
        )

    def _shutdown_tracking(self) -> None:
        self._closing = True
        for t in (self._timer, self._stopwatch_timer, self._force_kill_timer):
            try:
                t.stop()
            except Exception:
                pass
        self._runner.clear_callbacks()
        if getattr(self, "_theme_connected", False):
            self._theme_connected = False
            app = QApplication.instance()
            if app is not None:
                try:
                    theme_events(app).changed.disconnect(self._on_theme_changed)
                except Exception:
                    pass
        self._save_prefs()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._runner.is_running:
            reply = QMessageBox.question(
                self,
                "确认退出",
                "当前有转换任务正在运行，确认取消并关闭吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._on_cancel()
                self._shutdown_tracking()
                event.accept()
            else:
                event.ignore()
                return
        else:
            self._shutdown_tracking()
        super().closeEvent(event)

    def reject(self) -> None:
        if self._runner.is_running:
            reply = QMessageBox.question(
                self,
                "确认退出",
                "当前有转换任务正在运行，确认取消并关闭吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            self._on_cancel()
        self._shutdown_tracking()
        super().reject()

    def apply_quick_preset(self, target_format: str) -> None:
        """V3.0.6：快捷场景预设切换（如 pdf / docx / md / html）。"""
        combo = getattr(self, "_target_format_combo", None)
        if combo is None:
            return
        for idx in range(combo.count()):
            if str(combo.itemData(idx) or "").lower() == str(target_format).lower():
                combo.setCurrentIndex(idx)
                return
