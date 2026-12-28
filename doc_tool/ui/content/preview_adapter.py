# -*- coding: utf-8 -*-
"""统一 Markdown 预览适配边界（REQ-ED-01、REQ-MD-08）。

协调 QWebEngine 高保真阅读模式与 QTextBrowser 原生轻量近似模式，
实现按需加载、状态指示、模式平滑切换、页面就绪队列与崩溃安全降级。
"""

from __future__ import annotations

import logging
import os
import re
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import (
    QAction,
    QColor,
    QContextMenuEvent,
    QCursor,
    QDesktopServices,
    QGuiApplication,
    QImage,
    QMouseEvent,
    QPainter,
    QPixmap,
    QResizeEvent,
    QTextCursor,
    QTextDocument,
    QTextFormat,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from doc_tool.domain.preview_types import (
    BlockLocation,
    BlockRegistry,
    DiagramIdentity,
    PreviewMode,
    PreviewSnapshot,
)

logger = logging.getLogger(__name__)


@dataclass
class _ImageHitInfo:
    img_format: QTextFormat
    pixmap: QPixmap
    line_no: Optional[int]
    is_mermaid: bool


class _PreviewBrowser(QTextBrowser):
    """原生轻量 QTextBrowser Markdown 预览浏览器，支持图片等比缩放、大图查看与工作台联动。"""

    def __init__(self, parent=None, editor_panel=None):
        super().__init__(parent)
        self._last_width = -1
        self._has_images = False
        self._editor_panel = editor_panel
        self.setMouseTracking(True)

    def set_editor_panel(self, panel) -> None:
        self._editor_panel = panel

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if abs(self.viewport().width() - self._last_width) > 2:
            self.adjust_images()

    def adjust_images(self) -> None:
        viewport_w = self.viewport().width()
        self._last_width = viewport_w
        if not self._has_images:
            return
        doc = self.document()
        doc_margin = doc.documentMargin()
        avail_w = max(50.0, viewport_w - 2 * doc_margin - 28)

        cursor = QTextCursor(doc)
        block = doc.begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    fmt = frag.charFormat()
                    if fmt.isImageFormat():
                        img_fmt = fmt.toImageFormat()
                        prop_w = img_fmt.property(QTextFormat.Property.UserProperty + 1)
                        prop_h = img_fmt.property(QTextFormat.Property.UserProperty + 2)
                        if prop_w is None or prop_h is None:
                            specified_w = img_fmt.width()
                            specified_h = img_fmt.height()
                            name = img_fmt.name()
                            pix = doc.resource(
                                QTextDocument.ResourceType.ImageResource,
                                QUrl(name),
                            )
                            if not pix or pix.isNull():
                                pix = doc.resource(
                                    QTextDocument.ResourceType.ImageResource,
                                    doc.baseUrl().resolved(QUrl(name)),
                                )
                            pix_w = float(pix.width()) if pix and not pix.isNull() else 0.0
                            pix_h = float(pix.height()) if pix and not pix.isNull() else 0.0

                            if specified_w > 0:
                                base_w = float(specified_w)
                                if specified_h > 0:
                                    base_h = float(specified_h)
                                elif pix_w > 0:
                                    base_h = base_w * (pix_h / pix_w)
                                else:
                                    base_h = base_w
                            elif pix_w > 0:
                                base_w = pix_w
                                base_h = pix_h
                            else:
                                base_w = 0.0
                                base_h = 0.0

                            img_fmt.setProperty(QTextFormat.Property.UserProperty + 1, base_w)
                            img_fmt.setProperty(QTextFormat.Property.UserProperty + 2, base_h)
                        else:
                            base_w = float(prop_w)
                            base_h = float(prop_h)

                        if base_w > 0:
                            target_w = min(base_w, avail_w)
                            target_h = target_w * (base_h / base_w) if base_w > 0 else base_h
                            max_h = 520.0
                            if target_h > max_h and base_h > 0:
                                target_h = max_h
                                target_w = target_h * (base_w / base_h)
                            if abs(img_fmt.width() - target_w) > 0.5 or abs(img_fmt.height() - target_h) > 0.5:
                                img_fmt.setWidth(target_w)
                                img_fmt.setHeight(target_h)
                                cursor.setPosition(frag.position())
                                cursor.setPosition(
                                    frag.position() + frag.length(), QTextCursor.MoveMode.KeepAnchor
                                )
                                cursor.setCharFormat(img_fmt)
                it += 1
            block = block.next()

    def _image_at(self, pos: QPoint) -> Optional[_ImageHitInfo]:
        cursor = self.cursorForPosition(pos)
        doc = self.document()
        pos_idx = cursor.position()
        candidates = [pos_idx]
        if pos_idx > 0:
            candidates.append(pos_idx - 1)
        for p in candidates:
            cur = QTextCursor(doc)
            cur.setPosition(p)
            fmt = cur.charFormat()
            if fmt.isImageFormat():
                img_fmt = fmt.toImageFormat()
                name = img_fmt.name()
                pix = doc.resource(QTextDocument.ResourceType.ImageResource, QUrl(name))
                if not pix or pix.isNull():
                    pix = doc.resource(
                        QTextDocument.ResourceType.ImageResource,
                        doc.baseUrl().resolved(QUrl(name)),
                    )
                if pix and not pix.isNull():
                    line_no = None
                    href = fmt.anchorHref() or ""
                    if "line-" in href:
                        m = re.search(r"line-(\d+)", href)
                        if m:
                            line_no = int(m.group(1))
                    if line_no is None:
                        for aname in fmt.anchorNames():
                            if "line-" in aname:
                                m = re.search(r"line-(\d+)", aname)
                                if m:
                                    line_no = int(m.group(1))
                                    break
                    is_mermaid = False
                    alt_text = img_fmt.stringProperty(QTextFormat.Property.ImageAltText) or ""
                    if (
                        "mermaid" in alt_text.lower()
                        or "mermaid" in img_fmt.name().lower()
                        or "mermaid" in (fmt.toolTip() or "").lower()
                    ):
                        is_mermaid = True
                    elif line_no is not None and self._editor_panel:
                        block = self._editor_panel.get_mermaid_block_at_line(line_no)
                        if block is not None:
                            is_mermaid = True
                    return _ImageHitInfo(img_fmt, pix, line_no, is_mermaid)
        return None

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            info = self._image_at(event.pos())
            if info and not info.pixmap.isNull():
                self._open_viewer(info)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def _open_viewer(self, info: _ImageHitInfo) -> None:
        from doc_tool.ui.content.diagram_viewer import DiagramViewerDialog

        mermaid_source = None
        on_edit = None
        title = "Mermaid 图表高清查看与探索" if info.is_mermaid else "图片高清查看与探索"
        if info.line_no is not None and self._editor_panel:
            block = self._editor_panel.get_mermaid_block_at_line(info.line_no)
            if block:
                mermaid_source = block.source
                on_edit = lambda: self._editor_panel.open_mermaid_workbench(block.source, block)
        dialog = DiagramViewerDialog(
            info.pixmap,
            title=title,
            mermaid_source=mermaid_source,
            on_edit_source=on_edit,
            parent=self.window(),
            dark=getattr(self, "_is_dark", False),
        )
        dialog.exec()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        info = self._image_at(event.pos())
        if info and not info.pixmap.isNull():
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            if info.is_mermaid:
                self.setToolTip("💡 Mermaid 图表：双击放大并自由缩放平移 · 右键在工作台编辑")
            else:
                self.setToolTip("💡 双击放大查看高清大图 (滚轮缩放 / 抓手平移)")
        else:
            self.unsetCursor()
            self.setToolTip("")
        super().mouseMoveEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        info = self._image_at(event.pos())
        menu = self.createStandardContextMenu()
        if info and not info.pixmap.isNull():
            first_action = menu.actions()[0] if menu.actions() else None

            act_view = QAction("🔍 查看大图与自由缩放 (双击)", menu)
            act_view.triggered.connect(lambda: self._open_viewer(info))
            menu.insertAction(first_action, act_view)

            if info.line_no is not None and self._editor_panel:
                block = self._editor_panel.get_mermaid_block_at_line(info.line_no)
                if block:
                    act_edit = QAction("🖊 在 Mermaid 工作台中编辑...", menu)
                    act_edit.triggered.connect(
                        lambda: self._editor_panel.open_mermaid_workbench(block.source, block)
                    )
                    menu.insertAction(first_action, act_edit)

                    act_src = QAction("📍 定位到 Markdown 源码", menu)
                    act_src.triggered.connect(
                        lambda: (
                            self._editor_panel.highlight_line(info.line_no),
                            self._editor_panel._flash_line(info.line_no),
                        )
                    )
                    menu.insertAction(first_action, act_src)

                    act_copy_src = QAction("📄 复制 Mermaid 源码", menu)
                    act_copy_src.triggered.connect(
                        lambda: QGuiApplication.clipboard().setText(block.source)
                    )
                    menu.insertAction(first_action, act_copy_src)
                else:
                    act_src = QAction("📍 定位到 Markdown 源码", menu)
                    act_src.triggered.connect(
                        lambda: (
                            self._editor_panel.highlight_line(info.line_no),
                            self._editor_panel._flash_line(info.line_no),
                        )
                    )
                    menu.insertAction(first_action, act_src)

            act_copy_img = QAction("📋 复制图片到剪贴板", menu)
            act_copy_img.triggered.connect(
                lambda: QGuiApplication.clipboard().setPixmap(info.pixmap)
            )
            menu.insertAction(first_action, act_copy_img)

            menu.insertSeparator(first_action)

        menu.exec(event.globalPos())


class WorkspacePreview:
    """Own one Chromium view for the active preview in a set of chapter tabs."""

    def __init__(self, parent: QWidget) -> None:
        self.parent = parent
        self.browser = None
        self.owner = None
        self._last_owner = None
        self.closed = False
        #: 本次 acquire 是否把已有浏览器交给过另一个文档的适配器（需重置滚动）。
        self.reused_across_documents = False

    def shutdown(self) -> None:
        self.closed = True
        if self.owner is not None:
            self.owner._release_fidelity(discard=True)
        elif self.browser is not None:
            self.browser.cleanup()
            self.browser.deleteLater()
            self.browser = None
        self._last_owner = None

    def acquire(self, adapter: PreviewAdapter):
        previous_owner = self.owner
        if previous_owner is not None and previous_owner is not adapter:
            previous_owner._release_fidelity()
        if self.browser is None:
            from doc_tool.ui.content.web_preview_browser import WebPreviewBrowser

            self.browser = WebPreviewBrowser(self.parent)
            self.reused_across_documents = False
        else:
            # 同一适配器隐藏后重新显示时保留原滚动；换文档才重置到顶部。
            self.reused_across_documents = (
                self._last_owner is not None and self._last_owner is not adapter
            )
        self.owner = adapter
        self._last_owner = adapter
        return self.browser

    def release(self, adapter: PreviewAdapter, *, discard: bool = False) -> None:
        if self.owner is not adapter:
            return
        browser = self.browser
        self.owner = None
        browser.hide()
        if discard:
            self.browser = None
            self._last_owner = None
            browser.cleanup()
            browser.deleteLater()
        else:
            browser.setParent(self.parent)


class PreviewAdapter(QWidget):
    """统一预览适配边界组件。

    对外提供统一的阅读预览能力，封装 QWebEngine 高保真与 QTextBrowser 轻量模式。
    保证正文编辑/保存/撤销状态不受模式切换影响，并在运行时故障时自动优雅降级。
    """

    anchorClicked = Signal(QUrl)
    headingClicked = Signal(str)
    mermaidEditRequested = Signal(str)
    mermaidViewRequested = Signal(str)
    mermaidLocateRequested = Signal(str)
    modeChanged = Signal(str)

    def __init__(
        self, parent: Optional[QWidget] = None, editor_panel=None,
        *, workspace_preview: Optional[WorkspacePreview] = None,
    ) -> None:
        super().__init__(parent)
        self._editor_panel = editor_panel
        self._workspace_preview = workspace_preview or WorkspacePreview(self)
        self._owns_preview = workspace_preview is None
        self._mode = PreviewMode.FIDELITY
        self._fidelity_available = True
        self._fidelity_connections = []
        self._awaiting_content = False
        self._rendered = False
        self._fidelity_browser: Optional[Any] = None
        self._light_browser: Optional[_PreviewBrowser] = None
        self._current_text: str = ""
        self._current_base_url: QUrl = QUrl()
        self._current_snapshot: Optional[PreviewSnapshot] = None
        self._is_dark: bool = False
        self._crash_count: int = 0
        # 高保真初始化失败的真实原因（供诊断弹窗与现场反馈，不再只写日志）。
        self._fidelity_error_text: str = ""
        self._fidelity_error_traceback: str = ""

        self._init_ui()
        self._init_browsers()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 模式与状态栏（使用 styles.py QSS 全局主题选择器，自适应深浅色）
        self._banner_frame = QFrame(self)
        self._banner_frame.setObjectName("previewBannerFrame")
        banner_layout = QHBoxLayout(self._banner_frame)
        banner_layout.setContentsMargins(4, 2, 4, 2)
        banner_layout.setSpacing(8)

        self._lbl_mode = QLabel("模式: 高保真阅读", self._banner_frame)
        self._lbl_mode.setObjectName("previewModeLabel")
        self._lbl_mode.setToolTip(
            "高保真 Markdown 阅读预览（对齐 VS Code / 官方 Mermaid 语义；非 Word 最终排版）"
        )
        banner_layout.addWidget(self._lbl_mode)

        self._lbl_status = QLabel("", self._banner_frame)
        self._lbl_status.setObjectName("previewStatusLabel")
        banner_layout.addWidget(self._lbl_status, stretch=1)

        self._btn_mode = QPushButton("切换轻量模式", self._banner_frame)
        self._btn_mode.setObjectName("previewModeBtn")
        self._btn_mode.setToolTip("在 QWebEngine 高保真模式与原生轻量近似模式间切换（不修改正文与撤销历史）")
        self._btn_mode.clicked.connect(self._toggle_mode_clicked)
        banner_layout.addWidget(self._btn_mode)

        self._btn_diag = QPushButton("诊断/修复", self._banner_frame)
        self._btn_diag.setObjectName("previewDiagBtn")
        self._btn_diag.setToolTip("查看高保真预览不可用的具体原因，并按运行形态修复")
        self._btn_diag.clicked.connect(self._open_diagnostic)
        self._btn_diag.setVisible(False)
        banner_layout.addWidget(self._btn_diag)

        self._btn_retry = QPushButton("重试加载", self._banner_frame)
        self._btn_retry.setObjectName("previewRetryBtn")
        self._btn_retry.setToolTip("重新检测环境并尝试就地初始化高保真 Chromium 预览")
        self._btn_retry.clicked.connect(self.retry_fidelity)
        self._btn_retry.setVisible(False)
        banner_layout.addWidget(self._btn_retry)

        layout.addWidget(self._banner_frame)

        # 堆叠视图
        self._stack = QStackedWidget(self)
        layout.addWidget(self._stack, stretch=1)

    def _init_browsers(self) -> None:
        self._light_browser = _PreviewBrowser(self._stack, editor_panel=self._editor_panel)
        self._light_scrolled = False
        self._light_browser.verticalScrollBar().actionTriggered.connect(self._on_light_scroll)
        self._light_browser.setReadOnly(True)
        self._light_browser.setOpenExternalLinks(False)
        self._light_browser.anchorClicked.connect(self.anchorClicked)
        self._stack.addWidget(self._light_browser)
        self._update_banner_ui()

    def _on_light_scroll(self, _action) -> None:
        if getattr(self, "_reading", False) and self._editor_panel is not None:
            self._light_scrolled = True
            self._editor_panel.reading_started = True

    def _acquire_fidelity(self) -> bool:
        if self._workspace_preview.closed:
            return False
        if self._fidelity_browser is not None:
            return True
        try:
            browser = self._workspace_preview.acquire(self)
        except Exception as exc:
            self._fidelity_error_traceback = traceback.format_exc()
            self._fallback("{0}: {1}".format(type(exc).__name__, exc))
            return False

        self._fidelity_browser = browser
        browser._editor_panel = self._editor_panel
        browser.set_dark(self._is_dark)
        self._fidelity_connections = [
            (browser.anchorClicked, self.anchorClicked),
            (browser.headingClicked, self.headingClicked),
            (browser.mermaidEditRequested, self.mermaidEditRequested),
            (browser.mermaidViewRequested, self.mermaidViewRequested),
            (browser.mermaidLocateRequested, self.mermaidLocateRequested),
            (browser.loadStatusChanged, self._on_fidelity_load_status),
            (browser.renderProcessCrashed, self._on_fidelity_crashed),
            (browser.contentDisplayed, self._on_fidelity_content_displayed),
        ]
        for signal, slot in self._fidelity_connections:
            signal.connect(slot)
        self._stack.addWidget(browser)
        self._stack.setCurrentWidget(self._light_browser)
        if browser._load_failed:
            self._fallback(browser._load_error_message)
            return False
        self._awaiting_content = True
        if self._workspace_preview.reused_across_documents:
            # 共享 Chromium 浏览器换文档后不能继承上一文档的滚动位置。
            self._reset_fidelity_scroll(browser)
        browser.set_markdown(self._current_text, self._current_base_url.toString(), self._current_snapshot)
        self._update_banner_ui()
        return True

    def _reset_fidelity_scroll(self, browser) -> None:
        """让新接管的共享预览从顶部开始（同文档重渲染仍保留阅读位置）。"""
        try:
            browser.page().runJavaScript(
                "if (typeof window.resetPreviewScroll === 'function') "
                "window.resetPreviewScroll();"
            )
        except Exception:  # noqa: BLE001 - 滚动重置失败不应阻断正文渲染
            pass

    def _release_fidelity(self, *, discard: bool = False) -> None:
        browser = self._fidelity_browser
        if browser is None:
            return
        self._fidelity_browser = None
        self._awaiting_content = False
        for signal, slot in self._fidelity_connections:
            signal.disconnect(slot)
        self._fidelity_connections.clear()
        browser._editor_panel = None
        self._stack.setCurrentWidget(self._light_browser)
        self._stack.removeWidget(browser)
        self._workspace_preview.release(self, discard=discard)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if getattr(self, "_reading", False) and self._workspace_preview.browser is None:
            # 首次加载 Chromium 前先让已有的轻量正文完成绘制，切章后不再抢占预览。
            QTimer.singleShot(60, self, self._acquire_visible_preview)
        else:
            self._acquire_visible_preview()

    def _acquire_visible_preview(self) -> None:
        if self.isVisible() and self._mode == PreviewMode.FIDELITY and self._fidelity_available:
            self._acquire_fidelity()

    def hideEvent(self, event) -> None:
        self._release_fidelity()
        super().hideEvent(event)

    def _update_banner_ui(self) -> None:
        if self._mode == PreviewMode.FIDELITY:
            self._lbl_mode.setText("模式: 高保真阅读")
            self._lbl_mode.setToolTip(
                "高保真 Markdown 阅读预览（支持 CommonMark 嵌套列表/表格对齐/官方 Mermaid；非 Word 分页排版）"
            )
            self._btn_mode.setText("切换轻量模式")
            self._btn_mode.setEnabled(True)
        else:
            self._lbl_mode.setText("模式: 轻量预览 (近似)")
            self._lbl_mode.setToolTip(
                "轻量原生预览（快速排版与图片占位；非 Word 分页排版）"
            )
            self._btn_mode.setText("切换高保真" if self._fidelity_available else "高保真不可用")
            self._btn_mode.setEnabled(self._fidelity_available)
        self._banner_frame.setVisible(not getattr(self, '_reading', False) or self._mode != PreviewMode.FIDELITY)
        self._btn_diag.setVisible(not self._fidelity_available)
        self._btn_retry.setVisible(not self._fidelity_available)

    def _toggle_mode_clicked(self) -> None:
        if not self._fidelity_available:
            return
        new_mode = (
            PreviewMode.LIGHTWEIGHT
            if self._mode == PreviewMode.FIDELITY
            else PreviewMode.FIDELITY
        )
        self.set_mode(new_mode)

    def set_mode(self, mode: Union[PreviewMode, str]) -> None:
        """切换预览模式（保证不修改正文缓冲、不触发保存、不污染撤销记录）。"""
        target = PreviewMode(mode)
        if target == PreviewMode.FIDELITY and not self._fidelity_available:
            target = PreviewMode.LIGHTWEIGHT
        if self._mode != target:
            self._mode = target
            self.modeChanged.emit(target.value)
        if target == PreviewMode.LIGHTWEIGHT:
            self._release_fidelity()
        elif self.isVisible():
            self._acquire_fidelity()
        self._update_banner_ui()

    def mode(self) -> PreviewMode:
        return self._mode

    def is_fidelity_available(self) -> bool:
        return self._fidelity_available

    def fidelity_error_text(self) -> str:
        """最近一次高保真初始化失败的原因（空串表示未失败）。"""
        return self._fidelity_error_text

    def retry_fidelity(self) -> bool:
        """重新检测环境并尝试就地初始化高保真 Chromium 预览。"""
        self._fidelity_available = True
        self._fidelity_error_text = ""
        self._fidelity_error_traceback = ""
        self._lbl_status.setText("正在重新检测高保真组件…")
        self.set_mode(PreviewMode.FIDELITY)
        return self._fidelity_available

    def _open_diagnostic(self) -> None:
        """打开诊断弹窗：展示原因、逐项检查与按运行形态的修复入口。"""
        from doc_tool.ui.fidelity_diagnostic_dialog import FidelityDiagnosticDialog

        dialog = FidelityDiagnosticDialog(
            self.window(),
            error_text=self._fidelity_error_text,
            traceback_text=self._fidelity_error_traceback,
        )
        dialog.exec()
        if not self._fidelity_available:
            self.retry_fidelity()

    def _on_fidelity_load_status(self, ok: bool, message: str) -> None:
        if not ok:
            self._fallback(message)

    def _on_fidelity_content_displayed(self) -> None:
        if self._awaiting_content and self._fidelity_browser is not None:
            self._awaiting_content = False
            self._lbl_status.clear()
            scroll = self._light_browser.verticalScrollBar()
            fraction = scroll.value() / max(1, scroll.maximum())
            self._stack.setCurrentWidget(self._fidelity_browser)
            if self._light_scrolled and getattr(self, "_reading", False):
                # 两种排版的总高度不同，沿用用户在轻量正文中主动滚动的比例。
                self._fidelity_browser.page().runJavaScript(
                    f"window.scrollTo(0, (document.documentElement.scrollHeight - innerHeight) * {fraction})"
                )
            self._light_scrolled = False
            if self._editor_panel is not None and not getattr(self, '_reading', False):
                self._editor_panel._sync_preview_scroll()

    def _on_fidelity_crashed(self, err_msg: str) -> None:
        self._crash_count += 1
        self._fallback("高保真引擎已崩溃退出：" + err_msg)

    def _fallback(self, message: str) -> None:
        logger.warning("Fidelity preview fallback: %s", message)
        self._fidelity_available = False
        self._fidelity_error_text = message
        self._release_fidelity(discard=True)
        self.set_mode(PreviewMode.LIGHTWEIGHT)
        self._lbl_status.setText("已启用轻量预览：" + message)

    def update_content(
        self,
        text: str,
        base_url: Optional[QUrl] = None,
        snapshot: Optional[PreviewSnapshot] = None,
    ) -> None:
        """接收来自编辑器的最新正文更新并分发到活跃视图。"""
        url = base_url or QUrl()
        if (self._current_text == text and self._current_base_url == url
                and self._current_snapshot is snapshot and self._rendered and not self._light_browser._has_images):
            return
        self._light_scrolled = False
        self._current_text = text
        self._current_base_url = url
        self._current_snapshot = snapshot
        self._render_active_view(text, url, snapshot)

    def _render_active_view(
        self,
        text: str,
        base_url: QUrl,
        snapshot: Optional[PreviewSnapshot] = None,
    ) -> None:
        # 同时更新轻量文档以保持现有测试及兼容接口一致（REQ-ED-01）
        from doc_tool.application.content.preview import render_markdown_html
        html = render_markdown_html(text, dark=self._is_dark)
        if self._light_browser:
            self._light_browser._has_images = "<img " in html
            self._light_browser.document().setBaseUrl(base_url)
            self._light_browser.setHtml(html)
            self._light_browser.adjust_images()
        self._rendered = True

        # 如果当前在高保真模式，分发给 WebEngine 页面
        if self._mode == PreviewMode.FIDELITY and self._fidelity_browser:
            self._fidelity_browser.set_markdown(text, base_url.toString(), snapshot)

    # 兼容现有 EditorPanel 和外部调用的既有接口
    def document(self) -> QTextDocument:
        if self._mode == PreviewMode.LIGHTWEIGHT or not self._fidelity_browser:
            return self._light_browser.document()
        return self._fidelity_browser.document()

    def horizontalScrollBar(self):
        if self._mode == PreviewMode.LIGHTWEIGHT or not self._fidelity_browser:
            return self._light_browser.horizontalScrollBar()
        if hasattr(self._fidelity_browser, "horizontalScrollBar"):
            return self._fidelity_browser.horizontalScrollBar()
        return self._light_browser.horizontalScrollBar()

    def verticalScrollBar(self):
        if self._mode == PreviewMode.LIGHTWEIGHT or not self._fidelity_browser:
            return self._light_browser.verticalScrollBar()
        if hasattr(self._fidelity_browser, "verticalScrollBar"):
            return self._fidelity_browser.verticalScrollBar()
        return self._light_browser.verticalScrollBar()

    def toPlainText(self) -> str:
        if self._light_browser:
            return self._light_browser.toPlainText()
        if self._fidelity_browser and getattr(self._fidelity_browser, "_compat_doc", None):
            return self._fidelity_browser._compat_doc.toPlainText()
        return ""

    def viewport(self) -> QWidget:
        if self._mode == PreviewMode.LIGHTWEIGHT or not self._fidelity_browser:
            return self._light_browser.viewport()
        return self._fidelity_browser.viewport()

    def adjust_images(self) -> None:
        if self._light_browser:
            self._light_browser.adjust_images()

    def scrollToAnchor(self, anchor: str) -> None:
        if self._mode == PreviewMode.FIDELITY and self._fidelity_browser:
            self._fidelity_browser.scrollToAnchor(anchor)
        elif self._light_browser:
            self._light_browser.scrollToAnchor(anchor)

    def scroll_to_heading(self, heading_text: str) -> None:
        if self._mode == PreviewMode.FIDELITY and self._fidelity_browser:
            self._fidelity_browser.scroll_to_heading(heading_text)
        elif self._light_browser:
            cursor = self._light_browser.document().find(heading_text)
            if not cursor.isNull():
                self._light_browser.setTextCursor(cursor)
                self._light_browser.ensureCursorVisible()

    def set_dark(self, dark: bool) -> None:
        if self._is_dark == dark:
            return
        self._is_dark = dark
        if self._fidelity_browser:
            self._fidelity_browser.set_dark(dark)
        if self._current_text:
            self._render_active_view(self._current_text, self._current_base_url, self._current_snapshot)

    def setReadOnly(self, val: bool) -> None:
        if self._light_browser:
            self._light_browser.setReadOnly(val)
        if self._fidelity_browser:
            self._fidelity_browser.setReadOnly(val)

    def setOpenExternalLinks(self, val: bool) -> None:
        if self._light_browser:
            self._light_browser.setOpenExternalLinks(val)
        if self._fidelity_browser:
            self._fidelity_browser.setOpenExternalLinks(val)

    def setTextCursor(self, cursor: QTextCursor) -> None:
        if self._light_browser:
            self._light_browser.setTextCursor(cursor)
        if self._fidelity_browser:
            self._fidelity_browser.setTextCursor(cursor)

    def ensureCursorVisible(self) -> None:
        if self._light_browser:
            self._light_browser.ensureCursorVisible()

    def moveCursor(self, operation: QTextCursor.MoveOperation) -> None:
        if self._light_browser:
            self._light_browser.moveCursor(operation)

    def set_editor_panel(self, panel) -> None:
        self._editor_panel = panel
        if self._light_browser:
            self._light_browser.set_editor_panel(panel)
        if self._fidelity_browser:
            self._fidelity_browser._editor_panel = panel

    def scroll_to_line(self, line_no: int) -> None:
        """双向滚动联动（REQ-MD-06）。"""
        if self._fidelity_browser is not None:
            self._fidelity_browser.scroll_to_line(line_no)
        else:
            self._light_browser.scrollToAnchor(f"line-{line_no}")

    def cleanup(self) -> None:
        """安全释放适配器持有的预览资源（REQ-MD-07）。"""
        self._current_text = ""
        self._rendered = False
        self._current_snapshot = None
        self._release_fidelity(discard=self._owns_preview)

    def closeEvent(self, event) -> None:
        self.cleanup()
        super().closeEvent(event)
