# -*- coding: utf-8 -*-
"""非模态成果视图：按轮次显示逐文件状态、路径与打开/恢复动作。

UI 包 UI-C 3.1/3.3 的视图层：

- 顶部选择本项目最近轮次（关闭后可从「成果」再次打开）；
- 每个格式一行：状态、真实路径、打开/定位；路径失效给「重新定位」提示；
- 底部动作：补这次成果（原轮）、按当前修改重新生成、换目录并重新导出；
- 无产物时只显示摘要与原因，不编造「打开」按钮；
- 普通完成不抢焦点（本视图只渲染，不主动 raise/聚焦）。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import threading
import weakref
from typing import Callable, List, Optional

from PySide6.QtCore import Qt, Signal
from doc_tool.application.intake_contract import FORMAT_DOCX, FORMAT_PDF
from doc_tool.ui.flow_row import FlowRow
from PySide6.QtWidgets import (
    QComboBox,
    QSizePolicy,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)


def _is_destination_error(round_view) -> bool:
    err = str(getattr(round_view, "error_code", "") or "")
    if err in ("E8001", "destination") or err.startswith("E8"):
        return True
    for f in getattr(round_view, "formats", []):
        f_err = str(getattr(f, "error_code", "") or "")
        if f_err in ("E8001", "destination") or f_err.startswith("E8"):
            return True
        if "无法写入导出目录" in getattr(f, "message", ""):
            return True
    for w in getattr(round_view, "warnings", []):
        if "无法写入导出目录" in str(w):
            return True
    return False


def _is_origin_unavailable(round_view) -> bool:
    if not getattr(round_view, "capture_id", ""):
        return True
    for f in getattr(round_view, "formats", []):
        if getattr(f, "error_code", "") == "export-origin-unavailable":
            return True
        if "原轮输入" in getattr(f, "message", ""):
            return True
    for w in getattr(round_view, "warnings", []):
        if "原轮捕获不可用" in str(w) or "原轮来源身份缺失" in str(w):
            return True
    return False


class _FormatRow(QFrame):
    def __init__(self, view):
        super().__init__(view._rows_host)
        self.setProperty("cardClass", "result")
        self.item = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(2)
        self.title = QLabel(self)
        self.path = QLabel(self)
        self.reason = QLabel(self)
        self.title.setObjectName("resultRowTitle")
        for label in (self.title, self.path, self.reason):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            layout.addWidget(label)
        self.path.setObjectName("statusMuted")
        self.path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.reason.setObjectName("statusMuted")
        buttons = FlowRow(stack_below=150, parent=self)
        self._buttons = buttons
        self.open = QPushButton("打开", self)
        self.open.clicked.connect(lambda: view._open_format(self.item.format, self.item.path))
        self.locate = QPushButton("定位文件", self)
        self.locate.clicked.connect(lambda: view._locate_format(self.item.path))
        self.recover = QPushButton(self)
        self.recover.clicked.connect(self._recover)
        self.locate_source = QPushButton("定位问题", self)
        self.locate_source.clicked.connect(self._locate_source_clicked)
        self._source_location = None
        self._view = view
        for button in (self.open, self.locate, self.recover, self.locate_source):
            button.setProperty("btnRole", "compact")
            buttons.add(button)
        layout.addWidget(buttons)

    def update_format(self, item, *, primary, refresh, retry) -> None:
        self.item = item
        full_desc = str(item.describe() or "")
        if len(full_desc) > 76:
            short_title = full_desc[:75].rstrip() + "…"
            extra_reason = full_desc
        else:
            short_title = full_desc
            extra_reason = ""
        self.title.setText(short_title)
        self.title.setToolTip(full_desc)
        # V3.0.6：在路径分隔符后插入零宽断行符，防止超长 Windows 路径撑爆右侧 Dock
        raw_path = str(item.path or "")
        wrappable_path = raw_path.replace("\\", "\\​").replace("/", "/​")
        self.path.setText(wrappable_path)
        self.path.setToolTip(raw_path)
        self.path.setVisible(bool(raw_path))
        # 按当前状态切换卡片语义边框（复用 styles.py 既有 resultSuccess/Warning/Failure 规则）
        if item.can_open and not refresh and not retry:
            card_cls = "resultSuccess"
        elif refresh or retry:
            card_cls = "resultWarning"
        elif getattr(item, "error_code", "") or (not item.can_open and getattr(item, "message", "")):
            card_cls = "resultFailure"
        else:
            card_cls = "result"
        if self.property("cardClass") != card_cls:
            self.setProperty("cardClass", card_cls)
            st = self.style()
            if st is not None:
                st.unpolish(self)
                st.polish(self)
        raw_reason = str(item.message or "") if item.can_open else extra_reason
        if len(raw_reason) > 130:
            shown_reason = raw_reason[:129].rstrip() + "…"
        else:
            shown_reason = raw_reason
        self.reason.setText(shown_reason)
        self.reason.setToolTip(raw_reason)
        self.reason.setVisible(bool(shown_reason))
        self.open.setVisible(item.can_open)
        self.open.setText("打开 Word" if item.format == FORMAT_DOCX else "打开")
        role = "primary" if primary else "compact"
        if self.open.property("btnRole") != role:
            self.open.setProperty("btnRole", role)
            self.open.style().unpolish(self.open)
            self.open.style().polish(self.open)
        self.locate.setVisible(item.file_available)
        self.recover.setVisible(refresh or retry)
        self.recover.setText("更新目录" if refresh else "补 PDF（原轮）")
        first_loc = None
        for loc in getattr(item, "locations", None) or ():
            loc_path = loc.get("path") or loc.get("relPath")
            if loc_path:
                first_loc = (str(loc_path), loc.get("line"))
                break
        self._source_location = first_loc
        self.locate_source.setVisible(
            bool(first_loc) and not self._view._running and self._view._on_locate_source is not None
        )

    def _locate_source_clicked(self) -> None:
        if self._source_location is not None:
            path, line = self._source_location
            self._view._locate_source(path, line)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._buttons.apply_width(max(0, event.size().width() - 16))

    def _recover(self):
        if self.item.format == FORMAT_DOCX:
            self._view._invoke(self._view._on_refresh_fields)
        elif self._view._on_retry_formats is not None:
            self._view._invoke(
                lambda current: self._view._on_retry_formats(replace(current, formats=[self.item]))
            )


class ExportResultsView(QWidget):
    """成果页：轮次选择 + 逐文件结果 + 恢复动作。"""

    paths_checked = Signal(int, object)

    def __init__(
        self,
        *,
        on_open_format: Optional[Callable[[str, str], None]] = None,
        on_locate_format: Optional[Callable[[str], None]] = None,
        on_open_directory: Optional[Callable[[str], None]] = None,
        on_retry_formats: Optional[Callable[[object], None]] = None,
        on_regenerate_round: Optional[Callable[[object], None]] = None,
        on_change_destination: Optional[Callable[[object], None]] = None,
        on_open_settings: Optional[Callable[[object], None]] = None,
        on_select_round: Optional[Callable[[str], None]] = None,
        on_locate_source: Optional[Callable[[str, Optional[int]], None]] = None,
        on_refresh_fields: Optional[Callable[[object], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._on_open_format = on_open_format
        self._on_locate_format = on_locate_format
        self._on_open_directory = on_open_directory
        self._on_retry_formats = on_retry_formats
        self._on_regenerate_round = on_regenerate_round
        self._on_change_destination = on_change_destination
        self._on_open_settings = on_open_settings
        self._on_select_round = on_select_round
        self._on_locate_source = on_locate_source
        self._on_refresh_fields = on_refresh_fields
        self._primary_action_kind = ""
        self._rounds: List[object] = []
        self._current = None
        self._format_rows = {}
        self._path_generation = 0
        self._path_probe_request = None
        self._path_probe_running = False
        self._running = False
        self.paths_checked.connect(self._apply_path_checks, Qt.ConnectionType.QueuedConnection)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addWidget(QLabel("轮次：", self))
        self._round_box = QComboBox(self)
        self._round_box.setObjectName("resultsRoundBox")
        self._round_box.currentIndexChanged.connect(self._on_round_selected)
        self._round_box.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._round_box.setMinimumWidth(80)
        header.addWidget(self._round_box, 1)
        layout.addLayout(header)

        self._summary = QLabel("", self)
        self._summary.setObjectName("statusMuted")
        self._summary.setWordWrap(True)
        layout.addWidget(self._summary)
        self._open_directory_btn = QPushButton("打开本轮目录", self)
        self._open_directory_btn.setProperty("btnRole", "compact")
        self._open_directory_btn.clicked.connect(
            lambda: self._invoke(lambda view: self._on_open_directory(view.destination))
        )
        self._open_directory_btn.hide()
        layout.addWidget(self._open_directory_btn)

        scroll = QScrollArea(self)
        scroll.setObjectName("resultsScrollArea")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumHeight(112)
        self._rows_host = QWidget(scroll)
        self._rows_host.setObjectName("resultsRowsHost")
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(4)
        self._empty_formats = QLabel("本轮没有格式结果（命令未产出文件）。", self._rows_host)
        self._empty_formats.setObjectName("statusMuted")
        self._empty_formats.setWordWrap(True)
        self._rows_layout.addWidget(self._empty_formats)
        self._rows_layout.addStretch(1)
        self._empty_formats.hide()
        scroll.setWidget(self._rows_host)
        layout.addWidget(scroll, 1)

        self._warning = QLabel("", self)
        self._warning.setObjectName("statusMuted")
        self._warning.setWordWrap(True)
        layout.addWidget(self._warning)

        # 依据真实事实的高亮主要操作（打开 Word / 定位问题 / 重试本次内容 / 按当前内容生成）
        self._primary_btn = QPushButton("打开 Word", self)
        self._primary_btn.setObjectName("resultsPrimaryBtn")
        self._primary_btn.setProperty("btnRole", "primary")
        self._primary_btn.clicked.connect(self._handle_primary_action)
        layout.insertWidget(2, self._primary_btn)

        actions = FlowRow(stack_below=160, parent=self)
        actions.inner_layout.setContentsMargins(0, 0, 0, 0)
        self._retry_btn = QPushButton("重试本次内容", self)
        self._retry_btn.setProperty("btnRole", "compact")
        self._retry_btn.setToolTip("用旧捕获与原范围只补缺失/失败格式，不读当前新正文")
        self._retry_btn.clicked.connect(lambda: self._invoke(self._on_retry_formats))
        actions.add(self._retry_btn)

        self._regenerate_btn = QPushButton("按当前内容生成", self)
        self._regenerate_btn.setProperty("btnRole", "compact")
        self._regenerate_btn.setToolTip("收集当前编辑器缓冲，建立新轮次并显示采用的格式/范围")
        self._regenerate_btn.clicked.connect(lambda: self._invoke(self._on_regenerate_round))
        actions.add(self._regenerate_btn)

        self._settings_btn = QPushButton("更改设置…", self)
        self._settings_btn.setProperty("btnRole", "compact")
        self._settings_btn.setToolTip("带入本轮原范围/格式/目录打开导出设置，提交产生新轮")
        self._settings_btn.clicked.connect(lambda: self._invoke(self._on_open_settings))
        self._actions_row = actions
        actions.add(self._settings_btn)

        self._copy_note_btn = QPushButton("复制交付说明", self)
        self._copy_note_btn.setProperty("btnRole", "compact")
        self._copy_note_btn.setToolTip("复制本轮交付摘要（版本号、产物与刷新状态），可直接粘贴至邮件或工作群")
        self._copy_note_btn.clicked.connect(self._copy_delivery_note)
        actions.add(self._copy_note_btn)

        self._destination_btn = QPushButton("换目录并重新导出…", self)
        self._destination_btn.setProperty("btnRole", "compact")
        self._destination_btn.setToolTip("明示来源/范围并建立新轮次，默认当前内容；旧成果保留")
        self._destination_btn.clicked.connect(lambda: self._invoke(self._on_change_destination))
        actions.add(self._destination_btn)

        self._copy_diag_btn = QPushButton("复制诊断", self)
        self._copy_diag_btn.setProperty("btnRole", "compact")
        self._copy_diag_btn.setToolTip("复制脱敏后的 Markdown 格式导出诊断报告到剪贴板")
        self._copy_diag_btn.clicked.connect(self._copy_diagnostics)
        actions.add(self._copy_diag_btn)

        from PySide6.QtWidgets import QMenu, QToolButton
        self._more_btn = QToolButton(self)
        self._more_btn.setObjectName("resultsMoreBtn")
        self._more_btn.setText("更多 ▾")
        self._more_btn.setProperty("btnRole", "compact")
        self._more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._more_menu = QMenu(self)
        self._more_btn.setMenu(self._more_menu)
        actions.add(self._more_btn)

        layout.addWidget(actions)

        self.set_rounds([], "")

    # --- 渲染 ---

    def set_rounds(self, rounds: List[object], selected_round_id: str = "") -> None:
        """更新轮次列表（保持选择；新轮不被迟到结果覆盖）。"""
        self._rounds = list(rounds or [])
        self._round_box.blockSignals(True)
        self._round_box.clear()
        for item in reversed(self._rounds):
            label = item.summary_line()
            self._round_box.addItem(label, item.round_id)
        index = 0
        if selected_round_id:
            for position in range(self._round_box.count()):
                if self._round_box.itemData(position) == selected_round_id:
                    index = position
                    break
        if self._round_box.count():
            self._round_box.setCurrentIndex(index)
        self._round_box.blockSignals(False)

    def render(self, rounds: List[object], selected_round_id: str = "", *, running=False) -> None:
        self._running = running
        self.set_rounds(rounds, selected_round_id)
        self._render_current()

    def current_round(self):
        index = self._round_box.currentIndex()
        if 0 <= index < self._round_box.count():
            round_id = self._round_box.itemData(index)
            for item in self._rounds:
                if item.round_id == round_id:
                    return item
        return self._rounds[-1] if self._rounds else None

    def _render_current(self) -> None:
        self._path_generation += 1
        round_view = self.current_round()
        if round_view is None:
            self._paint_round(None)
            return
        provisional = [
            replace(item, path_available=bool(item.path and item.usable))
            for item in round_view.formats
        ]
        self._paint_round(replace(round_view, formats=provisional))
        paths = {item.path for item in round_view.formats if item.path}
        if not paths:
            return
        # 单个常驻探测线程 + 最新请求槽位：进度事件里重复渲染只覆盖请求，
        # 不再为每次重绘新建线程（慢速/网络盘上线程会持续堆积）。
        self._path_probe_request = (self._path_generation, paths)
        if self._path_probe_running:
            return
        self._path_probe_running = True
        widget = weakref.ref(self)

        def check_paths():
            while True:
                view = widget()
                if view is None:
                    return
                request = view._path_probe_request
                if request is None:
                    view._path_probe_running = False
                    # 退出前复查一次：主线程可能恰好在这个窗口写入新请求。
                    if view._path_probe_request is None:
                        return
                    view._path_probe_running = True
                    continue
                view._path_probe_request = None
                generation, pending_paths = request
                checked = {}
                for path in pending_paths:
                    try:
                        checked[path] = Path(path).is_file()
                    except (OSError, ValueError):
                        checked[path] = False
                try:
                    view.paths_checked.emit(generation, checked)
                except RuntimeError:
                    return

        threading.Thread(target=check_paths, daemon=True).start()

    def _apply_path_checks(self, generation, checked) -> None:
        if generation != self._path_generation or self._current is None:
            return
        formats = [
            replace(item, path_available=bool(checked.get(item.path)))
            for item in self._current.formats
        ]
        self._paint_round(replace(self._current, formats=formats))

    def _paint_round(self, round_view) -> None:
        self._current = round_view
        self._open_directory_btn.setVisible(
            bool(round_view and round_view.destination and self._on_open_directory)
        )
        if round_view is None:
            self._update_rows(None)
            self._summary.setText("本项目还没有可显示的出稿成果。")
            self._warning.setText("")
            self._primary_btn.setVisible(False)
            self._copy_diag_btn.setEnabled(False)
            self._copy_diag_btn.setVisible(False)
            self._more_btn.setEnabled(False)
            self._more_btn.setVisible(False)
            self._more_menu.clear()
            for button in (self._retry_btn, self._regenerate_btn, self._settings_btn, self._destination_btn):
                button.setEnabled(False)
                button.setVisible(False)
            return

        # D7.5 事实表决定唯一主要操作
        if getattr(round_view, "has_usable_docx", False):
            if getattr(round_view, "has_pending_refresh", False):
                self._primary_btn.setText("打开 Word (待刷新)")
                self._primary_btn.setToolTip(
                    "目录/页码尚未刷新：用 Word 打开后按 Ctrl+A，再按 F9 更新整个目录"
                )
            else:
                self._primary_btn.setText("打开 Word")
                self._primary_btn.setToolTip("")
            self._primary_action_kind = "open_word"
            self._primary_btn.setVisible(False)
        elif self._running:
            self._primary_action_kind = ""
            self._primary_btn.hide()
        elif getattr(round_view, "primary_location", None):
            self._primary_btn.setText("定位问题")
            self._primary_action_kind = "locate_problem"
            self._primary_btn.setVisible(True)
            self._primary_btn.setEnabled(True)
        elif _is_destination_error(round_view):
            self._primary_btn.setText("换目录并重新导出…")
            self._primary_action_kind = "change_destination"
            self._primary_btn.setVisible(True)
            self._primary_btn.setEnabled(True)
        elif getattr(round_view, "has_retryable", False) and not _is_origin_unavailable(round_view):
            self._primary_btn.setText("重试本次内容")
            self._primary_action_kind = "retry"
            self._primary_btn.setVisible(True)
            self._primary_btn.setEnabled(True)
        elif _is_origin_unavailable(round_view):
            self._primary_btn.setText("按当前内容生成")
            self._primary_action_kind = "regenerate"
            self._primary_btn.setVisible(True)
            self._primary_btn.setEnabled(True)
        else:
            self._primary_btn.setText("复制诊断")
            self._primary_action_kind = "copy_diagnostics"
            self._primary_btn.setVisible(True)
            self._primary_btn.setEnabled(True)

        tpl_label = getattr(round_view, "template_label", "") or ""
        tpl_line = "\n导出模板：{0}".format(tpl_label) if tpl_label else ""
        self._summary.setText(
            "{0}{1}\n输出位置：{2}".format(
                round_view.summary_line(),
                tpl_line,
                round_view.destination or "（未记录）",
            )
        )
        unsaved = len(round_view.unsaved_chapters)
        warnings = list(round_view.warnings)
        if unsaved:
            warnings.insert(0, "本轮包含 {0} 章未保存修改（源文件未被改写）".format(unsaved))
        self._warning.setText("\n".join(warnings[:3]))

        self._update_rows(round_view)

        if self._running:
            self._settings_btn.hide()
            self._more_btn.hide()
            return

        # 交互简化：区分「完全成功」与「失败/待补缺」两类状态，精简次级操作按钮
        is_clean_success = (
            getattr(round_view, "has_usable_docx", False)
            and not getattr(round_view, "has_pending_refresh", False)
            and not getattr(round_view, "failed_formats", [])
            and not getattr(round_view, "failed_stage", "")
            and not getattr(round_view, "has_retryable", False)
        )

        if is_clean_success:
            self._settings_btn.setText("重新导出…")
            self._settings_btn.setToolTip("带入本轮配置打开导出设置（可更换输出目录、格式或范围）")
        else:
            self._settings_btn.setText("更改设置…")
            self._settings_btn.setToolTip("带入本轮原范围/格式/目录打开导出设置，提交产生新轮")
        self._settings_btn.setEnabled(True)
        self._settings_btn.setVisible(True)

        # 更多 ▾ 菜单：收纳其余适用动作与“打开本次记录”，主要动作不在次级区重复
        self._more_menu.clear()
        if (self._primary_action_kind != "retry"
                and getattr(round_view, "has_retryable", False)
                and not _is_origin_unavailable(round_view)):
            act = self._more_menu.addAction("重试本次内容")
            act.triggered.connect(lambda: self._invoke(self._on_retry_formats))
        # 待刷新稿：直接调 Word 刷新目录/页码，不必手动 F9。
        if (self._on_refresh_fields is not None
                and getattr(round_view, "has_pending_refresh", False)
                and getattr(round_view, "has_usable_docx", False)):
            act = self._more_menu.addAction("更新目录与页码 (Word)")
            act.setToolTip("启动专用 Word 实例刷新该文档的目录、页码与域")
            act.triggered.connect(lambda: self._invoke(self._on_refresh_fields))
        if self._primary_action_kind != "regenerate":
            act = self._more_menu.addAction("按当前内容生成")
            act.triggered.connect(lambda: self._invoke(self._on_regenerate_round))
        if self._primary_action_kind != "change_destination":
            act = self._more_menu.addAction("换目录并重新导出…")
            act.triggered.connect(lambda: self._invoke(self._on_change_destination))
        if self._primary_action_kind != "copy_diagnostics":
            act = self._more_menu.addAction("复制诊断")
            act.triggered.connect(self._copy_diagnostics)
        act_rec = self._more_menu.addAction("打开本次记录")
        act_rec.triggered.connect(self._open_saved_record)

        self._more_btn.setEnabled(True)
        self._more_btn.setVisible(True)

        # 固定不平铺完整工具箱：次级按钮收起至更多，避免界面拥挤与主次重复
        self._retry_btn.setEnabled(bool(round_view.has_retryable))
        self._retry_btn.setVisible(False)
        self._regenerate_btn.setEnabled(True)
        self._regenerate_btn.setVisible(False)
        self._destination_btn.setEnabled(True)
        self._destination_btn.setVisible(False)
        self._copy_diag_btn.setEnabled(True)
        self._copy_diag_btn.setVisible(False)

    def _update_rows(self, round_view) -> None:
        formats = round_view.formats if round_view else []
        keys = {item.format for item in formats}
        for key in self._format_rows.keys() - keys:
            row = self._format_rows.pop(key)
            self._rows_layout.removeWidget(row)
            row.hide()
            row.deleteLater()
        self._empty_formats.setVisible(round_view is not None and not formats)
        for position, item in enumerate(formats):
            row = self._format_rows.get(item.format)
            if row is None:
                row = _FormatRow(self)
                self._format_rows[item.format] = row
                self._rows_layout.insertWidget(position, row)
            row.update_format(
                item,
                primary=item.format == FORMAT_DOCX and item.can_open,
                refresh=(not self._running and item.format == FORMAT_DOCX and item.can_open
                         and item.status == "pending-refresh" and self._on_refresh_fields is not None),
                retry=(not self._running and item.format == FORMAT_PDF and item.status in ("failed", "pending-convert")
                       and self._on_retry_formats is not None and not _is_origin_unavailable(round_view)),
            )

    def clear(self) -> None:
        self._rounds = []
        self._current = None
        self._round_box.blockSignals(True)
        self._round_box.clear()
        self._round_box.blockSignals(False)
        self._path_generation += 1
        self._update_rows(None)
        self._summary.setText("")
        self._warning.setText("")
        self._open_directory_btn.hide()
        self._primary_btn.setVisible(False)
        self._copy_diag_btn.setVisible(False)
        self._more_btn.setVisible(False)
        self._more_menu.clear()
        for button in (self._retry_btn, self._regenerate_btn, self._settings_btn, self._destination_btn):
            button.setVisible(False)

    # --- 事件 ---

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._actions_row.apply_width(int(event.size().width()) - 8)

    def _on_round_selected(self, _index: int) -> None:
        self._render_current()
        if self._on_select_round is not None and self._current is not None:
            self._on_select_round(self._current.round_id)

    def _on_open_settings(self) -> None:
        """从旧轮打开导出设置：提交产生新轮，不改变旧轮历史。"""
        if self._on_open_settings is None or self._current is None:
            return
        self._on_open_settings(self._current)

    def _copy_delivery_note(self) -> None:
        view = self._current
        if view is None:
            return
        from PySide6.QtGui import QGuiApplication
        from doc_tool.application.export_helpers import format_delivery_note

        outputs = [getattr(f, "path", "") for f in getattr(view, "formats", []) if getattr(f, "path", "")]
        refreshed = not any(
            getattr(f, "needs_refresh", False) or "待刷新" in str(getattr(f, "message", ""))
            for f in getattr(view, "formats", [])
        )
        note = format_delivery_note(
            project_name=str(getattr(view, "project_name", "") or "文档交付"),
            version=str(getattr(view, "version", "") or ""),
            output_files=outputs,
            refreshed=refreshed,
        )
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(note)
        self._warning.setText("已复制交付说明到剪贴板。")

    def _invoke(self, callback) -> None:
        if callback is None or self._current is None:
            return
        cur = self.current_round()
        if cur is None or cur.round_id != self._current.round_id:
            self._warning.setText("当前选中的导出轮次已变更，请重新选择恢复操作。")
            return
        callback(self._current)

    def _open_format(self, fmt: str, path: str) -> None:
        if self._on_open_format is not None:
            self._on_open_format(fmt, path)

    def _locate_format(self, path: str) -> None:
        if self._on_locate_format is not None:
            self._on_locate_format(path)

    def _handle_primary_action(self) -> None:
        if self._current is None:
            return
        if self._primary_action_kind == "locate_problem":
            loc = getattr(self._current, "primary_location", None)
            if loc:
                target_path = loc.get("path") or loc.get("relPath", "")
                self._locate_source(target_path, loc.get("line"))
        elif self._primary_action_kind == "change_destination":
            self._invoke(self._on_change_destination)
        elif self._primary_action_kind == "retry":
            self._invoke(self._on_retry_formats)
        elif self._primary_action_kind == "regenerate":
            self._invoke(self._on_regenerate_round)
        elif self._primary_action_kind == "copy_diagnostics":
            self._copy_diagnostics()

    def _locate_source(self, path: str, line: Optional[int] = None) -> None:
        if self._on_locate_source is not None and path:
            self._on_locate_source(path, line)

    def _open_saved_record(self) -> None:
        if self._current is None:
            return
        path = getattr(self._current, "diagnostics_md_path", "") or getattr(self._current, "diagnostics_path", "")
        if path and Path(path).is_file():
            if self._on_open_format is not None:
                self._on_open_format("markdown", path)
            else:
                from PySide6.QtGui import QDesktopServices
                from PySide6.QtCore import QUrl
                QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        else:
            self._warning.setText("本次导出诊断记录未保存或文件不存在。")

    def _copy_diagnostics(self) -> None:
        if self._current is None:
            return
        md = getattr(self._current, "diagnostics_markdown", "")
        if md:
            from PySide6.QtGui import QGuiApplication
            clip = QGuiApplication.clipboard()
            if clip:
                clip.setText(md)
            self._warning.setText("已复制脱敏诊断报告到剪贴板。")



__all__ = ["ExportResultsView"]