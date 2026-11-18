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

from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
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
    QSpinBox,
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
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("导出设置")
        self.resize(760, 720)
        self._project_root = str(project_root or "")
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
        self._has_document_fields = (document_name is not None) or bool(self._property_info)
        self._initial_document_no = str(document_no or "").strip()
        self._initial_document_name = str(document_name or "").strip()
        self._document_type = document_type
        self._current_document_version = str(document_version or "")
        self._saved_document_version = str(saved_document_version or document_version or "")
        self._version_edited = False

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
        outer_layout.setSpacing(12)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        content = QWidget(scroll)
        scroll.setWidget(content)
        outer_layout.addWidget(scroll, 1)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        self._recovery_notice = QLabel(str(notice), self)
        self._recovery_notice.setWordWrap(True)
        self._recovery_notice.setVisible(bool(notice))
        layout.addWidget(self._recovery_notice)
        layout.setSpacing(12)

        # =====================================================================
        # 基础常用项（优先呈现，可直接开始）
        # =====================================================================

        # --- 导出模板 ---
        layout.addWidget(self._section_label("导出模板"))
        tpl_row = QHBoxLayout()
        self._template_mode_combo = QComboBox(self)
        self._template_mode_combo.setObjectName("exportTemplateModeCombo")
        self._template_mode_combo.addItem("使用项目模板", TEMPLATE_KIND_PROJECT)
        self._template_mode_combo.addItem("选择已有模板", TEMPLATE_KIND_EXISTING)
        self._template_mode_combo.addItem("从 Word 生成模板", TEMPLATE_KIND_GENERATED)
        self._template_mode_combo.currentIndexChanged.connect(self._on_template_mode_changed)
        tpl_row.addWidget(self._template_mode_combo, 1)

        self._pick_existing_file_btn = QPushButton("选择模板文件…", self)
        self._pick_existing_file_btn.setObjectName("exportPickExistingTemplateBtn")
        self._pick_existing_file_btn.clicked.connect(self._on_pick_existing_file)
        tpl_row.addWidget(self._pick_existing_file_btn)

        self._pick_library_btn = QPushButton("从模板库选择…", self)
        self._pick_library_btn.setObjectName("exportPickLibraryTemplateBtn")
        self._pick_library_btn.clicked.connect(self._on_pick_from_library)
        tpl_row.addWidget(self._pick_library_btn)

        self._pick_source_word_btn = QPushButton("选择 Word 并预览起点…", self)
        self._pick_source_word_btn.setObjectName("exportPickWordSourceBtn")
        self._pick_source_word_btn.clicked.connect(self._on_pick_source_word)
        tpl_row.addWidget(self._pick_source_word_btn)

        self._save_generated_btn = QPushButton("另存为独立模板…", self)
        self._save_generated_btn.setObjectName("exportSaveGeneratedTemplateBtn")
        self._save_generated_btn.setEnabled(False)
        self._save_generated_btn.clicked.connect(self._on_save_generated_template)
        tpl_row.addWidget(self._save_generated_btn)
        layout.addLayout(tpl_row)

        self._template_current_label = QLabel("", self)
        self._template_current_label.setObjectName("exportTemplateCurrentLabel")
        self._template_current_label.setWordWrap(True)
        layout.addWidget(self._template_current_label)

        self._template_status_label = QLabel("", self)
        self._template_status_label.setObjectName("exportTemplateStatusLabel")
        self._template_status_label.setProperty("statusTone", "info")
        self._template_status_label.setWordWrap(True)
        self._template_status_label.setVisible(False)
        layout.addWidget(self._template_status_label)

        self._word_preview_panel = QGroupBox("从 Word 提取模板与正文清除边界", self)
        self._word_preview_panel.setObjectName("exportWordPreviewPanel")
        preview_layout = QVBoxLayout(self._word_preview_panel)
        self._boundary_summary_label = QLabel(
            "选择任意 .docx 文档后，将识别并预览待清除的旧正文起点，支持手动点击列表调整。",
            self._word_preview_panel,
        )
        self._boundary_summary_label.setWordWrap(True)
        self._boundary_summary_label.setObjectName("statusMuted")
        preview_layout.addWidget(self._boundary_summary_label)

        self._boundary_list = QListWidget(self._word_preview_panel)
        self._boundary_list.setObjectName("exportWordBoundaryList")
        self._boundary_list.setMinimumHeight(130)
        self._boundary_list.setMaximumHeight(190)
        self._boundary_list.currentRowChanged.connect(self._on_boundary_row_selected)
        preview_layout.addWidget(self._boundary_list)

        preview_actions = QHBoxLayout()
        self._use_default_cut_btn = QPushButton("恢复默认起点", self._word_preview_panel)
        self._use_default_cut_btn.setObjectName("exportUseDefaultBoundaryBtn")
        self._use_default_cut_btn.setEnabled(False)
        self._use_default_cut_btn.clicked.connect(self._on_restore_default_boundary)
        preview_actions.addWidget(self._use_default_cut_btn)

        self._generate_template_btn = QPushButton("生成并选用此模板", self._word_preview_panel)
        self._generate_template_btn.setObjectName("exportGenerateTemplateBtn")
        self._generate_template_btn.setEnabled(False)
        self._generate_template_btn.clicked.connect(self._on_generate_template_clicked)
        preview_actions.addWidget(self._generate_template_btn)

        self._cancel_template_task_btn = QPushButton("取消操作", self._word_preview_panel)
        self._cancel_template_task_btn.setObjectName("exportCancelTemplateTaskBtn")
        self._cancel_template_task_btn.setVisible(False)
        self._cancel_template_task_btn.clicked.connect(self._cancel_running_template_task)
        preview_actions.addWidget(self._cancel_template_task_btn)
        preview_actions.addStretch(1)
        preview_layout.addLayout(preview_actions)
        self._word_preview_panel.setVisible(False)
        layout.addWidget(self._word_preview_panel)

        # --- 放在哪里 ---
        layout.addWidget(self._section_label("放在哪里"))
        dest_row = QHBoxLayout()
        self._destination_entry = QLineEdit(self)
        self._destination_entry.setText(str(destination or ""))
        self._destination_entry.setPlaceholderText("默认项目 output 目录")
        self._destination_entry.textChanged.connect(self._refresh_summary)
        dest_row.addWidget(self._destination_entry, 1)
        pick_btn = QDialogButtonBox(self)
        browse = pick_btn.addButton("选择目录…", QDialogButtonBox.ButtonRole.ActionRole)
        browse.clicked.connect(self._pick_destination)
        dest_row.addWidget(pick_btn)
        layout.addLayout(dest_row)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("文件名（可选）：", self))
        self._name_entry = QLineEdit(self)
        self._name_entry.setPlaceholderText("留空＝按文档编号与版本自动命名")
        self._name_entry.setToolTip("留空使用文件编号、文件名称和版本；遇到同名文件时自动使用新文件名。")
        self._name_entry.textChanged.connect(self._refresh_summary)
        name_row.addWidget(self._name_entry, 1)
        layout.addLayout(name_row)

        # --- 导出范围 ---
        layout.addWidget(self._section_label("导出范围"))
        scope_row = QHBoxLayout()
        self._scope_combo = QComboBox(self)
        self._scope_combo.addItem("整份文档", SCOPE_PROJECT)
        self._scope_combo.addItem(
            "当前章：{0}".format(Path(self._current_chapter).name or "（未打开章节）"),
            SCOPE_CURRENT_CHAPTER,
        )
        self._scope_combo.addItem("所选章节", SCOPE_CHAPTERS)
        self._scope_combo.currentIndexChanged.connect(self._on_scope_changed)
        scope_row.addWidget(self._scope_combo, 1)
        layout.addLayout(scope_row)

        self._chapter_toolbar = QWidget(self)
        self._chapter_toolbar.setObjectName("exportChapterToolbar")
        chap_bar = QHBoxLayout(self._chapter_toolbar)
        chap_bar.setContentsMargins(0, 0, 0, 0)
        chap_bar.setSpacing(6)
        self._chapter_search = QLineEdit(self._chapter_toolbar)
        self._chapter_search.setObjectName("exportChapterSearch")
        self._chapter_search.setClearButtonEnabled(True)
        self._chapter_search.setPlaceholderText("按章节标题或路径搜索（跨筛选保留已勾选项）…")
        self._chapter_search.textChanged.connect(self._filter_chapter_list)
        chap_bar.addWidget(self._chapter_search, 1)

        self._check_filtered_btn = QPushButton("勾选筛选结果", self._chapter_toolbar)
        self._check_filtered_btn.setObjectName("exportCheckFilteredBtn")
        self._check_filtered_btn.clicked.connect(lambda: self._check_filtered_chapters(True))
        chap_bar.addWidget(self._check_filtered_btn)

        self._uncheck_filtered_btn = QPushButton("取消筛选结果", self._chapter_toolbar)
        self._uncheck_filtered_btn.setObjectName("exportUncheckFilteredBtn")
        self._uncheck_filtered_btn.clicked.connect(lambda: self._check_filtered_chapters(False))
        chap_bar.addWidget(self._uncheck_filtered_btn)
        self._chapter_toolbar.setVisible(False)
        layout.addWidget(self._chapter_toolbar)

        self._chapter_list = QListWidget(self)
        self._chapter_list.setObjectName("exportChapterList")
        self._chapter_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        for chapter in self._chapters:
            display = (
                "{0}（章前言 / _index.md）".format(
                    Path(chapter).parent.as_posix() if Path(chapter).parent.as_posix() != "." else "根目录"
                )
                if Path(chapter).name.lower() == "_index.md"
                else chapter
            )
            item = QListWidgetItem(display, self._chapter_list)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, chapter)
        self._chapter_list.itemChanged.connect(lambda _i: self._refresh_summary())
        self._chapter_list.setVisible(False)
        layout.addWidget(self._chapter_list, 2)
        self._chapter_hint = QLabel("", self)
        self._chapter_hint.setObjectName("statusMuted")
        self._chapter_hint.setWordWrap(True)
        layout.addWidget(self._chapter_hint)

        # --- 内容来源 ---
        layout.addWidget(self._section_label("内容来源"))
        self._source_combo = QComboBox(self)
        if self._conflicts:
            self._source_combo.addItem("请选择内容来源（检测到外部与窗口修改冲突）", "")
            self._source_combo.addItem("采用窗口修改（未纳入外部磁盘修改）", SOURCE_MODE_CURRENT_BUFFER)
            self._source_combo.addItem("采用磁盘修改（未纳入窗口未保存修改）", SOURCE_MODE_SAVED)
            self._source_combo.setCurrentIndex(0)
        else:
            self._source_combo.addItem("当前编辑内容（含未保存修改）", SOURCE_MODE_CURRENT_BUFFER)
            self._source_combo.addItem("已保存版本", SOURCE_MODE_SAVED)
            if self._unsaved_count == 0:
                idx = self._source_combo.findData(SOURCE_MODE_SAVED)
                if idx >= 0:
                    self._source_combo.setCurrentIndex(idx)
        self._source_combo.currentIndexChanged.connect(self._on_source_changed)
        layout.addWidget(self._source_combo)
        self._source_hint = QLabel("", self)
        self._source_hint.setObjectName("statusMuted")
        self._source_hint.setWordWrap(True)
        layout.addWidget(self._source_hint)

        # --- 导出格式 ---
        layout.addWidget(self._section_label("导出格式"))
        formats_row = QHBoxLayout()
        self._format_boxes = {}
        for fmt in FORMAT_CHOICES:
            box = QCheckBox(format_label(fmt), self)
            box.setChecked(fmt == FORMAT_DOCX)
            box.toggled.connect(self._refresh_summary)
            self._format_boxes[fmt] = box
            formats_row.addWidget(box)
        formats_row.addStretch(1)
        layout.addLayout(formats_row)

        self._filename_preview = QLabel("", self)
        self._filename_preview.setWordWrap(True)
        layout.addWidget(self._filename_preview)

        self._format_hint = QLabel(
            "PDF 需要本机可用的转换环境；缺少时其它格式仍会生成并单独标注。",
            self,
        )
        self._format_hint.setObjectName("statusMuted")
        self._format_hint.setWordWrap(True)
        layout.addWidget(self._format_hint)

        # =====================================================================
        # 高级设置（默认折叠：文档属性、域刷新、排版细节）
        # =====================================================================
        self._advanced_box = QGroupBox("高级设置（默认折叠）", self)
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
        self._refresh_box = QCheckBox("启用 Word 字段刷新（更新 TOC 目录、NUMPAGES 页码与域代码）", self._advanced_box)
        # WPS 接管 Word.Application 时刷新不可靠：默认关闭，改用静态目录
        # （条目正确、页码待刷新），用户仍可手动勾选。
        self._refresh_box.setChecked(bool(refresh_default))
        self._refresh_box.setToolTip("使用本机 Microsoft Word 刷新文档目录、页码及文档属性域；若当前机器未安装 Word 可取消勾选")
        self._refresh_box.toggled.connect(self._refresh_summary)
        advanced_layout.addWidget(self._refresh_box)

        # 文档属性设置（文件编号、名称、版本及 DOCPROPERTY 域）
        if self._has_document_fields:
            prop_group = QGroupBox("文档属性设置（DOCPROPERTY 域代码与模板属性）", self._advanced_box)
            self._prop_group = prop_group
            prop_layout = QVBoxLayout(prop_group)

            sync_row = QHBoxLayout()
            self._sync_template_btn = QPushButton("🔄 重新扫描底模", prop_group)
            self._sync_template_btn.setToolTip("从 template.docx 重新扫描所有属性及正文/页眉页脚域代码")
            self._sync_template_btn.clicked.connect(self._on_sync_from_template)
            sync_row.addWidget(self._sync_template_btn)

            self._sync_project_btn = QPushButton("📋 从项目资料带入", prop_group)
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
            self._document_no = QLineEdit(str(document_no or ""), prop_group)
            self._document_name = QLineEdit(str(document_name or ""), prop_group)
            self._document_version = QLineEdit(self._current_document_version, prop_group)
            for label, entry in (("文件编号", self._document_no), ("文件名称", self._document_name), ("版本", self._document_version)):
                form.addRow(label, entry)
                entry.textChanged.connect(self._refresh_summary)
            self._document_version.textEdited.connect(self._mark_version_edited)
            prop_layout.addLayout(form)

            self._document_hint = QLabel("对应 Word【插入 → 文档部件 → 域 → 文档属性 (DOCPROPERTY)】，用于填充封面、页眉页脚与正文；仅作用于本次导出。", prop_group)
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

        layout_row = QHBoxLayout()
        layout_row.addWidget(QLabel("版式：", self._advanced_box))
        self._layout_combo = QComboBox(self._advanced_box)
        for value, label in _LAYOUT_LABELS:
            self._layout_combo.addItem(label, value)
        self._layout_combo.currentIndexChanged.connect(self._refresh_summary)
        layout_row.addWidget(self._layout_combo, 1)
        layout_row.addWidget(QLabel("图片宽度：", self._advanced_box))
        self._image_combo = QComboBox(self._advanced_box)
        self._image_combo.addItem("自适应页宽", "auto-width")
        self._image_combo.addItem("保持原始", "keep")
        self._image_combo.currentIndexChanged.connect(self._refresh_summary)
        layout_row.addWidget(self._image_combo, 1)
        advanced_layout.addLayout(layout_row)

        table_row = QHBoxLayout()
        table_row.addWidget(QLabel("普通表格列宽：", self._advanced_box))
        self._table_combo = QComboBox(self._advanced_box)
        for value, label in _TABLE_LABELS:
            self._table_combo.addItem(label, value)
        self._table_combo.currentIndexChanged.connect(self._refresh_summary)
        table_row.addWidget(self._table_combo, 1)
        self._repeat_header = QCheckBox("表头跨页重复", self._advanced_box)
        self._repeat_header.toggled.connect(self._refresh_summary)
        table_row.addWidget(self._repeat_header)
        self._allow_split = QCheckBox("允许行跨页", self._advanced_box)
        self._allow_split.setChecked(True)
        self._allow_split.toggled.connect(self._refresh_summary)
        table_row.addWidget(self._allow_split)
        advanced_layout.addLayout(table_row)

        page_row = QHBoxLayout()
        self._page_break = QCheckBox("章前分页", self._advanced_box)
        self._page_break.toggled.connect(self._refresh_summary)
        page_row.addWidget(self._page_break)
        page_row.addWidget(QLabel("横向章节数：", self._advanced_box))
        self._landscape_count = QSpinBox(self._advanced_box)
        self._landscape_count.setRange(0, len(self._chapters))
        self._landscape_count.valueChanged.connect(self._refresh_summary)
        page_row.addWidget(self._landscape_count)
        self._landscape_hint = QLabel("仅对所选章节按文档顺序生效", self._advanced_box)
        self._landscape_hint.setObjectName("statusMuted")
        page_row.addWidget(self._landscape_hint, 1)
        advanced_layout.addLayout(page_row)

        option_row = QHBoxLayout()
        option_row.addWidget(QLabel("变体：", self._advanced_box))
        self._variant_combo = QComboBox(self._advanced_box)
        self._variant_combo.addItem("（不使用变体）", "")
        for variant in self._variants:
            self._variant_combo.addItem(str(variant), str(variant))
        self._variant_combo.setEnabled(bool(self._variants))
        self._variant_combo.currentIndexChanged.connect(self._refresh_summary)
        option_row.addWidget(self._variant_combo, 1)
        self._include_original = QCheckBox("纳入原件", self._advanced_box)
        self._include_original.toggled.connect(self._refresh_summary)
        option_row.addWidget(self._include_original)
        self._strict = QCheckBox("严格模式", self._advanced_box)
        self._strict.toggled.connect(self._refresh_summary)
        option_row.addWidget(self._strict)
        advanced_layout.addLayout(option_row)
        self._advanced_hint = QLabel(
            "严格模式默认关闭：打开后未达标格式会在结果中单列，不阻断其它格式。",
            self._advanced_box,
        )
        self._advanced_hint.setObjectName("statusMuted")
        self._advanced_hint.setWordWrap(True)
        advanced_layout.addWidget(self._advanced_hint)
        layout.addWidget(self._advanced_box)

        # --- 实时摘要与错误提示 ---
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

        self._on_scope_changed(0)
        self._sync_template_controls()
        self._refresh_summary()

    # --- 小工具 ---

    def _rebuild_property_groups(self) -> None:
        """根据 self._property_info 分类构建/刷新业务自定义属性、内置标准属性与其他元数据。"""
        if not hasattr(self, "_properties_container_layout"):
            return
        while self._properties_container_layout.count():
            item = self._properties_container_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        previous_values = {k: entry.text() for k, entry in self._property_entries.items()}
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
        custom_group = QGroupBox("业务自定义属性（底模自定义与新增属性）", self._properties_container)
        custom_layout = QVBoxLayout(custom_group)
        custom_top_row = QHBoxLayout()
        custom_tip = QLabel("模板自定义属性（支持添加/删除，自动映射 Word 域）", custom_group)
        custom_tip.setObjectName("statusMuted")
        custom_top_row.addWidget(custom_tip)
        custom_top_row.addStretch(1)
        self._add_custom_btn = QPushButton("+ 添加自定义属性", custom_group)
        self._add_custom_btn.clicked.connect(self._on_add_custom_property)
        custom_top_row.addWidget(self._add_custom_btn)
        custom_layout.addLayout(custom_top_row)

        self._custom_prop_form = QFormLayout()
        custom_layout.addLayout(self._custom_prop_form)

        for key, info in custom_items.items():
            self._render_property_row(self._custom_prop_form, key, info, custom_group, previous_values, is_custom=True)

        self._properties_container_layout.addWidget(custom_group)

        # 2. Word 内置标准属性 (Built-in Properties)
        if standard_items:
            std_group = QGroupBox("Word 内置标准属性", self._properties_container)
            std_form = QFormLayout(std_group)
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

    def _set_template_status(self, message: str, *, is_error: bool = False) -> None:
        text = str(message or "").strip()
        self._template_status_label.setText(text)
        self._template_status_label.setProperty("statusTone", "failure" if is_error else "info")
        self._template_status_label.style().unpolish(self._template_status_label)
        self._template_status_label.style().polish(self._template_status_label)
        self._template_status_label.setVisible(bool(text))

    def _sync_template_controls(self) -> None:
        kind = self.template_kind()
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
        self._save_generated_btn.setVisible(kind == TEMPLATE_KIND_GENERATED or has_generated)
        self._save_generated_btn.setEnabled(has_generated)
        running = self._template_runner is not None and self._template_runner.is_running
        self._cancel_template_task_btn.setVisible(running)
        self._pick_source_word_btn.setEnabled(not running)
        self._generate_template_btn.setEnabled(
            (not running) and (self._word_plan is not None)
        )
        self._use_default_cut_btn.setEnabled(
            (not running)
            and (self._word_plan is not None)
            and (self._word_plan.cut_start_index != self._word_plan.default_cut_index)
        )
        active = self._active_template or self._default_project_template_selection()
        saved_note = (
            "（已另存：{0}）".format(Path(active.saved_as_path).name)
            if active.saved_as_path
            else ""
        )
        stale_note = "（已修改起点，请重新生成模板）" if self._generated_stale and kind == TEMPLATE_KIND_GENERATED else ""
        self._template_current_label.setText(
            "当前生效模板：{0}{1}{2}".format(active.display_label(), saved_note, stale_note)
        )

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

    def _sync_properties_for_active_template(self, *, quiet: bool = False) -> None:
        tpl_path = self._active_template_file()
        if not self._has_document_fields or tpl_path is None or not tpl_path.is_file():
            return
        from doc_tool.application.export.document_properties import inspect_document_properties

        try:
            new_info = inspect_document_properties(tpl_path)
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
            self._rebuild_property_groups()
            if not quiet and hasattr(self, "_prop_sync_status"):
                self._prop_sync_status.setText(
                    "已从当前所选模板重新扫描：检测到 {0} 个属性与域代码".format(len(self._property_info))
                )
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
        status_msg = "已选用模板：{0}（H1={1}）".format(
            cand.name, sel.heading_styles.get(1, "Heading1")
        )
        if notes:
            status_msg += "；" + "；".join(notes[:2])
        self._set_template_status(status_msg, is_error=False)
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
            for row, blk in enumerate(plan.blocks):
                kept_marker = "✓ 保留" if blk.index < plan.cut_start_index else "✕ 清除"
                text = "{0} | #{1} {2}".format(kept_marker, blk.index + 1, blk.label)
                item = QListWidgetItem(text, self._boundary_list)
                item.setData(Qt.ItemDataRole.UserRole, blk.index)
                if blk.index >= plan.cut_start_index and selected_row < 0:
                    selected_row = row
            tail_idx = plan.total_body_children
            if plan.blocks:
                tail_idx = max(plan.blocks[-1].index + 1, plan.total_body_children - 1 if plan.total_body_children > 0 else 0)
            tail_marker = "✕ 末尾" if plan.cut_start_index >= tail_idx else "✓ 前文含此处前"
            tail_item = QListWidgetItem(
                "{0} | （保留全部前文区块，仅从结尾起清空）".format(tail_marker),
                self._boundary_list,
            )
            tail_item.setData(Qt.ItemDataRole.UserRole, tail_idx)
            if selected_row < 0:
                selected_row = self._boundary_list.count() - 1
            if selected_row >= 0:
                self._boundary_list.setCurrentRow(selected_row)
            self._boundary_summary_label.setText(plan.boundary_summary())
        else:
            self._boundary_summary_label.setText(
                "选择任意 .docx 文档后，将识别并预览待清除的旧正文起点，支持手动点击列表调整。"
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
        self._set_template_status(status_msg, is_error=False)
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
        if tpl_path is None:
            if not self._project_root:
                self._prop_sync_status.setText("未指定项目目录且未选择外部模板，无法重新扫描")
            else:
                self._prop_sync_status.setText("当前模板文件不存在，无法重新扫描底模")
            self._prop_sync_status.setVisible(True)
            return
        from doc_tool.application.export.document_properties import inspect_document_properties
        try:
            new_info = inspect_document_properties(tpl_path)
            for k in list(self._custom_keys_added):
                if k not in new_info:
                    val = self._property_entries[k].text() if k in self._property_entries else ""
                    new_info[k] = {"label": k.removeprefix("custom:"), "value": val, "type": "lpwstr", "editable": True, "category": "custom"}
            self._property_info = new_info
            self._rebuild_property_groups()
            self._prop_sync_status.setText("已重新扫描底模（{0}）：共检测到 {1} 个属性与域代码".format(tpl_path.name, len(self._property_info)))
            self._prop_sync_status.setVisible(True)
            self._refresh_summary()
        except Exception as exc:
            self._prop_sync_status.setText("重新扫描底模失败：" + str(exc))
            self._prop_sync_status.setVisible(True)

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
            if manifest.documentName and hasattr(self, "_document_name") and self._document_name is not None:
                self._document_name.setText(manifest.documentName)
            if (rev_ver or manifest.documentVersion) and hasattr(self, "_document_version") and self._document_version is not None:
                self._document_version.setText(rev_ver or manifest.documentVersion)
                self._mark_version_edited(rev_ver or manifest.documentVersion)

            if "core:title" in self._property_entries and manifest.documentName:
                self._property_entries["core:title"].setText(manifest.documentName)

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
        for row in range(self._chapter_list.count()):
            item = self._chapter_list.item(row)
            rel = str(item.data(Qt.ItemDataRole.UserRole) or "")
            haystack = (rel + " " + item.text()).casefold()
            item.setHidden(bool(needle and needle not in haystack))
        self._refresh_summary()

    def _check_filtered_chapters(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._chapter_list.blockSignals(True)
        for row in range(self._chapter_list.count()):
            item = self._chapter_list.item(row)
            if not item.isHidden():
                item.setCheckState(state)
        self._chapter_list.blockSignals(False)
        self._refresh_summary()

    def _on_scope_changed(self, _index: int) -> None:
        kind = self.scope_kind()
        show_chapters = kind == SCOPE_CHAPTERS
        self._chapter_toolbar.setVisible(show_chapters)
        self._chapter_list.setVisible(show_chapters)
        if show_chapters and not self._chapters:
            self._chapter_hint.setText("当前项目没有可用章节：将按整份文档回退。")
        elif show_chapters:
            self._chapter_hint.setText(
                "已选 0 / {0} 章（请至少选择一章；若不选择任何章节，提交时将按整份文档回退）。".format(
                    len(self._chapters)
                )
            )
        else:
            self._chapter_hint.setText("")
        self._refresh_summary()

    def _on_advanced_toggled(self, checked: bool) -> None:
        self._advanced_content.setVisible(checked)
        self._advanced_box.setTitle(
            "高级设置（{0}）".format("已展开" if checked else "默认折叠")
        )
        self._refresh_summary()

    def _mark_version_edited(self, _text: str) -> None:
        self._version_edited = True

    def _on_source_changed(self, *_args) -> None:
        if self._has_document_fields and hasattr(self, "_document_version") and not self._version_edited:
            self._document_version.setText(
                self._saved_document_version if self.source_mode() == SOURCE_MODE_SAVED else self._current_document_version
            )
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
            document_version=self._document_version.text().strip() if self._has_document_fields and self._version_edited else None,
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
        if self.scope_kind() == SCOPE_CHAPTERS:
            total_chapters = len(self._chapters)
            selected_count = len(self.selected_chapters())
            visible_count = sum(
                1 for r in range(self._chapter_list.count())
                if not self._chapter_list.item(r).isHidden()
            )
            if selected_count:
                filter_note = (
                    "（当前匹配 {0} 项）".format(visible_count)
                    if visible_count != total_chapters
                    else ""
                )
                self._chapter_hint.setText(
                    "已选 {0} / {1} 章{2}，将按文档顺序导出（父章节正文可独立勾选）。".format(
                        selected_count, total_chapters, filter_note
                    )
                )
            elif total_chapters:
                self._chapter_hint.setText(
                    "已选 0 / {0} 章（请至少选择一章；若不选择任何章节，提交时将按整份文档回退）。".format(
                        total_chapters
                    )
                )

    def _clear_errors(self) -> None:
        self._error_label.setVisible(False)
        self._error_label.setText("")
        candidates = [
            getattr(self, "_destination_entry", None),
            getattr(self, "_name_entry", None),
            getattr(self, "_scope_combo", None),
            getattr(self, "_source_combo", None),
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
        self._clear_errors()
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
            if request.document_name is not None:
                self._document_name.setText(request.document_name)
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
        elif request.scope.kind == SCOPE_CURRENT_CHAPTER and not self._current_chapter:
            self._chapter_hint.setText("原请求的当前章已不可用：请改选章节或整份；直接提交将按整份文档回退。")

    def submitted_request(self) -> Optional[ExportRequest]:
        return self._request


__all__ = [
    "FORMAT_CHOICES",
    "ExportSettingsDialog",
    "build_export_request",
    "describe_request",
]
