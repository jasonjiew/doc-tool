# -*- coding: utf-8 -*-
"""导出设置表单（UI2-D 4.2～4.4）：把既有 ExportRequest/ExportScope/LayoutProfile
能力做成一张可直接提交的表单。

设计要点：

- 字段只映射既有契约（格式/范围/来源/目录/名称/版式/高级），不新增第二套业务状态；
- 默认值即快捷 Word 的安全默认：Word、整份、当前编辑内容、有效目录、模板、非严格；
- 基础区默认一次「开始导出」即可提交；高级区默认折叠，只暴露 LayoutProfile 已支持字段；
- 空章节选择沿用 CORE 整份回退并在摘要里明示实际策略；目录不可写时由原服务回退并报告；
- 表单关闭不丢编辑缓冲：缓冲由主窗口在提交时收集，本表单只产出请求对象。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from doc_tool.application.export.layout_profile import (
    MODE_BODY_ADAPTIVE,
    MODE_TEMPLATE,
    TABLE_EQUAL,
    TABLE_KEEP,
    TABLE_PROPORTIONAL,
    LayoutProfile,
)
from doc_tool.application.intake_contract import (
    FORMAT_DOCX,
    FORMAT_HTML,
    FORMAT_PDF,
    FORMAT_SOURCE_ZIP,
    SCOPE_CHAPTERS,
    SCOPE_CURRENT_CHAPTER,
    SCOPE_PROJECT,
    SOURCE_MODE_CURRENT_BUFFER,
    SOURCE_MODE_SAVED,
    TEMPLATE_KIND_EXISTING,
    TEMPLATE_KIND_GENERATED,
    TEMPLATE_KIND_PROJECT,
    ExportRequest,
    ExportScope,
    TemplateSelection,
    format_label,
    fresh_output_path,
    sha256_file,
)
from doc_tool.application.export_template import (
    analyze_template_style_compatibility,
    cleanup_template_staging_dir,
    create_template_staging_dir,
    generate_derived_template,
    inspect_word_template_source,
    save_derived_template,
    update_boundary_plan,
)
from doc_tool.ui.task_bridge import TaskRunner, TaskSpec

#: 可导出的格式（与 CORE 契约一致）。
FORMAT_CHOICES = (FORMAT_DOCX, FORMAT_PDF, FORMAT_HTML, FORMAT_SOURCE_ZIP)

#: 版式模式显示名。
_LAYOUT_LABELS = ((MODE_TEMPLATE, "遵循模板"), (MODE_BODY_ADAPTIVE, "正文自适应"))
_TABLE_LABELS = (
    (TABLE_KEEP, "保持原样"),
    (TABLE_PROPORTIONAL, "按比例适配"),
    (TABLE_EQUAL, "等宽均分"),
)


def build_export_request(
    *,
    project_root: str,
    formats: Sequence[str],
    scope_kind: str,
    chapters: Sequence[str] = (),
    current_chapter: str = "",
    source_mode: str,
    destination: str,
    output_name: str = "",
    document_no: Optional[str] = None,
    document_name: Optional[str] = None,
    document_version: Optional[str] = None,
    document_properties: Optional[dict] = None,
    layout_mode: str = MODE_TEMPLATE,
    image_width: str = "auto-width",
    table_width: str = TABLE_KEEP,
    repeat_header: bool = False,
    allow_row_split: bool = True,
    page_break_before_chapter: bool = False,
    landscape_chapters: Sequence[str] = (),
    variant_id: str = "",
    include_original: bool = False,
    strict: bool = False,
    refresh: bool = True,
    template_selection: Optional[TemplateSelection] = None,
) -> ExportRequest:
    """纯适配：表单字段 → 既有 ``ExportRequest``（不做业务判断）。"""
    scope = ExportScope(
        kind=scope_kind if scope_kind in (SCOPE_PROJECT, SCOPE_CURRENT_CHAPTER, SCOPE_CHAPTERS) else SCOPE_PROJECT,
        chapters=list(chapters or []) if scope_kind == SCOPE_CHAPTERS else [],
        current=current_chapter if scope_kind == SCOPE_CURRENT_CHAPTER else "",
    )
    profile = LayoutProfile(
        mode=layout_mode if layout_mode in (MODE_TEMPLATE, MODE_BODY_ADAPTIVE) else MODE_TEMPLATE,
        image_width=image_width,
        table_width=table_width,
        repeat_header=bool(repeat_header),
        allow_row_split=bool(allow_row_split),
        page_break_before_chapter=bool(page_break_before_chapter),
        landscape_chapters=list(landscape_chapters or []),
    )
    return ExportRequest(
        project_root=str(project_root or ""),
        formats=[fmt for fmt in formats if fmt] or [FORMAT_DOCX],
        scope=scope,
        source_mode=source_mode if source_mode in (SOURCE_MODE_CURRENT_BUFFER, SOURCE_MODE_SAVED) else SOURCE_MODE_CURRENT_BUFFER,
        destination=str(destination or ""),
        output_name=str(output_name or ""),
        document_no=document_no,
        document_name=document_name,
        document_version=document_version,
        document_properties=dict(document_properties or {}),
        layout_profile=profile.mode,
        layout=profile.to_dict() if hasattr(profile, "to_dict") else {},
        strict=bool(strict),
        include_original=bool(include_original),
        variant_id=str(variant_id or ""),
        refresh=bool(refresh),
        template_selection=template_selection,
    )


def describe_request(request: ExportRequest, *, total_chapters: int = 0) -> str:
    """提交前的实时摘要：模板 · 来源 · 范围 · 格式 · 版式 · 输出位置。"""
    tpl = request.effective_template_selection().display_label()
    source = "当前内容" if request.source_mode == SOURCE_MODE_CURRENT_BUFFER else "已保存版本"
    scope = request.scope.describe(total_chapters)
    formats = " / ".join(format_label(fmt) for fmt in request.formats)
    layout = dict(_LAYOUT_LABELS).get(request.layout_profile, request.layout_profile)
    suffix = "（严格模式）" if request.strict else ""
    return "{0} · {1} · {2} · {3} · {4} · {5}{6}".format(
        tpl, source, scope, formats, layout, request.destination or "（默认目录）", suffix
    )


@dataclass(frozen=True)
class ExportDraftState:
    request: ExportRequest
    source_choice: str
    chapter_count: int
    filename: str


class ExportSettingsDialog(QDialog):
    """导出设置：基础字段可直接提交，高级区折叠。"""

    def __init__(
        self,
        *,
        project_root: str = "",
        destination: str = "",
        chapters: Optional[Sequence[str]] = None,
        selectable_chapters: Optional[Sequence[str]] = None,
        current_chapter: str = "",
        unsaved_count: int = 0,
        variants: Optional[Sequence[str]] = None,
        document_no: Optional[str] = None,
        document_name: Optional[str] = None,
        document_version: str = "",
        saved_document_version: str = "",
        document_type: str = "general",
        document_properties: Optional[dict] = None,
        refresh_default: bool = True,
        property_notice: str = "",
        notice: str = "",
        conflicts: Optional[Sequence[Dict[str, Any]]] = None,
        project_template_path: str = "",
        project_template_name: str = "",
        project_heading_styles: Optional[Dict[int, str]] = None,
        project_body_style: str = "",
        template_library_factory: Optional[Callable[..., Any]] = None,
        compact: bool = False,
        default_destination: str = "",
        check_conflicts: Optional[Callable[..., Sequence[Dict[str, Any]]]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("导出设置")
        self.resize(960, 680)
        self.setMinimumSize(620, 520)
        self._project_root = str(project_root or "")
        self._compact_session = compact
        self._default_destination = str(default_destination or destination or "")
        self._refresh_default = bool(refresh_default)
        self._check_conflicts = check_conflicts
        self._chapters = list(
            selectable_chapters if selectable_chapters is not None else (chapters or [])
        )
        self._current_chapter = str(current_chapter or "")
        self._unsaved_count = int(unsaved_count or 0)
        self._conflicts = list(conflicts or [])
        self._variants = list(variants or [])
        self._request: Optional[ExportRequest] = None
        self._property_info = dict(document_properties or {})
        self._property_entries = {}
        self._custom_keys_added = set()
        self._edited_property_keys = set()
        self._has_document_fields = (document_name is not None) or bool(self._property_info)
        self._initial_document_no = str(document_no or "").strip()
        self._initial_document_name = str(document_name or "").strip()
        self._document_type = document_type
        self._current_document_version = str(document_version or "")
        self._saved_document_version = str(saved_document_version or document_version or "")
        self._version_edited = False
        self._document_no_edited = False
        self._document_name_edited = False
        self._last_synced_document_no = self._initial_document_no
        self._last_synced_document_name = self._initial_document_name
        self._last_synced_document_version = self._current_document_version

        self._project_template_path = str(project_template_path or "")
        self._project_template_name = str(project_template_name or "") or (
            Path(self._project_template_path).name if self._project_template_path else ""
        )
        self._project_heading_styles = dict(project_heading_styles or {})
        self._project_body_style = str(project_body_style or "")
        self._template_library_factory = template_library_factory
        self._staging_dir: Optional[Path] = None
        self._template_runner: Optional[TaskRunner] = None
        self._retired_template_runners: List[TaskRunner] = []
        self._template_task_seq = 0
        self._template_task_kind = ""
        self._template_last_terminal = {"kind": "", "detail": ""}
        self._dialog_closed = False
        self._word_plan = None
        self._generated_stale = False
        self._active_template = self._default_project_template_selection()
        self._last_valid_template = self._active_template
        self._last_existing_template: Optional[TemplateSelection] = None
        self._last_generated_template: Optional[TemplateSelection] = None
        self._template_poll_timer = QTimer(self)
        self._template_poll_timer.setInterval(25)
        self._template_poll_timer.timeout.connect(self._poll_template_runner)

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(12, 12, 12, 12)
        outer_layout.setSpacing(10)

        self._recovery_notice = QLabel(str(notice), self)
        self._recovery_notice.setObjectName("exportRecoveryNotice")
        self._recovery_notice.setProperty("statusTone", "warning")
        self._recovery_notice.setWordWrap(True)
        self._recovery_notice.setVisible(bool(notice))
        outer_layout.addWidget(self._recovery_notice)

        # --- 双栏主工作区：左栏（模板 / 输出与来源 / 高级），右栏（范围与章节筛选） ---
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setObjectName("exportSettingsSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        self._details_splitter = splitter
        self._views = None
        if compact:
            self._views = QStackedWidget(self)
            self._views.addWidget(splitter)
            outer_layout.addWidget(self._views, 1)
        else:
            outer_layout.addWidget(splitter, 1)

        left_scroll = QScrollArea(splitter)
        left_scroll.setObjectName("exportLeftScrollArea")
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_scroll.setWidgetResizable(True)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setMinimumWidth(0 if compact else 338)
        self._left_scroll = left_scroll
        left_content = QWidget(left_scroll)
        left_content.setObjectName("exportLeftContent")
        left_layout = QVBoxLayout(left_content)
        left_layout.setContentsMargins(0, 0, 6, 0)
        left_layout.setSpacing(10)
        left_scroll.setWidget(left_content)

        # =====================================================================
        # 左栏 Card 1：导出模板与边界预览
        # =====================================================================
        self._template_card = self._make_card("exportTemplateCard", left_content)
        tpl_card_layout = QVBoxLayout(self._template_card)
        tpl_card_layout.setContentsMargins(12, 10, 12, 10)
        tpl_card_layout.setSpacing(8)

        tpl_hdr = QHBoxLayout()
        tpl_hdr.addWidget(self._section_label("1. 导出模板"))
        tpl_hdr.addStretch(1)
        self._template_current_label = QLabel("", self._template_card)
        self._template_current_label.setObjectName("exportTemplateCurrentLabel")
        self._template_current_label.setProperty("pill", True)
        self._template_current_label.setProperty("pillTone", "muted")
        self._template_current_label.setWordWrap(False)
        tpl_hdr.addWidget(self._template_current_label)
        tpl_card_layout.addLayout(tpl_hdr)

        # 保留隐藏 ComboBox 以 100% 兼容既有接口与测试，同时以 3 选 1 分段按钮直观呈现
        self._template_mode_combo = QComboBox(self._template_card)
        self._template_mode_combo.setObjectName("exportTemplateModeCombo")
        self._template_mode_combo.addItem("使用项目模板", TEMPLATE_KIND_PROJECT)
        self._template_mode_combo.addItem("选择已有模板", TEMPLATE_KIND_EXISTING)
        self._template_mode_combo.addItem("从 Word 生成模板", TEMPLATE_KIND_GENERATED)
        self._template_mode_combo.setVisible(False)
        self._template_mode_combo.currentIndexChanged.connect(self._on_template_mode_changed)

        tpl_seg_layout, self._template_mode_group, self._template_mode_buttons = self._build_segmented_group(
            (
                (TEMPLATE_KIND_PROJECT, "项目模板"),
                (TEMPLATE_KIND_EXISTING, "已有模板"),
                (TEMPLATE_KIND_GENERATED, "生成模板"),
            ),
            self._template_mode_combo,
            self._template_card,
            prefix="exportTplModeBtn",
        )
        self._template_mode_buttons[TEMPLATE_KIND_PROJECT].setToolTip(
            "使用当前项目默认模板（template/template.docx）"
        )
        self._template_mode_buttons[TEMPLATE_KIND_EXISTING].setToolTip(
            "选择已有 .docx 模板文件或从模板库选取"
        )
        self._template_mode_buttons[TEMPLATE_KIND_GENERATED].setToolTip(
            "从任意 Word (.docx) 清除正文并生成导出模板"
        )
        tpl_card_layout.addLayout(tpl_seg_layout)

        self._tpl_project_hint = QLabel(
            "默认沿用当前项目 template/template.docx 的封面、目录、页眉页脚与标题样式。",
            self._template_card,
        )
        self._tpl_project_hint.setObjectName("statusMuted")
        self._tpl_project_hint.setWordWrap(True)
        tpl_card_layout.addWidget(self._tpl_project_hint)

        self._tpl_existing_row = QWidget(self._template_card)
        existing_row_layout = QHBoxLayout(self._tpl_existing_row)
        existing_row_layout.setContentsMargins(0, 2, 0, 0)
        existing_row_layout.setSpacing(6)
        self._pick_existing_file_btn = QPushButton("选择模板文件…", self._tpl_existing_row)
        self._pick_existing_file_btn.setObjectName("exportPickExistingTemplateBtn")
        self._pick_existing_file_btn.setProperty("btnRole", "secondary")
        self._pick_existing_file_btn.clicked.connect(self._on_pick_existing_file)
        existing_row_layout.addWidget(self._pick_existing_file_btn)

        self._pick_library_btn = QPushButton("从模板库选择…", self._tpl_existing_row)
        self._pick_library_btn.setObjectName("exportPickLibraryTemplateBtn")
        self._pick_library_btn.setProperty("btnRole", "secondary")
        self._pick_library_btn.clicked.connect(self._on_pick_from_library)
        existing_row_layout.addWidget(self._pick_library_btn)
        existing_row_layout.addStretch(1)
        self._tpl_existing_row.setVisible(False)
        tpl_card_layout.addWidget(self._tpl_existing_row)

        self._word_preview_panel = QWidget(self._template_card)
        self._word_preview_panel.setObjectName("exportWordPreviewPanel")
        preview_layout = QVBoxLayout(self._word_preview_panel)
        preview_layout.setContentsMargins(0, 2, 0, 0)
        preview_layout.setSpacing(6)

        word_src_row = QHBoxLayout()
        word_src_row.setSpacing(6)
        self._pick_source_word_btn = QPushButton("选择 Word…", self._word_preview_panel)
        self._pick_source_word_btn.setObjectName("exportPickWordSourceBtn")
        self._pick_source_word_btn.setProperty("btnRole", "secondary")
        self._pick_source_word_btn.setToolTip("选择任意 .docx 作为来源，预览并调整正文清除起点")
        self._pick_source_word_btn.clicked.connect(self._on_pick_source_word)
        word_src_row.addWidget(self._pick_source_word_btn)

        self._save_generated_btn = QPushButton("另存为独立模板…", self._word_preview_panel)
        self._save_generated_btn.setObjectName("exportSaveGeneratedTemplateBtn")
        self._save_generated_btn.setProperty("btnRole", "compact")
        self._save_generated_btn.setEnabled(False)
        self._save_generated_btn.clicked.connect(self._on_save_generated_template)
        word_src_row.addWidget(self._save_generated_btn)
        word_src_row.addStretch(1)
        preview_layout.addLayout(word_src_row)

        self._boundary_summary_label = QLabel(
            "选择任意 .docx 后自动识别正文首个一级标题；点击下方条目可调整清除起点。",
            self._word_preview_panel,
        )
        self._boundary_summary_label.setWordWrap(True)
        self._boundary_summary_label.setObjectName("statusMuted")
        preview_layout.addWidget(self._boundary_summary_label)

        self._boundary_list = QListWidget(self._word_preview_panel)
        self._boundary_list.setObjectName("exportWordBoundaryList")
        self._boundary_list.setAlternatingRowColors(True)
        self._boundary_list.setMinimumHeight(140)
        self._boundary_list.setMaximumHeight(210)
        self._boundary_list.currentRowChanged.connect(self._on_boundary_row_selected)
        preview_layout.addWidget(self._boundary_list)

        preview_actions = QHBoxLayout()
        preview_actions.setSpacing(6)
        self._use_default_cut_btn = QPushButton("恢复默认起点", self._word_preview_panel)
        self._use_default_cut_btn.setObjectName("exportUseDefaultBoundaryBtn")
        self._use_default_cut_btn.setProperty("btnRole", "compact")
        self._use_default_cut_btn.setEnabled(False)
        self._use_default_cut_btn.clicked.connect(self._on_restore_default_boundary)
        preview_actions.addWidget(self._use_default_cut_btn)

        self._cancel_template_task_btn = QPushButton("取消操作", self._word_preview_panel)
        self._cancel_template_task_btn.setObjectName("exportCancelTemplateTaskBtn")
        self._cancel_template_task_btn.setProperty("btnRole", "compact")
        self._cancel_template_task_btn.setVisible(False)
        self._cancel_template_task_btn.clicked.connect(self._cancel_running_template_task)
        preview_actions.addWidget(self._cancel_template_task_btn)
        preview_actions.addStretch(1)

        self._generate_template_btn = QPushButton("生成并选用此模板", self._word_preview_panel)
        self._generate_template_btn.setObjectName("exportGenerateTemplateBtn")
        self._generate_template_btn.setProperty("btnRole", "secondary")
        self._generate_template_btn.setEnabled(False)
        self._generate_template_btn.clicked.connect(self._on_generate_template_clicked)
        preview_actions.addWidget(self._generate_template_btn)
        preview_layout.addLayout(preview_actions)
        self._word_preview_panel.setVisible(False)
        tpl_card_layout.addWidget(self._word_preview_panel)

        self._template_status_label = QLabel("", self._template_card)
        self._template_status_label.setObjectName("exportTemplateStatusLabel")
        self._template_status_label.setProperty("statusTone", "neutral")
        self._template_status_label.setWordWrap(True)
        self._template_status_label.setVisible(False)
        tpl_card_layout.addWidget(self._template_status_label)
        left_layout.addWidget(self._template_card)

        # =====================================================================
        # 左栏 Card 2：输出与内容来源（紧凑表单）
        # =====================================================================
        self._output_card = self._make_card("exportOutputCard", left_content)
        out_card_layout = QVBoxLayout(self._output_card)
        out_card_layout.setContentsMargins(12, 10, 12, 10)
        out_card_layout.setSpacing(8)
        out_card_layout.addWidget(self._section_label("2. 输出与内容"))

        out_form = QFormLayout()
        out_form.setContentsMargins(0, 0, 0, 0)
        out_form.setHorizontalSpacing(10)
        out_form.setVerticalSpacing(8)
        out_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        out_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        formats_container = QWidget(self._output_card)
        formats_box_layout = QVBoxLayout(formats_container)
        formats_box_layout.setContentsMargins(0, 0, 0, 0)
        formats_box_layout.setSpacing(4)
        formats_grid = QGridLayout()
        formats_grid.setContentsMargins(0, 0, 0, 0)
        formats_grid.setHorizontalSpacing(14)
        formats_grid.setVerticalSpacing(4)
        self._format_boxes = {}
        for idx, fmt in enumerate(FORMAT_CHOICES):
            box = QCheckBox(format_label(fmt), formats_container)
            box.setChecked(fmt == FORMAT_DOCX)
            box.toggled.connect(self._refresh_summary)
            self._format_boxes[fmt] = box
            formats_grid.addWidget(box, idx // 2, idx % 2)
        formats_grid.setColumnStretch(2, 1)
        formats_box_layout.addLayout(formats_grid)

        self._filename_preview = QLabel("", formats_container)
        self._filename_preview.setProperty("strong", True)
        self._filename_preview.setWordWrap(True)
        formats_box_layout.addWidget(self._filename_preview)

        self._format_hint = QLabel(
            "PDF 需要本机可用的转换环境；缺少时其它格式仍会生成并单独标注。",
            formats_container,
        )
        self._format_hint.setObjectName("statusMuted")
        self._format_hint.setWordWrap(True)
        formats_box_layout.addWidget(self._format_hint)
        out_form.addRow("导出格式", formats_container)

        dest_container = QWidget(self._output_card)
        dest_row = QHBoxLayout(dest_container)
        dest_row.setContentsMargins(0, 0, 0, 0)
        dest_row.setSpacing(6)
        self._destination_entry = QLineEdit(dest_container)
        self._destination_entry.setText(str(destination or ""))
        self._destination_entry.setPlaceholderText("默认项目 output 目录")
        self._destination_entry.textChanged.connect(self._refresh_summary)
        dest_row.addWidget(self._destination_entry, 1)
        browse_btn = QPushButton("选择目录…", dest_container)
        browse_btn.setObjectName("exportBrowseDestinationBtn")
        browse_btn.setProperty("btnRole", "compact")
        browse_btn.clicked.connect(self._pick_destination)
        dest_row.addWidget(browse_btn)
        out_form.addRow("输出目录", dest_container)

        self._name_entry = QLineEdit(self._output_card)
        self._name_entry.setPlaceholderText("留空＝按文档编号与版本自动命名")
        self._name_entry.setToolTip("留空使用文件编号、文件名称和版本；遇到同名文件时自动使用新文件名。")
        self._name_entry.textChanged.connect(self._refresh_summary)
        out_form.addRow("文件名", self._name_entry)

        source_container = QWidget(self._output_card)
        source_col = QVBoxLayout(source_container)
        source_col.setContentsMargins(0, 0, 0, 0)
        source_col.setSpacing(4)
        self._source_combo = QComboBox(source_container)
        self._source_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._source_combo.setMinimumContentsLength(10)
        self._populate_source_choices(
            "" if self._conflicts else (
                SOURCE_MODE_CURRENT_BUFFER if compact or self._unsaved_count else SOURCE_MODE_SAVED
            )
        )
        self._source_combo.currentIndexChanged.connect(self._on_source_changed)
        source_col.addWidget(self._source_combo)
        self._source_hint = QLabel("", source_container)
        self._source_hint.setObjectName("statusMuted")
        self._source_hint.setWordWrap(True)
        source_col.addWidget(self._source_hint)
        out_form.addRow("内容来源", source_container)
        out_card_layout.addLayout(out_form)
        left_layout.addWidget(self._output_card)

        # =====================================================================
        # 左栏 Card 3：高级设置（默认折叠）
        # =====================================================================
        self._advanced_box = QGroupBox("高级设置（默认折叠）", left_content)
        self._advanced_box.setCheckable(True)
        self._advanced_box.setChecked(False)
        advanced_wrapper = QVBoxLayout(self._advanced_box)
        self._advanced_content = QWidget(self._advanced_box)
        advanced_layout = QVBoxLayout(self._advanced_content)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_wrapper.addWidget(self._advanced_content)
        self._advanced_content.setVisible(False)
        self._advanced_box.toggled.connect(self._on_advanced_toggled)

        # Word 字段刷新
        self._refresh_box = QCheckBox("启用 Word 字段刷新", self._advanced_box)
        self._refresh_box.setChecked(bool(refresh_default))
        self._refresh_box.setToolTip("使用本机 Microsoft Word 刷新文档目录、页码及文档属性域；若当前机器未安装 Word 可取消勾选")
        self._refresh_box.toggled.connect(self._refresh_summary)
        advanced_layout.addWidget(self._refresh_box)

        # 文档属性设置（文件编号、名称、版本及 DOCPROPERTY 域）
        if self._has_document_fields:
            prop_group = QGroupBox("文档属性设置", self._advanced_box)
            prop_group.setToolTip("对应 Word 文档属性与 DOCPROPERTY 域代码")
            self._prop_group = prop_group
            prop_layout = QVBoxLayout(prop_group)

            sync_row = QHBoxLayout()
            self._sync_template_btn = QPushButton("重新扫描底模", prop_group)
            self._sync_template_btn.setProperty("btnRole", "compact")
            self._sync_template_btn.setToolTip("从当前所选模板重新扫描所有属性及正文/页眉页脚域代码")
            self._sync_template_btn.clicked.connect(self._on_sync_from_template)
            sync_row.addWidget(self._sync_template_btn)

            self._sync_project_btn = QPushButton("从项目资料带入", prop_group)
            self._sync_project_btn.setProperty("btnRole", "compact")
            self._sync_project_btn.setToolTip("从当前项目的清单和修订记录一键回填编号、名称、版本与标题")
            self._sync_project_btn.clicked.connect(self._on_sync_from_project)
            sync_row.addWidget(self._sync_project_btn)

            sync_row.addStretch(1)
            prop_layout.addLayout(sync_row)

            self._prop_sync_status = QLabel("", prop_group)
            self._prop_sync_status.setObjectName("statusMuted")
            self._prop_sync_status.setWordWrap(True)
            self._prop_sync_status.setVisible(False)
            prop_layout.addWidget(self._prop_sync_status)

            form = QFormLayout()
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            self._document_no = QLineEdit(str(document_no or ""), prop_group)
            self._document_name = QLineEdit(str(document_name or ""), prop_group)
            self._document_version = QLineEdit(self._current_document_version, prop_group)
            for label, entry in (("文件编号", self._document_no), ("文件名称", self._document_name), ("版本", self._document_version)):
                form.addRow(label, entry)
                entry.textChanged.connect(self._refresh_summary)
            self._document_no.textEdited.connect(self._mark_document_no_edited)
            self._document_name.textEdited.connect(self._mark_document_name_edited)
            self._document_version.textEdited.connect(self._mark_version_edited)
            prop_layout.addLayout(form)

            self._document_hint = QLabel("用于填充封面、页眉页脚和正文中的文档属性字段（仅对本次导出生效）。", prop_group)
            self._document_hint.setWordWrap(True)
            self._document_hint.setObjectName("statusMuted")
            prop_layout.addWidget(self._document_hint)

            if property_notice:
                property_warning = QLabel(str(property_notice), prop_group)
                property_warning.setWordWrap(True)
                prop_layout.addWidget(property_warning)

            self._properties_container = QWidget(prop_group)
            self._properties_container_layout = QVBoxLayout(self._properties_container)
            self._properties_container_layout.setContentsMargins(0, 0, 0, 0)
            self._properties_container_layout.setSpacing(8)
            prop_layout.addWidget(self._properties_container)

            self._rebuild_property_groups()
            advanced_layout.addWidget(prop_group)
        else:
            self._document_no = None
            self._document_name = None
            self._document_version = None

        adv_form = QFormLayout()
        adv_form.setContentsMargins(0, 0, 0, 0)
        adv_form.setHorizontalSpacing(10)
        adv_form.setVerticalSpacing(6)
        adv_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        self._layout_combo = QComboBox(self._advanced_box)
        self._layout_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._layout_combo.setMinimumContentsLength(8)
        for value, label in _LAYOUT_LABELS:
            self._layout_combo.addItem(label, value)
        self._layout_combo.currentIndexChanged.connect(self._refresh_summary)
        adv_form.addRow("版式策略", self._layout_combo)

        self._image_combo = QComboBox(self._advanced_box)
        self._image_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._image_combo.setMinimumContentsLength(8)
        self._image_combo.addItem("自适应页宽", "auto-width")
        self._image_combo.addItem("保持原始", "keep")
        self._image_combo.currentIndexChanged.connect(self._refresh_summary)
        adv_form.addRow("图片宽度", self._image_combo)

        self._table_combo = QComboBox(self._advanced_box)
        self._table_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._table_combo.setMinimumContentsLength(8)
        for value, label in _TABLE_LABELS:
            self._table_combo.addItem(label, value)
        self._table_combo.currentIndexChanged.connect(self._refresh_summary)
        adv_form.addRow("表格列宽", self._table_combo)

        table_flags_row = QHBoxLayout()
        table_flags_row.setSpacing(10)
        self._repeat_header = QCheckBox("表头跨页重复", self._advanced_box)
        self._repeat_header.toggled.connect(self._refresh_summary)
        table_flags_row.addWidget(self._repeat_header)
        self._allow_split = QCheckBox("允许行跨页", self._advanced_box)
        self._allow_split.setChecked(True)
        self._allow_split.toggled.connect(self._refresh_summary)
        table_flags_row.addWidget(self._allow_split)
        table_flags_row.addStretch(1)
        advanced_layout.addLayout(adv_form)
        advanced_layout.addLayout(table_flags_row)

        page_row = QHBoxLayout()
        page_row.setSpacing(8)
        self._page_break = QCheckBox("章前分页", self._advanced_box)
        self._page_break.toggled.connect(self._refresh_summary)
        page_row.addWidget(self._page_break)
        page_row.addWidget(QLabel("横向章节数：", self._advanced_box))
        self._landscape_count = QSpinBox(self._advanced_box)
        self._landscape_count.setRange(0, len(self._chapters))
        self._landscape_count.valueChanged.connect(self._refresh_summary)
        page_row.addWidget(self._landscape_count)
        page_row.addStretch(1)
        advanced_layout.addLayout(page_row)
        self._landscape_hint = QLabel("横向章节仅对所选章节按文档顺序生效。", self._advanced_box)
        self._landscape_hint.setObjectName("statusMuted")
        self._landscape_hint.setWordWrap(True)
        advanced_layout.addWidget(self._landscape_hint)

        variant_form = QFormLayout()
        variant_form.setContentsMargins(0, 0, 0, 0)
        variant_form.setHorizontalSpacing(10)
        variant_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self._variant_combo = QComboBox(self._advanced_box)
        self._variant_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._variant_combo.setMinimumContentsLength(8)
        self._variant_combo.addItem("（不使用变体）", "")
        for variant in self._variants:
            self._variant_combo.addItem(str(variant), str(variant))
        self._variant_combo.setEnabled(bool(self._variants))
        self._variant_combo.currentIndexChanged.connect(self._refresh_summary)
        variant_form.addRow("文档变体", self._variant_combo)
        advanced_layout.addLayout(variant_form)

        option_row = QHBoxLayout()
        option_row.setSpacing(10)
        self._include_original = QCheckBox("纳入原件", self._advanced_box)
        self._include_original.toggled.connect(self._refresh_summary)
        option_row.addWidget(self._include_original)
        self._strict = QCheckBox("严格模式", self._advanced_box)
        self._strict.toggled.connect(self._refresh_summary)
        option_row.addWidget(self._strict)
        option_row.addStretch(1)
        advanced_layout.addLayout(option_row)
        self._advanced_hint = QLabel(
            "严格模式默认关闭：打开后未达标格式会在结果中单列，不阻断其它格式。",
            self._advanced_box,
        )
        self._advanced_hint.setObjectName("statusMuted")
        self._advanced_hint.setWordWrap(True)
        advanced_layout.addWidget(self._advanced_hint)
        left_layout.addWidget(self._advanced_box)
        left_layout.addStretch(1)

        # =====================================================================
        # 右栏 Card：导出范围与章节选择工作区
        # =====================================================================
        self._scope_card = self._make_card("exportScopeCard", splitter)
        self._scope_card.setMinimumWidth(250)
        scope_card_layout = QVBoxLayout(self._scope_card)
        scope_card_layout.setContentsMargins(12, 10, 12, 10)
        scope_card_layout.setSpacing(8)

        scope_hdr = QHBoxLayout()
        scope_hdr.addWidget(self._section_label("3. 导出范围与章节"))
        scope_hdr.addStretch(1)
        self._scope_count_pill = QLabel("", self._scope_card)
        self._scope_count_pill.setObjectName("exportScopeCountPill")
        self._scope_count_pill.setProperty("pill", True)
        self._scope_count_pill.setProperty("pillTone", "accent")
        scope_hdr.addWidget(self._scope_count_pill)
        scope_card_layout.addLayout(scope_hdr)

        self._scope_combo = QComboBox(self._scope_card)
        self._scope_combo.addItem("整份文档", SCOPE_PROJECT)
        self._scope_combo.addItem(
            "当前章：{0}".format(Path(self._current_chapter).name or "（未打开章节）"),
            SCOPE_CURRENT_CHAPTER,
        )
        self._scope_combo.addItem("所选章节", SCOPE_CHAPTERS)
        self._scope_combo.setVisible(False)
        self._scope_combo.currentIndexChanged.connect(self._on_scope_changed)

        scope_seg_layout, self._scope_mode_group, self._scope_mode_buttons = self._build_segmented_group(
            (
                (SCOPE_PROJECT, "整份文档"),
                (SCOPE_CURRENT_CHAPTER, "当前章节"),
                (SCOPE_CHAPTERS, "指定章节"),
            ),
            self._scope_combo,
            self._scope_card,
            prefix="exportScopeModeBtn",
        )
        if not self._current_chapter:
            self._scope_mode_buttons[SCOPE_CURRENT_CHAPTER].setToolTip("当前未打开任何章节")
        else:
            self._scope_mode_buttons[SCOPE_CURRENT_CHAPTER].setToolTip(self._current_chapter)
        scope_card_layout.addLayout(scope_seg_layout)

        # 非“指定章节”模式时在右栏显示本次范围概览（避免右栏空白）
        self._scope_overview_panel = QWidget(self._scope_card)
        self._scope_overview_panel.setObjectName("exportScopeOverviewPanel")
        ov_layout = QVBoxLayout(self._scope_overview_panel)
        ov_layout.setContentsMargins(0, 2, 0, 0)
        ov_layout.setSpacing(6)
        self._scope_overview_label = QLabel("", self._scope_overview_panel)
        self._scope_overview_label.setObjectName("statusMuted")
        self._scope_overview_label.setWordWrap(True)
        ov_layout.addWidget(self._scope_overview_label)

        self._scope_overview_list = QListWidget(self._scope_overview_panel)
        self._scope_overview_list.setObjectName("exportScopeOverviewList")
        self._scope_overview_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self._scope_overview_list.setAlternatingRowColors(True)
        ov_layout.addWidget(self._scope_overview_list, 1)
        scope_card_layout.addWidget(self._scope_overview_panel, 1)

        # “指定章节”模式时的搜索、过滤、批处理与全高列表
        self._chapter_toolbar = QWidget(self._scope_card)
        self._chapter_toolbar.setObjectName("exportChapterToolbar")
        chap_bar = QVBoxLayout(self._chapter_toolbar)
        chap_bar.setContentsMargins(0, 2, 0, 0)
        chap_bar.setSpacing(6)

        search_row = QHBoxLayout()
        search_row.setSpacing(6)
        self._chapter_search = QLineEdit(self._chapter_toolbar)
        self._chapter_search.setObjectName("exportChapterSearch")
        self._chapter_search.setClearButtonEnabled(True)
        self._chapter_search.setPlaceholderText("按章节标题或路径搜索（跨筛选保留已勾选）…")
        self._chapter_search.textChanged.connect(self._filter_chapter_list)
        search_row.addWidget(self._chapter_search, 1)

        self._only_checked_btn = QToolButton(self._chapter_toolbar)
        self._only_checked_btn.setObjectName("exportOnlyCheckedBtn")
        self._only_checked_btn.setText("仅看已选")
        self._only_checked_btn.setCheckable(True)
        self._only_checked_btn.setToolTip("仅显示当前已勾选章节，便于长文档复核")
        self._only_checked_btn.toggled.connect(self._filter_chapter_list)
        search_row.addWidget(self._only_checked_btn)
        chap_bar.addLayout(search_row)

        batch_row = QHBoxLayout()
        batch_row.setSpacing(6)
        self._check_filtered_btn = QPushButton("全选筛选", self._chapter_toolbar)
        self._check_filtered_btn.setObjectName("exportCheckFilteredBtn")
        self._check_filtered_btn.setProperty("btnRole", "compact")
        self._check_filtered_btn.setToolTip("勾选当前搜索筛选出的全部章节")
        self._check_filtered_btn.clicked.connect(lambda: self._check_filtered_chapters(True))
        batch_row.addWidget(self._check_filtered_btn)

        self._uncheck_filtered_btn = QPushButton("取消筛选", self._chapter_toolbar)
        self._uncheck_filtered_btn.setObjectName("exportUncheckFilteredBtn")
        self._uncheck_filtered_btn.setProperty("btnRole", "compact")
        self._uncheck_filtered_btn.setToolTip("取消勾选当前搜索筛选出的章节")
        self._uncheck_filtered_btn.clicked.connect(lambda: self._check_filtered_chapters(False))
        batch_row.addWidget(self._uncheck_filtered_btn)
        batch_row.addStretch(1)

        self._clear_chapters_btn = QPushButton("清空", self._chapter_toolbar)
        self._clear_chapters_btn.setObjectName("exportClearChaptersBtn")
        self._clear_chapters_btn.setProperty("btnRole", "compact")
        self._clear_chapters_btn.setToolTip("清空全部已勾选项")
        self._clear_chapters_btn.clicked.connect(self._clear_all_chapters)
        batch_row.addWidget(self._clear_chapters_btn)
        chap_bar.addLayout(batch_row)
        self._chapter_toolbar.setVisible(False)
        scope_card_layout.addWidget(self._chapter_toolbar)

        self._chapter_list = QListWidget(self._scope_card)
        self._chapter_list.setObjectName("exportChapterList")
        self._chapter_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self._chapter_list.setAlternatingRowColors(True)
        self._chapter_list.setMinimumHeight(200)
        for chapter in self._chapters:
            display = self._format_chapter_display(chapter)
            item = QListWidgetItem(display, self._chapter_list)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, chapter)
            item.setToolTip(chapter)
        self._chapter_list.itemChanged.connect(self._on_chapter_item_changed)
        self._chapter_list.setVisible(False)
        scope_card_layout.addWidget(self._chapter_list, 1)

        self._chapter_hint = QLabel("", self._scope_card)
        self._chapter_hint.setObjectName("exportChapterHint")
        self._chapter_hint.setProperty("statusTone", "neutral")
        self._chapter_hint.setWordWrap(True)
        scope_card_layout.addWidget(self._chapter_hint)

        splitter.addWidget(left_scroll)
        splitter.addWidget(self._scope_card)
        splitter.setStretchFactor(0, 11)
        splitter.setStretchFactor(1, 9)
        splitter.setSizes([510, 410])

        # =====================================================================
        # 底部固定操作栏（始终可见，不随滚动区滚走）
        # =====================================================================
        footer_line = QFrame(self)
        footer_line.setFrameShape(QFrame.Shape.HLine)
        footer_line.setFrameShadow(QFrame.Shadow.Sunken)
        outer_layout.addWidget(footer_line)

        self._summary = QLabel("", self)
        self._summary.setObjectName("statusMuted")
        self._summary.setWordWrap(True)
        outer_layout.addWidget(self._summary)

        self._error_label = QLabel("", self)
        self._error_label.setObjectName("exportErrorLabel")
        self._error_label.setProperty("statusTone", "failure")
        self._error_label.setWordWrap(True)
        self._error_label.setVisible(False)
        outer_layout.addWidget(self._error_label)

        self._buttons = QDialogButtonBox(self)
        self._submit_btn = self._buttons.addButton(
            "开始导出", QDialogButtonBox.ButtonRole.AcceptRole
        )
        self._submit_btn.setProperty("btnRole", "primary")
        self._cancel_btn = self._buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self._cancel_btn.setProperty("btnRole", "secondary")
        self._buttons.accepted.connect(self._on_submit)
        outer_layout.addWidget(self._buttons)
        self._buttons.rejected.connect(self.reject)
        self._submit_btn.setDefault(True)
        if compact:
            self._build_compact_confirmation(outer_layout)

        self._on_scope_changed(0)
        self._sync_template_controls()
        self._refresh_summary()
        if compact:
            self._set_confirmation_view(True)

    def _populate_source_choices(self, choice: str) -> None:
        combo = self._source_combo
        previous = combo.blockSignals(True)
        combo.clear()
        if self._conflicts:
            combo.addItem("内容冲突，请选择来源", "")
            combo.addItem("采用窗口修改", SOURCE_MODE_CURRENT_BUFFER)
            combo.addItem("采用磁盘修改", SOURCE_MODE_SAVED)
        else:
            combo.addItem("当前编辑内容", SOURCE_MODE_CURRENT_BUFFER)
            combo.addItem("已保存版本", SOURCE_MODE_SAVED)
        combo.setCurrentIndex(max(0, combo.findData(choice)))
        combo.blockSignals(previous)

    def _build_compact_confirmation(self, outer_layout) -> None:
        self._compact_page = QWidget(self)
        self._compact_page.setObjectName("exportQuickConfirmation")
        self._views.addWidget(self._compact_page)
        form = QFormLayout(self._compact_page)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        def summary_row(label, action, callback):
            row = QWidget(self._compact_page)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            value = QLabel(row)
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setWordWrap(True)
            value.setMinimumWidth(160)
            layout.addWidget(value, 1)
            button = QPushButton(action, row)
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            layout.addWidget(button)
            form.addRow(label, row)
            return value

        self._compact_scope = summary_row("范围", "改选章节…", self._focus_chapter_settings)
        source = QWidget(self._compact_page)
        source_layout = QHBoxLayout(source)
        source_layout.setContentsMargins(0, 0, 0, 0)
        self._compact_source = QComboBox(source)
        self._compact_source.setObjectName("exportQuickSource")
        source_layout.addWidget(self._compact_source, 1)
        self._compact_conflict_options = QButtonGroup(source)
        self._compact_conflict_buttons = {}
        for key, caption in (
            (SOURCE_MODE_CURRENT_BUFFER, "采用窗口修改"),
            (SOURCE_MODE_SAVED, "采用磁盘修改"),
        ):
            button = QPushButton(caption, source)
            button.setCheckable(True)
            button.setAutoDefault(False)
            button.clicked.connect(
                lambda _, mode=key: self._select_combo_data(self._source_combo, mode)
            )
            self._compact_conflict_options.addButton(button)
            self._compact_conflict_buttons[key] = button
            source_layout.addWidget(button)
        form.addRow("内容", source)
        self._compact_source_hint = QLabel(self._compact_page)
        self._compact_source_hint.setWordWrap(True)
        self._compact_source_hint.setTextFormat(Qt.TextFormat.PlainText)
        self._compact_source_hint.setObjectName("statusMuted")
        form.addRow("", self._compact_source_hint)
        self._compact_template = summary_row("模板", "更换模板…", self._focus_template_settings)

        output = QWidget(self._compact_page)
        output_layout = QVBoxLayout(output)
        output_layout.setContentsMargins(0, 0, 0, 0)
        self._compact_name = QLineEdit(output)
        self._compact_name.setObjectName("exportQuickFilename")
        self._compact_name.setToolTip("编辑自定义文件名，留空时自动命名")
        output_layout.addWidget(self._compact_name)
        directory_row = QHBoxLayout()
        self._compact_destination = QLineEdit(output)
        self._compact_destination.setObjectName("exportQuickDestination")
        directory_row.addWidget(self._compact_destination, 1)
        choose = QPushButton("改目录…", output)
        choose.setAutoDefault(False)
        choose.clicked.connect(self._pick_destination)
        directory_row.addWidget(choose)
        output_layout.addLayout(directory_row)
        form.addRow("输出", output)

        self._compact_source.currentIndexChanged.connect(
            lambda index: self._source_combo.setCurrentIndex(index)
        )
        self._compact_destination.textChanged.connect(self._destination_entry.setText)
        self._compact_name.textChanged.connect(self._name_entry.setText)
        self._toggle_details = QPushButton(self)
        self._toggle_details.setObjectName("exportToggleDetails")
        self._toggle_details.setAutoDefault(False)
        self._toggle_details.clicked.connect(
            lambda: self._set_confirmation_view(self._views.currentWidget() is not self._compact_page)
        )
        outer_layout.insertWidget(1, self._toggle_details, alignment=Qt.AlignmentFlag.AlignLeft)

    def _focus_chapter_settings(self) -> None:
        self._set_confirmation_view(False, focus=False)
        self._select_combo_data(self._scope_combo, SCOPE_CHAPTERS)
        self._chapter_search.setFocus()

    def _focus_template_settings(self) -> None:
        self._set_confirmation_view(False, focus=False)
        self._left_scroll.ensureWidgetVisible(self._template_card, 0, 0)
        self._template_mode_buttons[self.template_kind()].setFocus()

    def _set_confirmation_view(self, compact: bool, *, focus: bool = True) -> None:
        page = self._compact_page if compact else self._details_splitter
        self._views.setCurrentWidget(page)
        other = self._details_splitter if compact else self._compact_page
        other.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._toggle_details.setText("详细设置（多格式、选章、排版）…" if compact else "← 返回简洁确认")
        self.setWindowTitle("导出 Word" if compact else "导出设置")
        available = (self.parentWidget() or self).screen().availableGeometry()
        width = min(560 if compact else 960, int(available.width() * 0.92))
        limit_height = int(available.height() * 0.88)
        self.setMinimumSize(0, 0)
        self.layout().activate()
        height = min(self.sizeHint().height() if compact else 680, limit_height)
        self.resize(width, height)
        if self.isVisible():
            frame = self.frameGeometry()
            frame.moveCenter(available.center())
            self.move(frame.topLeft())
        if focus and compact:
            self._submit_btn.setFocus()
        self._refresh_summary()

    def _advanced_custom_labels(self, request: ExportRequest) -> List[str]:
        """简洁确认页不显示的高级字段一旦偏离默认值，就在这里点名，避免静默提交。"""
        layout = dict(request.layout or {})
        labels: List[str] = []
        if request.strict:
            labels.append("严格模式")
        if request.layout_profile != MODE_TEMPLATE:
            labels.append("正文自适应排版")
        if str(layout.get("image_width") or "auto-width") != "auto-width":
            labels.append("图片原始宽度")
        if str(layout.get("table_width") or TABLE_KEEP) != TABLE_KEEP:
            labels.append("表格列宽适配")
        if layout.get("repeat_header"):
            labels.append("表头跨页重复")
        if layout.get("allow_row_split") is False:
            labels.append("禁止行跨页")
        if layout.get("page_break_before_chapter"):
            labels.append("章前分页")
        landscape = list(layout.get("landscape_chapters") or [])
        if landscape:
            labels.append("横向页面 {0} 章".format(len(landscape)))
        if bool(request.refresh) != bool(getattr(self, "_refresh_default", True)):
            labels.append("字段刷新" if request.refresh else "关闭字段刷新")
        if request.include_original:
            labels.append("纳入原件")
        if request.variant_id:
            labels.append("文档变体")
        return labels

    def _update_compact_draft(self, draft: ExportDraftState) -> None:
        request = draft.request
        scope = request.scope
        self._compact_scope.setText(
            "请选择章节" if scope.kind == SCOPE_CHAPTERS and not scope.chapters
            else scope.describe(draft.chapter_count)
        )
        self._compact_template.setText(request.effective_template_selection().display_label())
        self._compact_source_hint.setText(self._source_hint.text())
        self._compact_source.setVisible(not self._conflicts)
        self._compact_conflict_options.setExclusive(False)
        self._sync_segmented_buttons(self._compact_conflict_buttons, draft.source_choice)
        self._compact_conflict_options.setExclusive(True)
        for button in self._compact_conflict_buttons.values():
            button.setVisible(bool(self._conflicts))
        if self._compact_source.count() != self._source_combo.count():
            blocked = self._compact_source.blockSignals(True)
            self._compact_source.clear()
            for index in range(self._source_combo.count()):
                self._compact_source.addItem(self._source_combo.itemText(index))
            self._compact_source.blockSignals(blocked)
        for widget, value in (
            (self._compact_source, self._source_combo.currentIndex()),
            (self._compact_name, self._name_entry.text()),
            (self._compact_destination, self._destination_entry.text()),
        ):
            blocked = widget.blockSignals(True)
            if widget is self._compact_source:
                widget.setCurrentIndex(value)
            else:
                widget.setText(value)
            widget.blockSignals(blocked)
        self._compact_name.setPlaceholderText(draft.filename or "按文档编号、名称和版本命名")
        self._compact_name.setToolTip(draft.filename or "留空时自动命名")
        advanced = self._advanced_custom_labels(request)
        custom = (
            scope.kind != SCOPE_PROJECT or request.formats != [FORMAT_DOCX]
            or request.effective_template_selection().kind != TEMPLATE_KIND_PROJECT
            or draft.source_choice == SOURCE_MODE_SAVED or bool(request.output_name)
            or bool(advanced)
        )
        compact_visible = self._views.currentWidget() is self._compact_page
        self._summary.setVisible(not compact_visible or custom)
        if compact_visible and advanced:
            self._summary.setText(
                self._summary.text() + "\n已自定义：" + "、".join(advanced)
            )
        self._submit_btn.setEnabled(bool(draft.source_choice))

    # --- 小工具 ---

    def _rebuild_property_groups(
        self,
        *,
        old_info: Optional[Dict[str, dict]] = None,
        reset_values: bool = False,
    ) -> None:
        """根据 self._property_info 分类构建/刷新业务自定义属性、内置标准属性与其他元数据。"""
        if not hasattr(self, "_properties_container_layout"):
            return
        while self._properties_container_layout.count():
            item = self._properties_container_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        if reset_values:
            previous_values = {}
        else:
            baseline_info = self._property_info if old_info is None else old_info
            previous_values = {}
            for k, entry in self._property_entries.items():
                text = entry.text()
                old_val = str((baseline_info or {}).get(k, {}).get("value") or "")
                if k in self._edited_property_keys or k in self._custom_keys_added or text != old_val:
                    previous_values[k] = text
        self._property_entries.clear()

        custom_items = {}
        standard_items = {}
        other_items = {}

        for key, info in self._property_info.items():
            name = key.removeprefix("custom:").removeprefix("core:").removeprefix("app:")
            is_internal = (
                (key.startswith("custom:") and (name.upper().startswith("KSO") or name.upper() == "ICV" or "DOCER" in name.upper()))
                or not info.get("editable", True)
                or (key.startswith("core:") and not info.get("value") and not info.get("is_active_field"))
            )
            if is_internal:
                other_items[key] = info
            elif key.startswith("custom:"):
                custom_items[key] = info
            else:
                standard_items[key] = info

        # 1. 业务自定义属性分组 (Custom Properties)
        custom_group = QGroupBox("业务自定义属性", self._properties_container)
        custom_layout = QVBoxLayout(custom_group)
        custom_top_row = QHBoxLayout()
        custom_tip = QLabel("自定义属性（映射 Word 域）", custom_group)
        custom_tip.setObjectName("statusMuted")
        custom_tip.setWordWrap(True)
        custom_top_row.addWidget(custom_tip, 1)
        self._add_custom_btn = QPushButton("+ 添加", custom_group)
        self._add_custom_btn.setProperty("btnRole", "compact")
        self._add_custom_btn.setToolTip("添加新的自定义模板属性")
        self._add_custom_btn.clicked.connect(self._on_add_custom_property)
        custom_top_row.addWidget(self._add_custom_btn)
        custom_layout.addLayout(custom_top_row)

        self._custom_prop_form = QFormLayout()
        self._custom_prop_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        custom_layout.addLayout(self._custom_prop_form)

        for key, info in custom_items.items():
            self._render_property_row(self._custom_prop_form, key, info, custom_group, previous_values, is_custom=True)

        self._properties_container_layout.addWidget(custom_group)

        # 2. Word 内置标准属性 (Built-in Properties)
        if standard_items:
            std_group = QGroupBox("Word 内置标准属性", self._properties_container)
            std_form = QFormLayout(std_group)
            std_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            for key, info in standard_items.items():
                self._render_property_row(std_form, key, info, std_group, previous_values, is_custom=False)
            self._properties_container_layout.addWidget(std_group)

        # 3. 其他模板属性 (折叠区，保持 _other_properties_toggle 兼容)
        other_keys = []
        if other_items:
            other_container = QWidget(self._properties_container)
            other_form = QFormLayout(other_container)
            for key, info in other_items.items():
                self._render_property_row(other_form, key, info, other_container, previous_values, is_custom=False)
                other_keys.append(key)

            self._other_keys = other_keys
            toggle = QToolButton(self._properties_container)
            self._other_properties_toggle = toggle
            toggle.setText("其他模板属性 ({0} 项已折叠)".format(len(other_keys)))
            toggle.setCheckable(True)
            toggle.setArrowType(Qt.ArrowType.RightArrow)
            toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            other_container.setVisible(False)
            toggle.toggled.connect(other_container.setVisible)
            toggle.toggled.connect(lambda checked: toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow))
            self._properties_container_layout.addWidget(toggle)
            self._properties_container_layout.addWidget(other_container)
        else:
            self._other_keys = []
            self._other_properties_toggle = None

    def _render_property_row(
        self,
        form: QFormLayout,
        key: str,
        info: dict,
        parent_widget: QWidget,
        previous_values: dict,
        is_custom: bool = False,
    ) -> None:
        init_val = previous_values.get(key, str(info.get("value") or ""))
        entry = QLineEdit(init_val, parent_widget)
        entry.setReadOnly(not info.get("editable", True))
        entry.textEdited.connect(lambda _text, k=key: self._edited_property_keys.add(k))
        entry.textChanged.connect(self._refresh_summary)

        raw_label = str(info.get("label") or key)
        badge = ""
        locations = info.get("locations") or []
        if locations:
            where = "页眉" if any("header" in l for l in locations) else ("页脚" if any("footer" in l for l in locations) else "正文")
            badge = " [已关联{0}域]".format(where)
        elif info.get("is_unbound"):
            badge = " [待绑定域]"
        elif key in getattr(self, "_custom_keys_added", set()):
            badge = " [新定义]"
        elif is_custom:
            badge = " [元数据]"

        if not info.get("editable", True):
            badge += "（只读：{0}）".format(info.get("type") or "未知")
        elif info.get("type") not in (None, "text", "lpwstr", "lpstr", "bstr"):
            badge += "（{0}）".format(info["type"])

        label_text = raw_label + badge

        if key in getattr(self, "_custom_keys_added", set()):
            row_box = QHBoxLayout()
            row_box.addWidget(entry, 1)
            del_btn = QToolButton(parent_widget)
            del_btn.setText("✕")
            del_btn.setToolTip("删除此自定义属性")
            del_btn.clicked.connect(lambda: self._on_remove_custom_property(key))
            row_box.addWidget(del_btn)
            form.addRow(label_text, row_box)
        else:
            form.addRow(label_text, entry)

        self._property_entries[key] = entry

    def _on_remove_custom_property(self, key: str) -> None:
        if key in self._custom_keys_added:
            self._custom_keys_added.remove(key)
        self._edited_property_keys.discard(key)
        if key in self._property_info:
            del self._property_info[key]
        if key in self._property_entries:
            del self._property_entries[key]
        self._rebuild_property_groups()
        self._refresh_summary()

    def _on_add_custom_property(self) -> None:
        name, ok = QInputDialog.getText(self, "添加自定义属性", "请输入自定义属性名称（如：审核人、密级、项目阶段）：")
        if ok and name and name.strip():
            prop_name = name.strip()
            key = "custom:" + prop_name
            if key in self._property_entries:
                self._property_entries[key].setFocus()
                return
            self._custom_keys_added.add(key)
            self._edited_property_keys.add(key)
            self._property_info[key] = {
                "label": prop_name,
                "value": "",
                "type": "lpwstr",
                "editable": True,
                "category": "custom",
            }
            self._rebuild_property_groups()
            if key in self._property_entries:
                self._property_entries[key].setFocus()
            self._refresh_summary()

    def _default_project_template_selection(self) -> TemplateSelection:
        return TemplateSelection(
            kind=TEMPLATE_KIND_PROJECT,
            template_path=self._project_template_path,
            template_name=self._project_template_name,
            heading_styles=dict(self._project_heading_styles),
            body_style=self._project_body_style,
        )

    def template_kind(self) -> str:
        return str(self._template_mode_combo.currentData() or TEMPLATE_KIND_PROJECT)

    def selected_template_selection(self) -> Optional[TemplateSelection]:
        kind = self.template_kind()
        if kind == TEMPLATE_KIND_PROJECT:
            return None
        if self._active_template is not None and self._active_template.kind == kind:
            return self._active_template
        return self._last_valid_template if not self._last_valid_template.is_project_default else None

    def _active_template_file(self) -> Optional[Path]:
        if self._active_template and self._active_template.template_path:
            p = Path(self._active_template.template_path)
            if p.is_file():
                return p
        if self._project_template_path:
            p = Path(self._project_template_path)
            if p.is_file():
                return p
        if self._project_root:
            from doc_tool.domain.paths import ProjectPaths

            p = ProjectPaths(Path(self._project_root)).template_docx
            if p.is_file():
                return p
        return None

    def take_staging_dir(self) -> Optional[Path]:
        staging = self._staging_dir
        self._staging_dir = None
        return staging

    def _ensure_staging_dir(self) -> Path:
        if self._staging_dir is None or not self._staging_dir.exists():
            self._staging_dir = create_template_staging_dir()
        return self._staging_dir

    def _make_card(self, object_name: str, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName(object_name)
        card.setProperty("card", True)
        card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        card.setFrameShape(QFrame.Shape.NoFrame)
        return card

    def _build_segmented_group(
        self,
        options: Sequence[Tuple[str, str]],
        combo: QComboBox,
        parent: QWidget,
        *,
        prefix: str,
    ) -> Tuple[QHBoxLayout, QButtonGroup, Dict[str, QToolButton]]:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        group = QButtonGroup(parent)
        group.setExclusive(True)
        buttons: Dict[str, QToolButton] = {}
        for key, label in options:
            btn = QToolButton(parent)
            btn.setObjectName("{0}_{1}".format(prefix, key))
            btn.setText(label)
            btn.setCheckable(True)
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            btn.setMinimumWidth(74)
            btn.setMinimumHeight(28)
            btn.clicked.connect(
                lambda _checked=False, k=key, cb=combo: self._select_combo_data(cb, k)
            )
            group.addButton(btn)
            buttons[key] = btn
            row.addWidget(btn, 1)
        return row, group, buttons

    @staticmethod
    def _select_combo_data(combo: QComboBox, key: str) -> None:
        idx = combo.findData(key)
        if idx >= 0 and combo.currentIndex() != idx:
            combo.setCurrentIndex(idx)

    @staticmethod
    def _sync_segmented_buttons(buttons: Dict[str, QToolButton], active_key: str) -> None:
        for key, btn in buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == active_key)
            btn.blockSignals(False)

    @staticmethod
    def _apply_dynamic_prop(widget: QWidget, name: str, value: Any) -> None:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    @staticmethod
    def _format_chapter_display(chapter: str) -> str:
        if Path(chapter).name.lower() == "_index.md":
            parent = Path(chapter).parent.as_posix()
            return "{0}（章前言 / _index.md）".format(parent if parent != "." else "根目录")
        return chapter

    def _set_template_status(
        self,
        message: str,
        *,
        is_error: bool = False,
        tone: Optional[str] = None,
    ) -> None:
        text = str(message or "").strip()
        self._template_status_label.setText(text)
        eff_tone = tone or ("failure" if is_error else "neutral")
        self._apply_dynamic_prop(self._template_status_label, "statusTone", eff_tone)
        self._template_status_label.setVisible(bool(text))

    def _sync_template_controls(self) -> None:
        kind = self.template_kind()
        self._sync_segmented_buttons(self._template_mode_buttons, kind)
        self._tpl_project_hint.setVisible(kind == TEMPLATE_KIND_PROJECT)
        self._tpl_existing_row.setVisible(kind == TEMPLATE_KIND_EXISTING)
        self._pick_existing_file_btn.setVisible(kind == TEMPLATE_KIND_EXISTING)
        self._pick_library_btn.setVisible(kind == TEMPLATE_KIND_EXISTING)
        self._pick_source_word_btn.setVisible(kind == TEMPLATE_KIND_GENERATED)
        self._word_preview_panel.setVisible(kind == TEMPLATE_KIND_GENERATED)
        has_generated = (
            self._active_template is not None
            and self._active_template.kind == TEMPLATE_KIND_GENERATED
            and bool(self._active_template.template_path)
            and Path(self._active_template.template_path).is_file()
        )
        self._save_generated_btn.setVisible(has_generated or kind == TEMPLATE_KIND_GENERATED)
        self._save_generated_btn.setEnabled(has_generated)
        running = self._template_runner is not None and self._template_runner.is_running
        self._cancel_template_task_btn.setVisible(running)
        self._pick_source_word_btn.setEnabled(not running)
        can_generate = (not running) and (self._word_plan is not None)
        self._generate_template_btn.setEnabled(can_generate)
        needs_generate_cta = can_generate and (self._generated_stale or not has_generated)
        self._generate_template_btn.setText(
            "重新生成并选用" if (can_generate and self._generated_stale) else "生成并选用此模板"
        )
        self._apply_dynamic_prop(
            self._generate_template_btn,
            "btnRole",
            "primary" if needs_generate_cta else "secondary",
        )
        self._use_default_cut_btn.setEnabled(
            (not running)
            and (self._word_plan is not None)
            and (self._word_plan.cut_start_index != self._word_plan.default_cut_index)
        )
        active = self._active_template or self._default_project_template_selection()
        saved_note = (
            " · 已另存:{0}".format(Path(active.saved_as_path).name)
            if active.saved_as_path
            else ""
        )
        stale_note = " · 待重生成" if self._generated_stale and kind == TEMPLATE_KIND_GENERATED else ""
        full_badge = "{0}{1}{2}".format(active.display_label(), saved_note, stale_note)
        elided_badge = self._template_current_label.fontMetrics().elidedText(
            full_badge, Qt.TextElideMode.ElideMiddle, 136
        )
        self._template_current_label.setText(elided_badge)
        self._template_current_label.setToolTip(full_badge)
        pill_tone = "muted"
        if self._generated_stale and kind == TEMPLATE_KIND_GENERATED:
            pill_tone = "warning"
        elif not active.is_project_default:
            pill_tone = "success" if kind == TEMPLATE_KIND_GENERATED else "accent"
        self._apply_dynamic_prop(self._template_current_label, "pillTone", pill_tone)

    def _on_template_mode_changed(self, _idx: int) -> None:
        self._cancel_running_template_task()
        kind = self.template_kind()
        if kind == TEMPLATE_KIND_PROJECT:
            self._active_template = self._default_project_template_selection()
            self._last_valid_template = self._active_template
            self._set_template_status("")
            self._sync_properties_for_active_template(quiet=True)
        elif kind == TEMPLATE_KIND_EXISTING:
            if (
                self._last_existing_template is not None
                and self._last_existing_template.template_path
                and Path(self._last_existing_template.template_path).is_file()
            ):
                self._active_template = self._last_existing_template
                self._last_valid_template = self._active_template
                self._sync_properties_for_active_template(quiet=True)
            else:
                self._set_template_status("请选择本地 .docx 文件，或从本地模板库选用一个模板。")
        elif kind == TEMPLATE_KIND_GENERATED:
            if (
                self._last_generated_template is not None
                and self._last_generated_template.template_path
                and Path(self._last_generated_template.template_path).is_file()
                and not self._generated_stale
            ):
                self._active_template = self._last_generated_template
                self._last_valid_template = self._active_template
                self._sync_properties_for_active_template(quiet=True)
            elif self._word_plan is None:
                self._set_template_status("请选择包含目标版式的源 .docx 文档并确认正文起点。")
        self._sync_template_controls()
        self._refresh_summary()

    def _sync_properties_for_active_template(
        self, *, quiet: bool = False, force_reset: bool = False
    ) -> None:
        tpl_path = self._active_template_file()
        if not self._has_document_fields or tpl_path is None or not tpl_path.is_file():
            return
        from doc_tool.application.export.document_properties import (
            inspect_document_properties,
            read_template_reserved_properties,
        )

        try:
            old_info = dict(self._property_info)
            if force_reset:
                self._edited_property_keys = set(self._custom_keys_added)
                self._document_no_edited = False
                self._document_name_edited = False
                self._version_edited = False
            new_info = inspect_document_properties(tpl_path)
            reserved = read_template_reserved_properties(tpl_path)
            for k in list(self._custom_keys_added):
                if k not in new_info:
                    val = self._property_entries[k].text() if k in self._property_entries else ""
                    new_info[k] = {
                        "label": k.removeprefix("custom:"),
                        "value": val,
                        "type": "lpwstr",
                        "editable": True,
                        "category": "custom",
                    }
            self._property_info = new_info
            self._rebuild_property_groups(old_info=old_info, reset_values=force_reset)

            tpl_no = (reserved.get("文档编号") or reserved.get("文件编号") or "").strip()
            tpl_name = (reserved.get("文件名称") or reserved.get("文档名称") or "").strip()
            tpl_ver = (reserved.get("版本") or reserved.get("版本号") or "").strip()
            is_proj_default = bool(
                self._active_template is None or self._active_template.is_project_default
            )
            default_ver = (
                self._saved_document_version
                if self.source_mode() == SOURCE_MODE_SAVED
                else self._current_document_version
            )
            if is_proj_default and not force_reset:
                target_no = self._initial_document_no
                target_name = self._initial_document_name
                target_ver = default_ver
            else:
                target_no = tpl_no or (self._initial_document_no if is_proj_default else "")
                target_name = tpl_name or (self._initial_document_name if is_proj_default else "")
                target_ver = tpl_ver or (default_ver if is_proj_default else "")

            for widget, edited_flag, last_attr, target_val in (
                (self._document_no, self._document_no_edited, "_last_synced_document_no", target_no),
                (self._document_name, self._document_name_edited, "_last_synced_document_name", target_name),
                (self._document_version, self._version_edited, "_last_synced_document_version", target_ver),
            ):
                if widget is None:
                    continue
                user_edited = edited_flag or (
                    widget.text().strip() != getattr(self, last_attr)
                )
                if (force_reset or not user_edited) and target_val:
                    widget.setText(target_val)
                    setattr(self, last_attr, target_val)

            if not quiet and hasattr(self, "_prop_sync_status"):
                msg = (
                    "已重新扫描底模（{0}）：共检测到 {1} 个属性与域代码".format(
                        tpl_path.name, len(self._property_info)
                    )
                    if force_reset
                    else "已从当前所选模板重新扫描（{0}）：检测到 {1} 个属性与域代码".format(
                        tpl_path.name, len(self._property_info)
                    )
                )
                self._prop_sync_status.setText(msg)
                self._prop_sync_status.setVisible(True)
        except Exception as exc:
            if not quiet and hasattr(self, "_prop_sync_status"):
                self._prop_sync_status.setText("重新扫描模板属性失败：" + str(exc))
                self._prop_sync_status.setVisible(True)

    def select_existing_template(self, template_path: Any, *, show_errors: bool = True) -> bool:
        """选用并校验已有的 .docx 模板；失败时保留上一次有效选择。"""
        cand = Path(template_path) if template_path else Path()
        if not str(template_path or "").strip() or not cand.is_file():
            if show_errors:
                self._set_template_status("所选模板文件不存在：{0}".format(template_path or "未选择"), is_error=True)
            return False
        if cand.suffix.lower() != ".docx":
            if show_errors:
                self._set_template_status("仅支持 .docx 模板文件：{0}".format(cand.name), is_error=True)
            return False
        try:
            compat = analyze_template_style_compatibility(
                cand,
                project_template_docx=self._project_template_path or None,
                project_heading_styles=self._project_heading_styles,
                project_body_style=self._project_body_style,
            )
            from doc_tool.application.export_template import inspect_template_body_content

            body_info = inspect_template_body_content(cand)
            tpl_sha = sha256_file(cand)
        except Exception as exc:
            if show_errors:
                self._set_template_status(
                    "读取所选模板失败（已保留原有效模板）：{0}".format(exc),
                    is_error=True,
                )
            return False

        sel = TemplateSelection(
            kind=TEMPLATE_KIND_EXISTING,
            template_path=str(cand.resolve()),
            template_sha256=tpl_sha,
            template_name=cand.name,
            heading_styles=dict(compat["headingStyles"]),
            body_style=str(compat["bodyStyle"] or ""),
        )
        self._active_template = sel
        self._last_valid_template = sel
        self._last_existing_template = sel
        idx = self._template_mode_combo.findData(TEMPLATE_KIND_EXISTING)
        if idx >= 0 and self._template_mode_combo.currentIndex() != idx:
            self._template_mode_combo.blockSignals(True)
            self._template_mode_combo.setCurrentIndex(idx)
            self._template_mode_combo.blockSignals(False)
        notes = list(compat.get("warnings") or [])
        if body_info.has_body_content:
            status_msg = "已选用模板：{0}（含原正文，导出时将自动清除旧正文仅保留模板；H1={1}）".format(
                cand.name, sel.heading_styles.get(1, "Heading1")
            )
        else:
            status_msg = "已选用模板：{0}（H1={1}）".format(
                cand.name, sel.heading_styles.get(1, "Heading1")
            )
        if notes:
            status_msg += "；" + "；".join(notes[:2])
        self._set_template_status(status_msg, tone="success")
        self._sync_properties_for_active_template(quiet=False)
        self._sync_template_controls()
        self._refresh_summary()
        return True

    def _on_pick_existing_file(self) -> None:
        chosen, _flt = QFileDialog.getOpenFileName(
            self,
            "选择已有 Word 模板（.docx）",
            self._project_root or "",
            "Word 文档 (*.docx);;所有文件 (*.*)",
        )
        if not chosen:
            return
        self.select_existing_template(chosen, show_errors=True)

    def _on_pick_from_library(self) -> None:
        factory = self._template_library_factory
        if factory is None:
            from doc_tool.ui.template_library_dialog import TemplateLibraryDialog

            factory = TemplateLibraryDialog
        dlg = factory(
            project_root=self._project_root,
            selection_mode=True,
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                picked = (
                    dlg.selected_template_path()
                    if hasattr(dlg, "selected_template_path")
                    else None
                )
                if picked is not None:
                    self.select_existing_template(picked, show_errors=True)
        finally:
            if hasattr(dlg, "deleteLater"):
                dlg.deleteLater()

    def _on_pick_source_word(self) -> None:
        chosen, _flt = QFileDialog.getOpenFileName(
            self,
            "选择源 Word 文档并预览正文起点（首期仅支持 .docx）",
            self._project_root or "",
            "Word 文档 (*.docx);;所有文件 (*.*)",
        )
        if not chosen:
            return
        self.start_preview_source(chosen)

    def start_preview_source(self, source_docx: Any) -> int:
        """在后台任务中只读分析源 .docx 正文起点并刷新边界预览。"""
        idx = self._template_mode_combo.findData(TEMPLATE_KIND_GENERATED)
        if idx >= 0 and self._template_mode_combo.currentIndex() != idx:
            self._template_mode_combo.blockSignals(True)
            self._template_mode_combo.setCurrentIndex(idx)
            self._template_mode_combo.blockSignals(False)
        self._set_template_status("正在只读扫描 Word 文档并识别正文起点…", is_error=False)
        return self._start_template_task(
            "preview",
            inspect_word_template_source,
            args=(str(source_docx),),
            on_success=self._on_preview_source_done,
            on_error=self._on_template_task_failed,
        )

    def _start_template_task(
        self,
        kind: str,
        target,
        *,
        args=(),
        kwargs=None,
        on_success,
        on_error,
    ) -> int:
        self._cancel_running_template_task(quiet=True)
        self._template_task_seq += 1
        seq = self._template_task_seq
        self._template_task_kind = kind
        self._template_last_terminal = {"kind": "", "detail": ""}

        runner = TaskRunner()
        self._template_runner = runner
        terminal_info = {"kind": "", "detail": ""}

        def _on_event(ev):
            if seq != self._template_task_seq or self._dialog_closed:
                return
            if ev.kind in ("failed", "cancelled"):
                terminal_info["kind"] = ev.kind
                terminal_info["detail"] = ev.detail or ""
                self._template_last_terminal = dict(terminal_info)

        def _on_done(result):
            if seq != self._template_task_seq or self._dialog_closed:
                return
            self._template_poll_timer.stop()
            if result is not None:
                on_success(result)
            else:
                on_error(terminal_info["kind"] or "failed", terminal_info["detail"])
            self._sync_template_controls()
            self._refresh_summary()

        spec = TaskSpec(
            name="export-template-" + kind,
            target=target,
            args=args,
            kwargs=dict(kwargs or {}),
        )
        runner.start(spec, on_event=_on_event, on_done=_on_done)
        self._template_poll_timer.start()
        self._sync_template_controls()
        return seq

    def _poll_template_runner(self) -> None:
        if self._dialog_closed:
            self._template_poll_timer.stop()
            return
        if self._template_runner is not None:
            self._template_runner.poll()
        still_retired: List[TaskRunner] = []
        for old in self._retired_template_runners:
            try:
                old.poll()
                if old.is_running:
                    still_retired.append(old)
            except Exception:
                pass
        self._retired_template_runners = still_retired

    def _cancel_running_template_task(self, *, quiet: bool = False) -> None:
        running_was_active = False
        if self._template_runner is not None:
            if self._template_runner.is_running:
                running_was_active = True
                self._template_runner.cancel()
                self._retired_template_runners.append(self._template_runner)
            self._template_runner = None
        for r in self._retired_template_runners:
            if r.is_running:
                r.cancel()
        self._template_task_seq += 1
        self._template_poll_timer.stop()
        if running_was_active and not quiet:
            self._active_template = self._last_valid_template
            self._set_template_status(
                "已取消模板处理，保留上一次有效选择：{0}".format(self._last_valid_template.display_label()),
                is_error=False,
            )
            self._sync_template_controls()
            self._refresh_summary()

    def _on_template_task_failed(self, kind: str, detail: str) -> None:
        if kind == "cancelled":
            self._active_template = self._last_valid_template
            self._set_template_status(
                "操作已取消，已保留上一次有效模板：{0}".format(self._last_valid_template.display_label()),
                is_error=False,
            )
        else:
            self._active_template = self._last_valid_template
            self._set_template_status(
                detail or "模板处理失败，已保留原有效模板。",
                is_error=True,
            )

    def _render_boundary_preview(self) -> None:
        plan = self._word_plan
        self._boundary_list.blockSignals(True)
        self._boundary_list.clear()
        selected_row = -1
        if plan is not None:
            from doc_tool.ui.styles import SEMANTIC_COLORS, SEMANTIC_COLORS_DARK, is_dark_theme

            app = QApplication.instance()
            dark = is_dark_theme(app) if app is not None else False
            sem = SEMANTIC_COLORS_DARK if dark else SEMANTIC_COLORS
            kept_brush = QBrush(QColor(sem["success"]))
            cut_brush = QBrush(QColor(sem["accent"]))
            drop_brush = QBrush(QColor(sem["muted"]))
            cut_bg = QBrush(QColor("#26334a" if dark else "#eff6ff"))
            first_cut_marked = False

            for row, blk in enumerate(plan.blocks):
                is_kept = blk.index < plan.cut_start_index
                is_cut_start = (not is_kept) and (not first_cut_marked)
                if is_kept:
                    prefix = "✓ 保留"
                elif is_cut_start:
                    prefix = "▸ 清除起点"
                    first_cut_marked = True
                else:
                    prefix = "✕ 清除"
                text = "{0} | #{1} {2}".format(prefix, blk.index + 1, blk.label)
                item = QListWidgetItem(text, self._boundary_list)
                item.setData(Qt.ItemDataRole.UserRole, blk.index)
                item.setToolTip("点击可将正文清除起点调整为此处（此项之前保留，此项及之后清除）")
                if is_kept:
                    item.setForeground(kept_brush)
                elif is_cut_start:
                    selected_row = row
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                    item.setForeground(cut_brush)
                    item.setBackground(cut_bg)
                else:
                    item.setForeground(drop_brush)

            tail_idx = plan.total_body_children
            if plan.blocks:
                tail_idx = max(plan.blocks[-1].index + 1, plan.total_body_children - 1 if plan.total_body_children > 0 else 0)
            is_tail_cut = plan.cut_start_index >= tail_idx
            tail_marker = "▸ 起点(末尾)" if is_tail_cut else "✓ 保留全部前文"
            tail_item = QListWidgetItem(
                "{0} | （保留全部前文区块，仅从结尾起清空）".format(tail_marker),
                self._boundary_list,
            )
            tail_item.setData(Qt.ItemDataRole.UserRole, tail_idx)
            tail_item.setToolTip("选择此项将保留全部前文区块，仅清空末尾占位")
            if is_tail_cut:
                font = tail_item.font()
                font.setBold(True)
                tail_item.setFont(font)
                tail_item.setForeground(cut_brush)
                tail_item.setBackground(cut_bg)
            else:
                tail_item.setForeground(kept_brush if selected_row < 0 else drop_brush)

            if selected_row < 0:
                selected_row = self._boundary_list.count() - 1
            if selected_row >= 0:
                self._boundary_list.setCurrentRow(selected_row)
            self._boundary_summary_label.setText(plan.boundary_summary())
        else:
            self._boundary_summary_label.setText(
                "选择任意 .docx 后自动识别正文首个一级标题；点击下方条目可调整清除起点。"
            )
        self._boundary_list.blockSignals(False)

    def _on_preview_source_done(self, plan) -> None:
        self._word_plan = plan
        if (
            self._last_generated_template is not None
            and self._last_generated_template.source_sha256 == plan.source_sha256
            and self._last_generated_template.cut_start_index == plan.cut_start_index
            and Path(self._last_generated_template.template_path).is_file()
        ):
            self._generated_stale = False
            self._active_template = self._last_generated_template
        else:
            self._generated_stale = False
            # 预览尚未生成模板前不切换生效底模，先等待点击“生成并选用此模板”
            if self._active_template.kind == TEMPLATE_KIND_GENERATED:
                self._active_template = self._default_project_template_selection()
                self._last_valid_template = self._active_template
        self._render_boundary_preview()
        msg = plan.boundary_summary()
        if plan.warnings:
            msg += "（提醒：" + "；".join(plan.warnings[:2]) + "）"
        self._set_template_status(msg, is_error=False)

    def set_boundary_index(self, cut_start_index: int) -> None:
        """调整正文清除起点，并在界面上同步保留/清除范围。"""
        if self._word_plan is None:
            return
        self._word_plan = update_boundary_plan(self._word_plan, cut_start_index)
        if self._last_generated_template is not None:
            self._generated_stale = True
        self._render_boundary_preview()
        self._set_template_status(self._word_plan.boundary_summary() + "（请点击「生成并选用此模板」）")
        self._sync_template_controls()

    def _on_boundary_row_selected(self, row: int) -> None:
        if row < 0 or self._word_plan is None:
            return
        item = self._boundary_list.item(row)
        if item is None:
            return
        raw_idx = item.data(Qt.ItemDataRole.UserRole)
        if raw_idx is None:
            return
        idx = int(raw_idx)
        if idx != self._word_plan.cut_start_index:
            self.set_boundary_index(idx)

    def _on_restore_default_boundary(self) -> None:
        if self._word_plan is not None:
            self.set_boundary_index(self._word_plan.default_cut_index)

    def _on_generate_template_clicked(self) -> None:
        self.start_generate_template()

    def start_generate_template(self) -> Optional[int]:
        """在后台暂存目录中按当前确认边界生成并自动选用模板。"""
        if self._word_plan is None:
            self._set_template_status("请先选择源 Word (.docx) 文档并预览起点。", is_error=True)
            return None
        staging = self._ensure_staging_dir()
        next_name = "derived-template-{0}.docx".format(self._template_task_seq + 1)
        self._set_template_status("正在副本中清除旧正文并校验模板完整性…", is_error=False)
        return self._start_template_task(
            "generate",
            generate_derived_template,
            args=(self._word_plan,),
            kwargs={"staging_dir": str(staging), "output_filename": next_name},
            on_success=self._on_derived_template_ready,
            on_error=self._on_template_task_failed,
        )

    def _on_derived_template_ready(self, res) -> None:
        self._generated_stale = False
        compat = analyze_template_style_compatibility(
            res.template_path,
            project_template_docx=self._project_template_path or None,
            project_heading_styles=self._project_heading_styles,
            project_body_style=self._project_body_style,
        )
        sel = TemplateSelection(
            kind=TEMPLATE_KIND_GENERATED,
            template_path=res.template_path,
            template_sha256=res.template_sha256,
            template_name="{0}-模板.docx".format(Path(res.source_docx).stem),
            source_docx=res.source_docx,
            source_sha256=res.source_sha256,
            cut_start_index=res.cut_start_index,
            start_reason=res.start_reason,
            heading_styles=dict(compat["headingStyles"]),
            body_style=str(compat["bodyStyle"] or ""),
        )
        self._active_template = sel
        self._last_valid_template = sel
        self._last_generated_template = sel
        notes = list(compat.get("warnings") or res.warnings or [])
        status_msg = "已生成并选用模板：{0}（保留前 {1} 块，清除 {2} 块，H1={3}）".format(
            sel.template_name,
            res.kept_blocks,
            res.removed_blocks,
            sel.heading_styles.get(1, "Heading1"),
        )
        if notes:
            status_msg += "；" + "；".join(notes[:2])
        self._set_template_status(status_msg, tone="success")
        self._sync_properties_for_active_template(quiet=False)
        self._sync_template_controls()
        self._refresh_summary()

    def _on_save_generated_template(self) -> None:
        active = self._active_template
        if (
            active is None
            or active.kind != TEMPLATE_KIND_GENERATED
            or not active.template_path
            or not Path(active.template_path).is_file()
        ):
            self._set_template_status("请先生成可用的 Word 模板后再另存为。", is_error=True)
            return
        default_dir = self._project_root or ""
        default_path = str(Path(default_dir) / (active.template_name or "导出模板.docx")) if default_dir else (active.template_name or "导出模板.docx")
        chosen, _flt = QFileDialog.getSaveFileName(
            self,
            "将生成的模板另存为独立 DOCX",
            default_path,
            "Word 文档 (*.docx)",
        )
        if not chosen:
            return
        overwrite = False
        dst = Path(chosen)
        if dst.suffix.lower() != ".docx" and dst.suffix.lower() != ".doc":
            dst = dst.with_suffix(".docx")
        if dst.exists():
            answer = QMessageBox.question(
                self,
                "覆盖确认",
                "文件 {0} 已存在，是否覆盖？选择“否”可重新指定文件名。".format(dst.name),
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            overwrite = True
        self.save_current_generated_template(dst, overwrite=overwrite)

    def save_current_generated_template(self, destination_docx: Any, *, overwrite: bool = False) -> Optional[Path]:
        active = self._active_template
        if active is None or not active.template_path:
            self._set_template_status("当前没有可另存的已生成模板。", is_error=True)
            return None
        try:
            saved = save_derived_template(active.template_path, destination_docx, overwrite=overwrite)
        except Exception as exc:
            self._set_template_status(
                "另存模板失败（当前已生成模板保持有效）：{0}".format(exc),
                is_error=True,
            )
            return None
        updated = replace(active, saved_as_path=str(saved))
        self._active_template = updated
        self._last_valid_template = updated
        if updated.kind == TEMPLATE_KIND_GENERATED:
            self._last_generated_template = updated
        self._set_template_status(
            "已另存为独立模板：{0}（可于「选择已有模板」入口再次选用）".format(saved.name),
            is_error=False,
        )
        self._sync_template_controls()
        return saved

    def reject(self) -> None:
        self._cancel_running_template_task(quiet=True)
        self._dialog_closed = True
        cleanup_template_staging_dir(self.take_staging_dir())
        super().reject()

    def closeEvent(self, event) -> None:
        self._cancel_running_template_task(quiet=True)
        self._dialog_closed = True
        if self.result() != QDialog.DialogCode.Accepted:
            cleanup_template_staging_dir(self.take_staging_dir())
        super().closeEvent(event)

    def _on_sync_from_template(self) -> None:
        tpl_path = self._active_template_file()
        if tpl_path is None or not tpl_path.is_file():
            if not self._project_root:
                self._prop_sync_status.setText("未指定项目目录且未选择外部模板，无法重新扫描")
            else:
                self._prop_sync_status.setText("当前模板文件不存在，无法重新扫描底模")
            self._prop_sync_status.setVisible(True)
            return
        self._sync_properties_for_active_template(quiet=False, force_reset=True)
        self._refresh_summary()

    def _on_sync_from_project(self) -> None:
        if not self._project_root:
            self._prop_sync_status.setText("未指定项目目录")
            self._prop_sync_status.setVisible(True)
            return
        try:
            from doc_tool.domain.manifest import ProjectManifest
            from doc_tool.domain.paths import ProjectPaths
            from doc_tool.application.content.revision_record import document_version_from_record
            root = Path(self._project_root)
            paths = ProjectPaths(root)
            manifest = ProjectManifest.load(root)
            from doc_tool.ui.controllers.export_orchestrator import resolve_effective_export_version
            rev_ver = resolve_effective_export_version(manifest, paths)
            if not rev_ver:
                alt_md = paths.root / "content" / "_revision_record.md"
                if alt_md.is_file():
                    rev_ver = document_version_from_record(alt_md)

            if manifest.documentNo and hasattr(self, "_document_no") and self._document_no is not None:
                self._document_no.setText(manifest.documentNo)
                self._document_no_edited = True
            if manifest.documentName and hasattr(self, "_document_name") and self._document_name is not None:
                self._document_name.setText(manifest.documentName)
                self._document_name_edited = True
            if (rev_ver or manifest.documentVersion) and hasattr(self, "_document_version") and self._document_version is not None:
                self._document_version.setText(rev_ver or manifest.documentVersion)
                self._mark_version_edited(rev_ver or manifest.documentVersion)

            if "core:title" in self._property_entries and manifest.documentName:
                self._property_entries["core:title"].setText(manifest.documentName)
                self._edited_property_keys.add("core:title")

            self._prop_sync_status.setText("已从项目资料带入编号、名称与修订记录")
            self._prop_sync_status.setVisible(True)
            self._refresh_summary()
        except Exception as exc:
            self._prop_sync_status.setText("从项目资料带入失败：" + str(exc))
            self._prop_sync_status.setVisible(True)

    def _section_label(self, text: str) -> QLabel:
        label = QLabel(text, self)
        label.setObjectName("sectionTitle")
        return label

    def _pick_destination(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择导出目录", self._destination_entry.text() or ""
        )
        if chosen:
            self._destination_entry.setText(chosen)

    def _filter_chapter_list(self) -> None:
        needle = self._chapter_search.text().strip().casefold()
        only_checked = hasattr(self, "_only_checked_btn") and self._only_checked_btn.isChecked()
        for row in range(self._chapter_list.count()):
            item = self._chapter_list.item(row)
            rel = str(item.data(Qt.ItemDataRole.UserRole) or "")
            haystack = (rel + " " + item.text()).casefold()
            text_hidden = bool(needle and needle not in haystack)
            checked_hidden = only_checked and item.checkState() != Qt.CheckState.Checked
            item.setHidden(text_hidden or checked_hidden)
        self._refresh_summary()

    def _on_chapter_item_changed(self, _item: QListWidgetItem) -> None:
        if hasattr(self, "_only_checked_btn") and self._only_checked_btn.isChecked():
            self._filter_chapter_list()
            return
        self._refresh_summary()

    def _clear_all_chapters(self) -> None:
        self._chapter_list.blockSignals(True)
        for row in range(self._chapter_list.count()):
            self._chapter_list.item(row).setCheckState(Qt.CheckState.Unchecked)
        self._chapter_list.blockSignals(False)
        if hasattr(self, "_only_checked_btn") and self._only_checked_btn.isChecked():
            self._only_checked_btn.setChecked(False)
        self._filter_chapter_list()

    def _check_filtered_chapters(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._chapter_list.blockSignals(True)
        for row in range(self._chapter_list.count()):
            item = self._chapter_list.item(row)
            if not item.isHidden():
                item.setCheckState(state)
        self._chapter_list.blockSignals(False)
        if hasattr(self, "_only_checked_btn") and self._only_checked_btn.isChecked() and not checked:
            self._filter_chapter_list()
            return
        self._refresh_summary()

    def _refresh_scope_overview(self) -> None:
        kind = self.scope_kind()
        self._scope_overview_list.clear()
        total = len(self._chapters)
        if kind == SCOPE_PROJECT:
            self._scope_overview_label.setText(
                "将按项目顺序导出全部 {0} 个章节及封面/目录；如需筛选特定章节，请切换至「指定章节」。".format(total)
            )
            for ch in self._chapters:
                QListWidgetItem(self._format_chapter_display(ch), self._scope_overview_list)
        elif kind == SCOPE_CURRENT_CHAPTER:
            if self._current_chapter:
                self._scope_overview_label.setText(
                    "仅导出当前章节，并自动合成所属父章节标题以保持结构完整："
                )
                QListWidgetItem(
                    self._format_chapter_display(self._current_chapter),
                    self._scope_overview_list,
                )
            else:
                self._scope_overview_label.setText(
                    "当前未打开特定章节；提交时将自动回退为整份文档导出。"
                )

    def _on_scope_changed(self, _index: int) -> None:
        kind = self.scope_kind()
        self._sync_segmented_buttons(self._scope_mode_buttons, kind)
        show_chapters = kind == SCOPE_CHAPTERS
        self._scope_overview_panel.setVisible(not show_chapters)
        self._chapter_toolbar.setVisible(show_chapters)
        self._chapter_list.setVisible(show_chapters)
        if not show_chapters:
            self._refresh_scope_overview()
        if show_chapters and not self._chapters:
            self._chapter_hint.setText("当前项目没有可用章节：将按整份文档回退。")
            self._apply_dynamic_prop(self._chapter_hint, "statusTone", "warning")
        elif show_chapters:
            self._chapter_hint.setText(
                "已选 0 / {0} 章（请至少选择一章；若不选择任何章节，提交时将按整份文档回退）。".format(
                    len(self._chapters)
                )
            )
            self._apply_dynamic_prop(self._chapter_hint, "statusTone", "warning")
        else:
            self._chapter_hint.setText("")
            self._apply_dynamic_prop(self._chapter_hint, "statusTone", "neutral")
        self._refresh_summary()

    def _on_advanced_toggled(self, checked: bool) -> None:
        self._advanced_content.setVisible(checked)
        self._advanced_box.setTitle(
            "高级设置（{0}）".format("已展开" if checked else "默认折叠")
        )
        self._refresh_summary()

    def _mark_document_no_edited(self, _text: str = "") -> None:
        self._document_no_edited = True

    def _mark_document_name_edited(self, _text: str = "") -> None:
        self._document_name_edited = True

    def _mark_version_edited(self, _text: str) -> None:
        self._version_edited = True

    def _on_source_changed(self, *_args) -> None:
        if self._has_document_fields and hasattr(self, "_document_version") and self._document_version is not None and not self._version_edited:
            is_proj_default = bool(
                self._active_template is None or self._active_template.is_project_default
            )
            if is_proj_default and self._document_version.text().strip() == self._last_synced_document_version:
                next_ver = (
                    self._saved_document_version
                    if self.source_mode() == SOURCE_MODE_SAVED
                    else self._current_document_version
                )
                self._document_version.setText(next_ver)
                self._last_synced_document_version = next_ver
        self._refresh_summary()

    # --- 状态 ---

    def formats(self) -> List[str]:
        return [fmt for fmt, box in self._format_boxes.items() if box.isChecked()]

    def scope_kind(self) -> str:
        return str(self._scope_combo.currentData() or SCOPE_PROJECT)

    def selected_chapters(self) -> List[str]:
        chosen = []
        for row in range(self._chapter_list.count()):
            item = self._chapter_list.item(row)
            if item.checkState() == Qt.CheckState.Checked:
                chosen.append(str(item.data(Qt.ItemDataRole.UserRole) or item.text()))
        return chosen

    def source_mode(self) -> str:
        data = self._source_combo.currentData()
        if data is None or data == "":
            return "" if self._conflicts else SOURCE_MODE_CURRENT_BUFFER
        return str(data)

    def request(self) -> ExportRequest:
        """当前表单对应的真实请求（未校验，直接映射既有契约）。"""
        landscape = []
        count = int(self._landscape_count.value())
        if count > 0:
            pool = self.selected_chapters() or self._chapters
            landscape = list(pool[:count])
        return build_export_request(
            project_root=self._project_root,
            formats=self.formats(),
            scope_kind=self.scope_kind(),
            chapters=self.selected_chapters(),
            current_chapter=self._current_chapter,
            source_mode=self.source_mode(),
            destination=self._destination_entry.text().strip(),
            output_name=self._name_entry.text().strip(),
            document_no=self._document_no.text().strip() if self._has_document_fields and self._document_no.text().strip() != self._initial_document_no else None,
            document_name=self._document_name.text().strip() if self._has_document_fields and self._document_name.text().strip() != self._initial_document_name else None,
            document_version=(
                self._document_version.text().strip()
                if self._has_document_fields
                and (
                    self._version_edited
                    or self._document_version.text().strip()
                    != (
                        self._saved_document_version
                        if self.source_mode() == SOURCE_MODE_SAVED
                        else self._current_document_version
                    )
                )
                else None
            ),
            document_properties={key: entry.text() for key, entry in self._property_entries.items()
                                 if (key not in self._property_info or self._property_info[key].get("editable", True))
                                 and entry.text() != str(self._property_info.get(key, {}).get("value") or "")},
            layout_mode=str(self._layout_combo.currentData() or MODE_TEMPLATE),
            image_width=str(self._image_combo.currentData() or "auto-width"),
            table_width=str(self._table_combo.currentData() or TABLE_KEEP),
            repeat_header=self._repeat_header.isChecked(),
            allow_row_split=self._allow_split.isChecked(),
            page_break_before_chapter=self._page_break.isChecked(),
            landscape_chapters=landscape,
            variant_id=str(self._variant_combo.currentData() or ""),
            include_original=self._include_original.isChecked(),
            strict=self._strict.isChecked(),
            refresh=self._refresh_box.isChecked() if hasattr(self, "_refresh_box") else True,
            template_selection=self.selected_template_selection(),
        )

    def _refresh_summary(self, *_args) -> None:
        request = self.request()
        filename = ""
        self._summary.setText(
            "本次将提交：{0}".format(describe_request(request, total_chapters=len(self._chapters)))
        )
        if self._has_document_fields:
            from doc_tool.domain.paths import build_output_filename
            try:
                filename = build_output_filename(self._document_no.text().strip(), self._document_name.text().strip(), self._document_version.text().strip(), self._document_type)
                if request.output_name:
                    from doc_tool.application.intake_contract import sanitize_name_part

                    custom = sanitize_name_part(request.output_name)
                    if custom.lower().endswith(".docx"):
                        custom = custom[:-5].strip()
                    if custom:
                        filename = custom + ".docx"
                if self._compact_session and filename and request.destination:
                    filename = fresh_output_path(Path(request.destination) / filename).name
                self._filename_preview.setText("Word 文件名：" + filename)
                self._summary.setText(self._summary.text() + "\nWord 文件名：" + filename)
            except Exception as exc:
                self._filename_preview.setText("文档信息需要完善：" + str(exc))
                self._summary.setText(self._summary.text() + "\n文档信息需要完善：" + str(exc))
        if not self.formats():
            self._summary.setText(
                self._summary.text() + "（未勾选格式：将按默认 Word 提交）"
            )
        if self._conflicts:
            ch_names = [c.get("chapter_key") or c.get("rel_path") or "" for c in self._conflicts]
            ch_str = "、".join(filter(None, ch_names))
            if self.source_mode() == SOURCE_MODE_CURRENT_BUFFER:
                self._source_hint.setText(
                    "已明确采用窗口修改：章节 {0} 的外部磁盘修改未纳入本次导出，窗口缓冲保持。".format(ch_str)
                )
            elif self.source_mode() == SOURCE_MODE_SAVED:
                self._source_hint.setText(
                    "已明确采用磁盘保存内容：章节 {0} 的窗口未保存修改未纳入本次导出，窗口脏标记与正文保持。".format(ch_str)
                )
            else:
                self._source_hint.setText(
                    "警告：章节 {0} 存在外部修改与窗口未保存冲突，不能静默使用默认来源。请明确选择采用窗口或磁盘修改。".format(ch_str)
                )
        elif self.source_mode() == SOURCE_MODE_SAVED and self._unsaved_count:
            self._source_hint.setText(
                "已选择「已保存版本」：当前 {0} 章未保存修改不会纳入本次导出，编辑缓冲保持。".format(
                    self._unsaved_count
                )
            )
        elif self.source_mode() == SOURCE_MODE_CURRENT_BUFFER and self._unsaved_count:
            self._source_hint.setText(
                "将包含 {0} 章未保存修改（读取当前编辑缓冲，不写回源文件）。".format(
                    self._unsaved_count
                )
            )
        else:
            self._source_hint.setText("当前没有未保存修改：两种来源内容一致。")
        source_tone = "warning" if (self._conflicts or (self.source_mode() == SOURCE_MODE_SAVED and self._unsaved_count)) else "neutral"
        self._apply_dynamic_prop(self._source_hint, "statusTone", source_tone)
        if self._views is not None and hasattr(self, "_compact_page"):
            self._draft = ExportDraftState(request, self.source_mode(), len(self._chapters), filename)
            self._update_compact_draft(self._draft)

        kind = self.scope_kind()
        total_chapters = len(self._chapters)
        if kind == SCOPE_CHAPTERS:
            selected_count = len(self.selected_chapters())
            visible_count = sum(
                1 for r in range(self._chapter_list.count())
                if not self._chapter_list.item(r).isHidden()
            )
            self._scope_count_pill.setText("已选 {0} / {1} 章".format(selected_count, total_chapters))
            self._apply_dynamic_prop(
                self._scope_count_pill,
                "pillTone",
                "success" if selected_count else "warning",
            )
            if selected_count:
                filter_note = (
                    "（仅显示匹配 {0} 项）".format(visible_count)
                    if visible_count != total_chapters
                    else ""
                )
                self._chapter_hint.setText(
                    "已选 {0} / {1} 章{2}，将按文档顺序导出（父章节正文可独立勾选）。".format(
                        selected_count, total_chapters, filter_note
                    )
                )
                self._apply_dynamic_prop(self._chapter_hint, "statusTone", "neutral")
            elif total_chapters:
                self._chapter_hint.setText(
                    (f"已选 0 / {total_chapters} 章，请至少选择一章。"
                     if self._compact_session else
                     f"已选 0 / {total_chapters} 章（提交时将按整份文档回退）。")
                )
                self._apply_dynamic_prop(self._chapter_hint, "statusTone", "warning")
        elif kind == SCOPE_CURRENT_CHAPTER:
            self._scope_count_pill.setText("当前章节" if self._current_chapter else "未打开章节")
            self._apply_dynamic_prop(
                self._scope_count_pill,
                "pillTone",
                "accent" if self._current_chapter else "warning",
            )
        else:
            self._scope_count_pill.setText("整份（{0} 章）".format(total_chapters))
            self._apply_dynamic_prop(self._scope_count_pill, "pillTone", "accent")

    def _clear_errors(self) -> None:
        self._error_label.setVisible(False)
        self._error_label.setText("")
        candidates = [
            getattr(self, "_destination_entry", None),
            getattr(self, "_compact_destination", None),
            getattr(self, "_name_entry", None),
            getattr(self, "_scope_combo", None),
            getattr(self, "_source_combo", None),
            getattr(self, "_pick_existing_file_btn", None),
            getattr(self, "_pick_source_word_btn", None),
            getattr(self, "_generate_template_btn", None),
            getattr(self, "_cancel_template_task_btn", None),
            getattr(self, "_document_no", None),
            getattr(self, "_document_name", None),
            getattr(self, "_document_version", None),
        ]
        if hasattr(self, "_property_entries"):
            candidates.extend(self._property_entries.values())
        for widget in candidates:
            if widget is not None and widget.property("hasError"):
                widget.setProperty("hasError", False)
                widget.style().unpolish(widget)
                widget.style().polish(widget)

    def _set_field_error(self, widget: Optional[QWidget], message: str) -> None:
        self._clear_errors()
        self._error_label.setText(message)
        self._error_label.setVisible(True)
        if widget is not None:
            widget.setProperty("hasError", True)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            try:
                widget.setFocus()
            except Exception:
                pass

    def _on_submit(self) -> None:
        if self._request is not None:
            return
        self._clear_errors()
        if self._compact_session:
            draft = self._draft
            if draft.request.scope.kind == SCOPE_CHAPTERS and not draft.request.scope.chapters:
                self._set_field_error(None, "请在「改选章节」中至少选择一章。")
                return
            requested = str(draft.request.destination or self._default_destination)
            if requested:
                target = Path(requested)
                # 不存在的目录交给服务端 resolve_export_directory 按设计 mkdir/回退；
                # 这里只拦截相对路径、同名的已存在文件与已存在但不可写的目录。
                if (
                    not target.is_absolute()
                    or (target.exists() and not target.is_dir())
                    or (target.is_dir() and not os.access(target, os.W_OK))
                ):
                    self._set_field_error(
                        self._compact_destination if self._views.currentWidget() is self._compact_page
                        else self._destination_entry,
                        "输出目录不可用，请选择一个可写目录。",
                    )
                    return
            if self._check_conflicts is not None:
                conflicts = list(self._check_conflicts(draft.request.scope))
                if conflicts != self._conflicts:
                    previous = draft.source_choice
                    self._conflicts = conflicts
                    self._populate_source_choices("" if conflicts else previous or SOURCE_MODE_CURRENT_BUFFER)
                    self._on_source_changed()
        if self._template_runner is not None and self._template_runner.is_running:
            self._set_field_error(
                self._cancel_template_task_btn,
                "正在解析或生成导出模板，请等待完成后再导出，或先点击「取消操作」。",
            )
            return
        tpl_kind = self.template_kind()
        if tpl_kind == TEMPLATE_KIND_EXISTING:
            if (
                self._active_template is None
                or self._active_template.kind != TEMPLATE_KIND_EXISTING
                or not self._active_template.template_path
                or not Path(self._active_template.template_path).is_file()
            ):
                self._set_field_error(
                    self._pick_existing_file_btn,
                    "当前模式为「选择已有模板」，请先选择一个有效的 .docx 文件，或切回「使用项目模板」。",
                )
                return
        elif tpl_kind == TEMPLATE_KIND_GENERATED:
            if (
                self._generated_stale
                or self._active_template is None
                or self._active_template.kind != TEMPLATE_KIND_GENERATED
                or not self._active_template.template_path
                or not Path(self._active_template.template_path).is_file()
            ):
                if self._word_plan is not None:
                    self._set_field_error(
                        self._generate_template_btn,
                        "请先点击「生成并选用此模板」按当前起点生成可用模板，或切回项目/已有模板。",
                    )
                else:
                    self._set_field_error(
                        self._pick_source_word_btn,
                        "请先选择源 Word (.docx) 文档并生成模板，或切回「使用项目模板」。",
                    )
                return
        if not self.source_mode():
            self._set_field_error(
                self._source_combo,
                "检测到外部修改与窗口未保存冲突，请先在「内容来源」中明确选择采用窗口或磁盘。",
            )
            return
        if self._has_document_fields and self._document_no is not None:
            from doc_tool.domain.paths import build_output_filename
            from doc_tool.application.export.document_properties import validate_property_value
            try:
                build_output_filename(
                    self._document_no.text().strip(),
                    self._document_name.text().strip(),
                    self._document_version.text().strip(),
                    self._document_type,
                )
            except (ValueError, Exception) as exc:
                err_str = str(exc)
                target = self._document_no
                if "documentNo" in err_str or "文件编号" in err_str or "编号" in err_str:
                    target = self._document_no
                elif "文件名称" in err_str or "名称" in err_str:
                    target = self._document_name
                elif "版本" in err_str:
                    target = self._document_version
                self._set_field_error(target, "文档信息需要完善：" + err_str)
                return

            for key, entry in self._property_entries.items():
                is_editable = self._property_info[key].get("editable", True) if key in self._property_info else True
                orig_val = str(self._property_info.get(key, {}).get("value") or "")
                if is_editable and entry.text() != orig_val:
                    try:
                        info = self._property_info.get(key, {"label": key.removeprefix("custom:"), "type": "lpwstr", "editable": True})
                        validate_property_value(info, entry.text())
                    except (ValueError, Exception) as exc:
                        self._set_field_error(entry, "文档属性需要完善：" + str(exc))
                        return
        self._request = self.request()
        self.accept()

    def apply_request(self, request: ExportRequest) -> None:
        """把已有请求带入表单（旧轮“更改设置”）；只读取真实字段，不反解析文本。"""
        if request is None:
            return
        for fmt, box in self._format_boxes.items():
            box.setChecked(fmt in request.formats)
        index = self._scope_combo.findData(request.scope.kind)
        if index >= 0:
            self._scope_combo.setCurrentIndex(index)
        if request.scope.kind == SCOPE_CURRENT_CHAPTER:
            self._current_chapter = request.scope.current if request.scope.current in self._chapters else ""
            index = self._scope_combo.findData(SCOPE_CURRENT_CHAPTER)
            self._scope_combo.setItemText(
                index, "当前章：{0}".format(Path(self._current_chapter).name or "（原章节已不可用，可改选范围）"),
            )
            self._scope_mode_buttons[SCOPE_CURRENT_CHAPTER].setToolTip(
                self._current_chapter or "原章节已不可用，可改选范围"
            )
            self._refresh_scope_overview()
        chosen = set(request.scope.chapters or [])
        if chosen:
            for row in range(self._chapter_list.count()):
                item = self._chapter_list.item(row)
                value = str(item.data(Qt.ItemDataRole.UserRole) or item.text())
                item.setCheckState(
                    Qt.CheckState.Checked if value in chosen else Qt.CheckState.Unchecked
                )
        index = self._source_combo.findData(request.source_mode)
        if index >= 0:
            self._source_combo.setCurrentIndex(index)
        if request.destination:
            self._destination_entry.setText(request.destination)
        if request.output_name:
            self._name_entry.setText(request.output_name)
        if hasattr(request, "refresh") and hasattr(self, "_refresh_box"):
            self._refresh_box.setChecked(bool(request.refresh))
        sel = request.effective_template_selection()
        if sel.kind == TEMPLATE_KIND_PROJECT:
            t_idx = self._template_mode_combo.findData(TEMPLATE_KIND_PROJECT)
            if t_idx >= 0:
                self._template_mode_combo.setCurrentIndex(t_idx)
        elif sel.kind == TEMPLATE_KIND_EXISTING:
            cand = sel.template_path or sel.saved_as_path
            if cand and Path(cand).is_file():
                self.select_existing_template(cand, show_errors=False)
            else:
                t_idx = self._template_mode_combo.findData(TEMPLATE_KIND_EXISTING)
                if t_idx >= 0:
                    self._template_mode_combo.setCurrentIndex(t_idx)
                self._set_template_status(
                    "原轮所用模板文件不存在：{0}，请重新选择或切回项目模板。".format(
                        sel.template_name or cand or "未记录"
                    ),
                    is_error=True,
                )
        elif sel.kind == TEMPLATE_KIND_GENERATED:
            if sel.template_path and Path(sel.template_path).is_file():
                self._active_template = sel
                self._last_valid_template = sel
                self._last_generated_template = sel
                t_idx = self._template_mode_combo.findData(TEMPLATE_KIND_GENERATED)
                if t_idx >= 0:
                    self._template_mode_combo.setCurrentIndex(t_idx)
                self._sync_properties_for_active_template(quiet=True)
            elif sel.saved_as_path and Path(sel.saved_as_path).is_file():
                self.select_existing_template(sel.saved_as_path, show_errors=False)
                self._set_template_status(
                    "原轮临时生成的模板已清理，已自动载入当时另存的副本：{0}".format(
                        Path(sel.saved_as_path).name
                    ),
                    is_error=False,
                )
            else:
                t_idx = self._template_mode_combo.findData(TEMPLATE_KIND_GENERATED)
                if t_idx >= 0:
                    self._template_mode_combo.setCurrentIndex(t_idx)
                self._set_template_status(
                    "原轮临时生成的模板已清理（源文档：{0}），请重新生成或切换其他模板。".format(
                        Path(sel.source_docx).name if sel.source_docx else "未记录"
                    ),
                    is_error=True,
                )
                self._recovery_notice.setText(
                    (self._recovery_notice.text() + "\n" if self._recovery_notice.text() else "")
                    + "原轮临时生成的导出模板已清理，请重新选择或生成模板。"
                )
                self._recovery_notice.setVisible(True)
        self._sync_template_controls()
        if self._has_document_fields:
            if request.document_no is not None:
                self._document_no.setText(request.document_no)
                self._document_no_edited = True
            if request.document_name is not None:
                self._document_name.setText(request.document_name)
                self._document_name_edited = True
            if request.document_version is not None:
                self._document_version.setText(request.document_version)
                self._version_edited = True
            for key, value in (request.document_properties or {}).items():
                if key.startswith("custom:") and key not in self._property_entries:
                    prop_name = key.removeprefix("custom:")
                    self._custom_keys_added.add(key)
                    self._property_info[key] = {
                        "label": prop_name,
                        "value": str(value),
                        "type": "lpwstr",
                        "editable": True,
                        "category": "custom",
                    }
            if any(k in self._custom_keys_added for k in (request.document_properties or {})):
                self._rebuild_property_groups()

            for key, value in (request.document_properties or {}).items():
                if key in self._property_entries and (key not in self._property_info or self._property_info[key].get("editable", True)):
                    self._property_entries[key].setText(value)
                    self._edited_property_keys.add(key)
            if hasattr(self, "_other_properties_toggle") and self._other_properties_toggle is not None:
                if any(k in (request.document_properties or {}) for k in getattr(self, "_other_keys", [])):
                    self._other_properties_toggle.setChecked(True)
            missing = [
                key for key in (request.document_properties or {})
                if key not in self._property_entries
                or (key in self._property_info and not self._property_info[key].get("editable", True))
            ]
            if missing:
                self._recovery_notice.setText("原轮部分文档属性在当前模板中不可编辑：" + "、".join(missing))
                self._recovery_notice.setVisible(True)
        index = self._layout_combo.findData(request.layout_profile)
        if index >= 0:
            self._layout_combo.setCurrentIndex(index)
        layout_data = request.layout or {}
        if isinstance(layout_data, dict):
            index = self._image_combo.findData(str(layout_data.get("image_width") or "auto-width"))
            if index >= 0:
                self._image_combo.setCurrentIndex(index)
            index = self._table_combo.findData(str(layout_data.get("table_width") or TABLE_KEEP))
            if index >= 0:
                self._table_combo.setCurrentIndex(index)
            self._repeat_header.setChecked(bool(layout_data.get("repeat_header", False)))
            self._allow_split.setChecked(bool(layout_data.get("allow_row_split", True)))
            self._page_break.setChecked(
                bool(layout_data.get("page_break_before_chapter", False))
            )
            landscape = list(layout_data.get("landscape_chapters") or [])
            if landscape:
                self._landscape_count.setValue(min(len(landscape), self._landscape_count.maximum()))
        index = self._variant_combo.findData(str(request.variant_id or ""))
        if index >= 0:
            self._variant_combo.setCurrentIndex(index)
        self._include_original.setChecked(bool(request.include_original))
        self._strict.setChecked(bool(request.strict))
        if (request.layout_profile != MODE_TEMPLATE or self._image_combo.currentData() != "auto-width"
                or self._table_combo.currentData() != TABLE_KEEP or self._repeat_header.isChecked()
                or not self._allow_split.isChecked() or self._page_break.isChecked()
                or self._landscape_count.value() or self._variant_combo.currentData()
                or self._include_original.isChecked() or self._strict.isChecked()):
            self._advanced_box.setChecked(True)
        self._refresh_summary()
        # 刷新后再追加“原范围失效”提醒：_refresh_summary 会重写该提示。
        if request.scope.kind == SCOPE_CHAPTERS and request.scope.chapters:
            missing = [c for c in request.scope.chapters if c not in self._chapters]
            if missing:
                self._chapter_hint.setText(
                    "原请求中的部分章节已不可用：{0}（可改选或改用整份）".format(
                        "、".join(missing[:3])
                    )
                )
                self._apply_dynamic_prop(self._chapter_hint, "statusTone", "warning")
        elif request.scope.kind == SCOPE_CURRENT_CHAPTER and not self._current_chapter:
            self._chapter_hint.setText("原请求的当前章已不可用：请改选章节或整份；直接提交将按整份文档回退。")
            self._apply_dynamic_prop(self._chapter_hint, "statusTone", "warning")

    def submitted_request(self) -> Optional[ExportRequest]:
        return self._request


__all__ = [
    "FORMAT_CHOICES",
    "ExportSettingsDialog",
    "build_export_request",
    "describe_request",
]
