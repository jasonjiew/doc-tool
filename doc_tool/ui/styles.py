# -*- coding: utf-8 -*-
"""集中 QSS 主题与 Qt 原生高 DPI。

浅色为默认主题，提供深色切换入口（``toggle_theme``）。语义色沿用
``SEMANTIC_COLORS``；状态含义始终由文字表达，颜色只是辅助通道。

高 DPI 由 Qt 6 原生处理（默认开启 per-monitor 缩放），不再依赖
``shcore.SetProcessDpiAwareness`` hack——``setup_high_dpi`` 保留为
空操作以兼容旧调用与既有测试。

控件层级通过动态属性选择器表达：
- ``QPushButton[btnRole=primary|secondary|compact]``
- ``QLabel[statusTone=neutral|success|warning|failure]``
"""

from __future__ import annotations

import os

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QColor, QPalette

from doc_tool.resources import resource_path

# --- 字体层级（微软雅黑中文字体栈，等宽回退 Consolas） ---
# 注意：QSS 的 px 是物理像素、不随系统显示缩放；用 pt（点）才会按 DPI 缩放。
FONT_FAMILY = "Microsoft YaHei UI"
FONT_FAMILY_MONO = "Consolas"
FONT_BODY = 10
FONT_SMALL = 9
FONT_HEADING = 12
FONT_TITLE = 16

# --- 标准间距（逻辑像素） ---
SPACE_XS = 4
SPACE_SM = 8
SPACE_MD = 12
SPACE_LG = 20

# --- 语义色（浅色主题） ---
SEMANTIC_COLORS = {
    "neutral": "#4b5563",
    "success": "#176b3a",
    "warning": "#8a5a00",
    "failure": "#a12622",
    "purple": "#7c3aed",
    "accent": "#2563eb",
    "muted": "#57606a",
}

# --- 语义色（深色主题） ---
SEMANTIC_COLORS_DARK = {
    "neutral": "#9ca3af",
    "success": "#4ade80",
    "warning": "#fbbf24",
    "failure": "#f87171",
    "purple": "#c084fc",
    "accent": "#3b82f6",
    "muted": "#9ca3af",
}

# 浅色主题面板色板
_LIGHT = {
    "window": "#f5f6f8",
    "panel": "#ffffff",
    "panel_alt": "#f0f1f4",
    "border": "#d5d8dd",
    "text": "#1f2328",
    "text_muted": "#57606a",
    "text_on_accent": "#ffffff",
    "accent": "#2563eb",
    "accent_hover": "#1d4ed8",
    "accent_press": "#1e40af",
    "accent_soft": "#dbeafe",
    "selection_bg": "#dbeafe",
    "selection_fg": "#1f2328",
    "input_bg": "#ffffff",
    "disabled_text": "#9ca3af",
    "running_hl": "#eff6ff",
    "pdf_icon_bg": "#fee2e2",
    "pdf_icon_fg": "#dc2626",
    "success_soft": "#f0fdf4",
    "warning_soft": "#fffbeb",
    "failure_soft": "#fef2f2",
}

# 深色主题面板色板
_DARK = {
    "window": "#1e1f24",
    "panel": "#26272e",
    "panel_alt": "#2c2d35",
    "border": "#3a3b44",
    "text": "#e5e7eb",
    "text_muted": "#9ca3af",
    "text_on_accent": "#ffffff",
    "accent": "#3b82f6",
    "accent_hover": "#2563eb",
    "accent_press": "#1d4ed8",
    "accent_soft": "#26334a",
    "selection_bg": "#2b3a5a",
    "selection_fg": "#e5e7eb",
    "input_bg": "#1b1c21",
    "disabled_text": "#6b7280",
    "running_hl": "#26334a",
    "pdf_icon_bg": "#3c2125",
    "pdf_icon_fg": "#f87171",
    "success_soft": "#14291f",
    "warning_soft": "#2d2310",
    "failure_soft": "#2d1618",
}


def _font_rule(pt: int, bold: bool = False) -> str:
    # 用 pt 而非 px：px 是物理像素不随 DPI 缩放，pt 会随系统显示缩放。
    return 'font-family: "{0}", "Microsoft YaHei", "PingFang SC", sans-serif;' \
        ' font-size: {1}pt;'.format(FONT_FAMILY, pt) + (
            " font-weight: 600;" if bold else ""
        )


def build_qss(dark: bool = False) -> str:
    """构建整套 QSS 主题字符串（浅色默认 / 深色可切换）。"""
    c = _DARK if dark else _LIGHT
    sem = SEMANTIC_COLORS_DARK if dark else SEMANTIC_COLORS
    running_hl = c["running_hl"]

    tone_rules = []
    for tone, color in sem.items():
        tone_rules.append(
            'QLabel[statusTone="{0}"], QStatusBar QLabel[statusTone="{0}"]'
            " {{ color: {1}; }}".format(tone, color)
        )
        tone_rules.append(
            'QLabel[statusTone="{0}"][strong="true"]'
            " {{ color: {1}; font-weight: bold; }}".format(tone, color)
        )
    tone_qss = "\n".join(tone_rules)
    lan_bg = "#064e3b" if dark else "#ecfdf5"
    lan_fg = "#6ee7b7" if dark else "#047857"
    lan_bd = "#10b981" if dark else "#6ee7b7"
    lan_hv = "#065f46" if dark else "#d1fae5"
    dual_hv = "#262b36" if dark else "#f1f5f9"
    dual_muted = "#94a3b8" if dark else "#64748b"
    tone_qss += (
        f"\nQWidget#reviewBar QPushButton#barLanReviewBtn[lanReviewActive=\"true\"] {{"
        f" background: {lan_bg}; color: {lan_fg}; border: 1px solid {lan_bd};"
        f" font-weight: 600; }}"
        f"\nQWidget#reviewBar QPushButton#barLanReviewBtn[lanReviewActive=\"true\"]:hover {{ background: {lan_hv}; }}"
        f"\nQWidget#dualModeBar QPushButton {{"
        f" background: transparent; color: {dual_muted}; border: 1px solid transparent;"
        f" border-radius: 12px; padding: 3px 12px; font-weight: 500; }}"
        f"\nQWidget#dualModeBar QPushButton:hover {{ color: {c['text']}; background: {dual_hv}; }}"
        f"\nQWidget#dualModeBar QPushButton:checked {{"
        f" background: {c['accent']}; color: {c['text_on_accent']};"
        f" border-color: {c['accent']}; font-weight: 600; }}"
        f"\nQScrollArea#resultsScrollArea, QWidget#resultsRowsHost, QScrollArea#exportLeftScrollArea, QWidget#exportLeftContent {{ background: transparent; border: none; }}"
        f"\nQLabel#resultRowTitle {{ font-weight: 600; color: {c['text']}; }}"
        f"\nQListWidget#exportScopeOverviewList {{ background: {c['panel']}; border: 1px solid {c['border']}; border-radius: 6px; padding: 2px; }}"
        f"\nQListWidget#exportScopeOverviewList::item {{ padding: 4px 6px; border-radius: 4px; }}"
        f"\nQToolButton#resultsMoreBtn::menu-indicator, QToolButton#barQuickExportMenu::menu-indicator, QToolButton#barMoreBtn::menu-indicator {{ image: none; width: 0px; }}"
        f"\nQToolButton#exportDetailsToggle {{ background: transparent; color: {dual_muted}; border: 1px solid {c['border']}; border-radius: 6px; padding: 4px 10px; font-weight: 500; }}"
        f"\nQToolButton#exportDetailsToggle:hover {{ color: {c['text']}; background: {dual_hv}; }}"
        f"\nQToolButton#exportDetailsToggle:checked {{ color: {c['text']}; background: {dual_hv}; border-color: {c['border']}; font-weight: 600; }}"
    )

    return """
QWidget {{ {font_body} color: {text}; }}
QMainWindow, QDialog, QWizard {{ background: {window}; }}
QWidget[card="true"] {{ background: {panel}; border: 1px solid {border}; border-radius: 8px; }}

/* --- 菜单栏 / 菜单 --- */
QMenuBar {{ {font_body} background: {panel}; border-bottom: 1px solid {border}; }}
QMenuBar::item {{ padding: 4px 10px; background: transparent; }}
QMenuBar::item:selected {{ background: {selection_bg}; color: {selection_fg}; border-radius: 4px; }}
QMenu {{ {font_body} background: {panel}; border: 1px solid {border}; }}
QMenu::item {{ padding: 5px 22px; background: transparent; }}
QMenu::item:selected {{ background: {selection_bg}; color: {selection_fg}; }}
QMenu::separator {{ height: 1px; background: {border}; margin: 4px 8px; }}

/* --- 状态栏 --- */
QStatusBar {{ {font_small} background: {panel}; border-top: 1px solid {border}; color: {text_muted}; padding: 2px 4px; }}
QStatusBar::item {{ border: none; }}

/* --- 顶部项目条 --- */
QToolBar#projectBar {{ background: {panel}; border-bottom: 1px solid {border}; spacing: 8px; padding: 4px 8px; }}
QToolBar#projectBar QLabel {{ color: {text}; }}

QStatusBar QPushButton {{ {font_small} padding: 3px 8px; border-radius: 5px; }}
QStatusBar QPushButton#statusBranchBtn, QStatusBar QPushButton#updateCapsule {{
    color: {text}; background: {panel_alt}; border: 1px solid transparent;
}}
QStatusBar QPushButton#updateCapsule {{ background: transparent; color: {text_muted}; }}
QStatusBar QPushButton#updateCapsule[available="true"] {{ background: {accent}; color: {text_on_accent}; }}
QStatusBar QPushButton#updateCapsule:disabled {{ color: {disabled_text}; }}
QStatusBar QPushButton#statusBranchBtn:hover, QStatusBar QPushButton#updateCapsule:hover:enabled {{
    background: {accent_soft}; color: {text};
}}
QStatusBar QPushButton#statusBranchBtn:focus, QStatusBar QPushButton#updateCapsule:focus {{ border-color: {accent}; }}
QStatusBar QPushButton#statusBranchBtn:pressed, QStatusBar QPushButton#updateCapsule:pressed {{
    background: {accent_press}; color: {text_on_accent};
}}

/* --- 按钮层级 --- */
QPushButton {{ {font_body} background: {panel_alt}; border: 1px solid {border}; border-radius: 6px; padding: 6px 16px; }}
QPushButton:hover {{ background: {panel}; border-color: {accent}; }}
QPushButton:focus {{ border-color: {accent}; }}
QPushButton:pressed {{ background: {accent_press}; color: {text_on_accent}; }}
QPushButton:disabled {{ color: {disabled_text}; background: {panel_alt}; border-color: {border}; }}

QPushButton[btnRole="primary"] {{ background: {accent}; color: {text_on_accent}; border: 1px solid {accent}; font-weight: 600; }}
QPushButton[btnRole="primary"]:hover {{ background: {accent_hover}; border-color: {accent_hover}; }}
QPushButton[btnRole="primary"]:pressed {{ background: {accent_press}; }}
QPushButton[btnRole="primary"]:disabled {{ background: {disabled_text}; color: {text_on_accent}; border-color: {disabled_text}; }}

QPushButton[btnRole="secondary"] {{ padding: 4px 12px; }}
QPushButton[btnRole="compact"] {{ padding: 3px 9px; {font_small} }}

/* 菜单工具按钮使用同一主题底色，避免深色主题继承浅色原生背景。 */
QToolButton {{ {font_body} color: {text}; background: {panel_alt}; border: 1px solid {border}; border-radius: 4px; padding: 2px 4px; }}
QToolButton:hover, QToolButton:focus {{ background: {panel}; border-color: {accent}; }}
QToolButton:pressed, QToolButton:checked {{ background: {accent_press}; color: {text_on_accent}; }}
QToolButton:disabled {{ color: {disabled_text}; background: {panel_alt}; border-color: {border}; }}

/* --- 输入控件 --- */
QLineEdit, QPlainTextEdit, QTextEdit {{ {font_body} background: {input_bg}; border: 1px solid {border}; border-radius: 4px; padding: 3px 6px; selection-background-color: {accent}; selection-color: {text_on_accent}; }}
QSpinBox {{ {font_body} background: {input_bg}; color: {text}; border: 1px solid {border}; border-radius: 4px; padding: 2px 4px; min-height: 20px; selection-background-color: {accent}; selection-color: {text_on_accent}; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus {{ border-color: {accent}; }}
QLineEdit:disabled, QPlainTextEdit:disabled, QTextEdit:disabled, QSpinBox:disabled {{ color: {disabled_text}; background: {panel_alt}; }}
QLineEdit[hasError="true"], QPlainTextEdit[hasError="true"], QTextEdit[hasError="true"], QComboBox[hasError="true"], QSpinBox[hasError="true"] {{ border: 1px solid {failure}; }}
QComboBox {{ {font_body} background: {input_bg}; border: 1px solid {border}; border-radius: 4px; padding: 3px 8px; }}
QComboBox:focus {{ border-color: {accent}; }}
QComboBox QAbstractItemView {{ background: {panel}; border: 1px solid {border}; selection-background-color: {selection_bg}; selection-color: {selection_fg}; }}
QCheckBox, QRadioButton {{ {font_body} background: transparent; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 14px; height: 14px; }}

/* --- 树 / 列表 / 表格 --- */
QTreeView, QListView, QTreeWidget, QTableWidget, QTableView {{ {font_body} background: {panel}; alternate-background-color: {panel_alt}; border: 1px solid {border}; }}
QTreeView::item, QListView::item, QTreeWidget::item {{ padding: 2px 4px; }}
QTreeView::item:hover, QListView::item:hover, QTreeWidget::item:hover {{ background: {selection_bg}; }}
QTreeView::item:selected, QListView::item:selected, QTreeWidget::item:selected, QTableView::item:selected {{ background: {selection_bg}; color: {selection_fg}; }}
QHeaderView::section {{ {font_small} background: {panel_alt}; color: {text_muted}; border: none; border-right: 1px solid {border}; border-bottom: 1px solid {border}; padding: 3px 6px; }}
QHeaderView, QTableCornerButton::section {{ background: {panel_alt}; border: none; }}
QScrollArea#authoringScroll, QWidget#authoringScrollViewport, QWidget#authoringScrollContent {{ background: {panel}; border: none; }}

/* --- 步骤清单（右侧 Dock） --- */
QListWidget#stepList {{ background: {panel}; border: 1px solid {border}; }}
QListWidget#stepList::item {{ {font_body} padding: 5px 8px; border-bottom: 1px solid {panel_alt}; }}
QListWidget#stepList::item[stepRunning="true"] {{ background: {running_hl}; border-left: 3px solid {accent}; }}

/* --- 日志 / 结果卡片 --- */
QPlainTextEdit#logView {{ font-family: "{mono}"; font-size: {font_small_pt}pt; background: {input_bg}; }}
QFrame[cardClass="result"] {{ background: {panel}; border: 1px solid {border}; border-radius: 6px; }}
QFrame[cardClass="resultSuccess"] {{ background: {panel}; border: 1px solid {success}; border-radius: 6px; }}
QFrame[cardClass="resultFailure"] {{ background: {panel}; border: 1px solid {failure}; border-radius: 6px; }}
QFrame[cardClass="resultWarning"] {{ background: {panel}; border: 1px solid {warning}; border-radius: 6px; }}

/* --- 编辑器操作栏 --- */
QWidget#editorToolbar {{ background: {panel}; border-bottom: 1px solid {border}; border-radius: 4px; }}
QWidget#editorToolbar QPushButton {{ padding: 2px 7px; font-size: {font_small_pt}pt; }}

/* --- 标签页 / Dock --- */
QTabWidget::pane {{ border: 1px solid {border}; border-radius: 4px; top: -1px; }}
QTabBar::tab {{ {font_body} background: {panel_alt}; border: 1px solid {border}; padding: 4px 12px; margin-right: 2px; border-top-left-radius: 4px; border-top-right-radius: 4px; }}
QTabBar::tab:selected {{ background: {panel}; color: {text}; border-bottom-color: {panel}; font-weight: 500; }}
QTabBar::tab:hover:!selected {{ background: {panel}; }}
QTabBar::close-button {{ margin: 2px; border-radius: 3px; }}
QTabBar::close-button:hover {{ background: {selection_bg}; }}
QDockWidget {{ {font_body} titlebar-close-icon: none; }}
QDockWidget::title {{ background: {panel_alt}; border-bottom: 1px solid {border}; padding: 4px 8px; font-weight: 600; }}
QDockWidget::close-button, QDockWidget::float-button {{ background: transparent; border: none; padding: 2px; }}
QDockWidget::close-button:hover, QDockWidget::float-button:hover {{ background: {selection_bg}; border-radius: 3px; }}

/* --- 进度条 --- */
QProgressBar {{ {font_small} background: {panel_alt}; border: 1px solid {border}; border-radius: 4px; text-align: center; color: {text}; }}
QProgressBar::chunk {{ background: {accent}; border-radius: 3px; }}

/* --- 滚动条 --- */
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {border}; border-radius: 5px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: {text_muted}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical, QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; height: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {border}; border-radius: 5px; min-width: 24px; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal, QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: none; width: 0; }}

/* --- 分割条 / 提示 --- */
QSplitter::handle {{ background: {border}; }}
QToolTip {{ {font_body} background: {panel}; color: {text}; border: 1px solid {border}; padding: 4px 6px; }}

/* --- 命名标题/语义标签（字体层级 + 辅助色） --- */
QLabel#welcomeTitle {{ {title} color: {text}; }}
QLabel#barTitle, QLabel#dockTitle, QLabel#sectionTitle {{ {font_heading} color: {text}; }}
QPushButton#barTitle {{ {font_heading} color: {text}; background: transparent; border: none; }}
QLabel#resultTitle, QLabel#recentTitle {{ {font_heading} color: {text}; }}
QLabel#statusMuted, QLabel#techDetail {{ {font_small} color: {text_muted}; }}
QLabel#statusWarning {{ {font_small} color: {warning}; }}
QLabel#exportErrorLabel {{ {font_body_bold} color: {failure}; }}
QLabel#resultLocations {{ font-family: "{mono}"; font-size: {font_small_pt}pt; color: {text}; }}
QLabel[strong="true"] {{ font-weight: 600; }}

/* --- 首页任务页（项目 + 工具双栏） --- */
/* 页面自绘 window 底色：裸 QWidget 顶层不画 QSS 背景（embedded/截图态也正确）。 */
QWidget#homeRoot, QWidget#homeContent, QScrollArea#homeScrollArea {{ background: {window}; border: none; }}
QLabel#homeSubtitle {{ {font_body} color: {text_muted}; }}
QLabel#homeSubheading {{ {font_body_bold} color: {text}; }}
QLabel#homeMuted {{ {font_small} color: {text_muted}; }}
QLabel#homeAccent {{ {font_small} color: {accent}; }}
QLabel[pill="true"] {{ {font_small} background: {panel_alt}; border: 1px solid {border}; border-radius: 6px; padding: 3px 8px; color: {text}; }}
QLabel[pill="true"]:hover {{ border-color: {accent}; color: {accent}; }}
QLabel[pill="true"][pillTone="muted"] {{ color: {text_muted}; }}
QLabel[pill="true"][pillTone="accent"] {{ color: {accent}; border-color: {accent}; background: {accent_soft}; font-weight: bold; }}
QLabel[pill="true"][pillTone="success"] {{ color: {success}; border-color: {success}; background: {success_soft}; font-weight: bold; }}
QLabel[pill="true"][pillTone="warning"] {{ color: {warning}; border-color: {warning}; background: {warning_soft}; font-weight: bold; }}
QLabel[pill="true"][pillTone="failure"] {{ color: {failure}; border-color: {failure}; background: {failure_soft}; font-weight: bold; }}
QFrame[card="true"]:focus {{ border-color: {accent}; outline: none; }}
QLabel[pill="true"]:focus {{ border-color: {accent}; color: {accent}; outline: none; }}

QLabel#defaultPathLabel {{ background: {panel_alt}; border: 1px solid {border}; border-radius: 4px; padding: 6px 10px; color: {text}; }}

QDialog#searchablePickerPopup {{ background: {panel}; border: 1px solid {border}; border-radius: 10px; }}
QDialog#searchablePickerPopup QLineEdit#pickerSearchInput {{ padding: 6px 10px; border-radius: 6px; }}
QDialog#searchablePickerPopup QListView {{ background: transparent; border: none; outline: 0; }}
QDialog#searchablePickerPopup QPushButton {{ border-radius: 6px; padding: 4px 10px; }}
QDialog#searchablePickerPopup QPushButton:checked {{ background: {accent_soft}; color: {accent}; border: 1px solid {accent}; font-weight: 600; }}
QLabel[textRole="muted"] {{ color: {text_muted}; }}

/* --- 预览顶部模式栏 --- */
QFrame#previewBannerFrame {{ background: {panel_alt}; border-bottom: 1px solid {border}; padding: 2px 6px; }}
QLabel#previewModeLabel {{ font-weight: 600; color: {text}; font-size: 9pt; }}
QLabel#previewStatusLabel {{ font-size: 9pt; color: {failure}; }}
QPushButton#previewModeBtn {{ font-size: 9pt; padding: 1px 8px; border: 1px solid {border}; border-radius: 3px; background: {panel}; color: {text}; }}
QPushButton#previewModeBtn:hover {{ background: {panel_alt}; border-color: {accent}; }}
QPushButton#previewDiagBtn {{ font-size: 9pt; padding: 1px 8px; border: 1px solid {border}; border-radius: 3px; background: {panel}; color: {warning}; }}
QPushButton#previewDiagBtn:hover {{ background: {panel_alt}; border-color: {warning}; }}
QPushButton#previewRetryBtn {{ font-size: 9pt; padding: 1px 8px; border: 1px solid {border}; border-radius: 3px; background: {panel}; color: {success}; }}
QPushButton#previewRetryBtn:hover {{ background: {panel_alt}; border-color: {success}; }}
QFrame[pipelineStep="true"] {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 2px 4px;
}}
QFrame[pipelineStep="true"]:hover {{
    background: {panel_alt};
    border-color: {border};
}}
QFrame[pipelineStep="true"]:focus {{
    border-color: {accent};
    outline: none;
}}


/* --- 流程横幅 (Docs-as-Code Pipeline) --- */
QFrame#pipelineBanner {{
    background: {panel};
    border: 1px solid {border};
    border-radius: 8px;
    padding: 6px 12px;
}}
QLabel#pipelineStepNum {{
    font-size: 8.5pt;
    font-weight: bold;
    color: {accent};
    background: {accent_soft};
    border-radius: 9px;
    padding: 1px 7px;
}}
QLabel#pipelineStepTitle {{
    font-size: 9pt;
    font-weight: 600;
    color: {text};
}}
QLabel#pipelineStepDesc {{
    font-size: 8.5pt;
    color: {text_muted};
}}
QLabel#pipelineArrow {{
    color: {text_muted};
    font-size: 10pt;
    font-weight: bold;
    padding: 0 4px;
}}
QPushButton#pipelineCmdBtn {{
    background: {panel_alt};
    border: 1px solid {border};
    border-radius: 11px;
    padding: 2px 10px;
    font-size: 8.5pt;
    color: {text};
}}
QPushButton#pipelineCmdBtn:hover {{
    background: {selection_bg};
    border-color: {accent};
    color: {accent};
}}

/* --- 最近项目操作与搜索 --- */
QLineEdit#recentSearchInput {{
    background: {input_bg};
    border: 1px solid {border};
    border-radius: 5px;
    padding: 3px 8px;
    font-size: 8.5pt;
    color: {text};
}}
QLineEdit#recentSearchInput:focus {{
    border-color: {accent};
}}
QPushButton[recentAction="true"],
QPushButton[recentAction="remove"] {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 2px 4px;
    font-size: 8.5pt;
    color: {text_muted};
}}
QPushButton[recentAction="true"]:hover {{
    background: {panel_alt};
    border-color: {border};
    color: {text};
}}
QPushButton[recentAction="remove"]:hover {{
    background: {panel_alt};
    border-color: {failure};
    color: {failure};
}}
QPushButton[recentAction="true"]:pressed,
QPushButton[recentAction="remove"]:pressed {{
    background: {border};
}}
QPushButton[recentAction="true"]:focus,
QPushButton[recentAction="remove"]:focus {{
    border-color: {accent};
    outline: none;
}}
QFrame#recentEmptyBox {{
    background: {panel};
    border: none;
    border-radius: 8px;
    padding: 14px 18px;
}}
QScrollArea#homeScrollArea {{
    background: transparent;
    border: none;
}}

/* 图标徽标容器 */
QFrame#projectHeader {{
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0.45,stop:0 {brand_mint},stop:0.48 {panel},stop:1 {brand_violet});
    border-radius: 16px;
}}
QLabel#homeBrandIcon {{ font-size: 23pt; font-weight: 700; color: {text}; }}
QLabel#homeProduct {{ font-size: 11pt; color: {text_muted}; }}
QFrame#projectHeader QPushButton {{ background: {panel}; padding: 4px 15px; border-radius: 8px; font-size: 11pt; }}
QFrame#projectHeader QPushButton[btnRole="primary"] {{ background: #5745d9; border-color: #5745d9; }}
QFrame#projectHeader QPushButton[btnRole="primary"]:hover {{ background: #4631bf; }}
QComboBox#recentTypeFilter::drop-down {{ border: none; width: 22px; }}
QComboBox#recentTypeFilter, QLineEdit#recentSearchInput {{ padding: 5px 9px; font-size: 9pt; border-radius: 6px; }}
QPushButton#projectMore, QPushButton#treeMenu,
QPushButton#comparisonInfo, QPushButton#historyLink {{ background: transparent; border: none; color: {text_muted}; }}
QPushButton#projectMore {{ padding: 0; min-width: 32px; font-size: 14pt; }}
QPushButton#homeTools::menu-indicator, QPushButton#projectMore::menu-indicator, QPushButton#treeMenu::menu-indicator {{ image: none; width: 0; }}
QFrame#projectHeader QPushButton#homeTools:hover, QPushButton#projectMore:hover, QPushButton#treeMenu:hover,
QPushButton#comparisonInfo:hover, QPushButton#historyLink:hover {{ background: {accent_soft}; color: {text}; }}
QLabel#projectName {{ font-weight: 600; font-size: 11pt; }}
QLabel#convertCardIcon {{ font-size: 18pt; font-weight: bold; background: {brand_violet}; color: {brand_ink}; border-radius: 10px; }}
QLabel#pdfCardIcon {{ font-size: 11pt; font-weight: bold; background: {pdf_icon_bg}; color: {pdf_icon_fg}; border-radius: 10px; }}
QPushButton#homeToolAction {{ background: {brand_violet}; color: {brand_ink}; border: 1px solid transparent; font-weight: 600; padding: 6px 10px; }}
QPushButton#homeToolAction:hover, QPushButton#homeToolAction:focus {{ border-color: {brand_ink}; }}
QFrame#convertCard QLabel[pill="true"], QFrame#pdfCard QLabel[pill="true"] {{ font-size: 10pt; padding: 6px 4px; background: {window}; border-color: {window}; }}
QFrame#convertCard QLabel[pill="true"]:hover, QFrame#pdfCard QLabel[pill="true"]:hover,
QFrame#convertCard QLabel[pill="true"]:focus, QFrame#pdfCard QLabel[pill="true"]:focus {{ background: {brand_violet}; color: {brand_ink}; border-color: {brand_ink}; }}
QLabel#recentFileIcon {{ font-weight: 600; background: {accent_soft}; color: {accent}; border-radius: 9px; }}
QLabel#recentFileIcon[docType="requirement"] {{ background: {success_soft}; color: {success}; }}
QLabel#recentFileIcon[docType="design"] {{ background: {warning_soft}; color: {warning}; }}

QFrame#convertCard, QFrame#pdfCard {{ border: 1px solid {border}; background: {panel}; border-radius: 12px; }}
QFrame#convertCard:hover, QFrame#pdfCard:hover, QFrame#convertCard:focus, QFrame#pdfCard:focus {{ border-color: {brand_ink}; }}
QFrame#convertCard[dragOver="true"] {{ border: 2px dashed {accent}; background: {accent_soft}; }}
/* 文档互转工作区与渐进式披露控件（兼容浅色/深色双主题） */
QFrame#dropZone {{ background: {panel}; border: 1.5px dashed {border}; border-radius: 10px; }}
QFrame#dropZone:hover {{ border-color: {accent}; background: {panel_alt}; }}
QFrame#dropZone[dragOver="true"] {{ border: 2px dashed {accent}; background: {accent_soft}; }}
QFrame#dropZone QLabel {{ background: transparent; }}
QLabel#dropSecurityBadge {{ color: {success}; margin-top: 2px; }}
QFrame#convertSummaryBar {{ background: {panel_alt}; border: 1px solid {border}; border-radius: 6px; padding: 3px 8px; }}
QFrame#convertFeedbackBanner {{ background: {accent_soft}; border: 1px solid {accent}; border-radius: 6px; padding: 3px 8px; }}
QFrame#convertCollapsiblePanel {{ background: {panel}; border: 1px solid {border}; border-radius: 6px; }}
QTableWidget#convertFileTable {{ background: {panel}; alternate-background-color: {panel_alt}; gridline-color: {border}; border: 1px solid {border}; border-radius: 6px; outline: none; }}
QToolButton#convertSectionToggle {{ background: {panel_alt}; color: {text}; border: 1px solid {border}; border-radius: 5px; padding: 4px 10px; font-weight: 600; text-align: left; }}
QToolButton#convertSectionToggle:hover {{ background: {panel}; border-color: {accent}; color: {text}; }}
QToolButton#convertSectionToggle:checked {{ background: {accent_soft}; border-color: {accent}; color: {accent}; }}
QToolButton#convertSectionToggle:checked:hover {{ background: {accent_soft}; border-color: {accent_hover}; color: {accent_hover}; }}
QPushButton[filterPill="true"] {{ padding: 2px 10px; border-radius: 10px; font-size: {font_small_pt}pt; border: 1px solid {border}; background: {panel}; color: {text_muted}; }}
QPushButton[filterPill="true"]:checked {{ background: {accent_soft}; border-color: {accent}; color: {accent}; font-weight: 600; }}
QLabel[formatChip="true"] {{ background: {panel_alt}; border: 1px solid {border}; border-radius: 4px; padding: 2px 7px; font-size: {font_small_pt}pt; color: {text_muted}; }}
/* 首页左侧「项目出稿」拖放区：拖入即走导入建项路由，与互转卡视觉区分 */
QFrame#intakeDropCard {{ border: none; background: transparent; border-radius: 10px; }}
QFrame#intakeDropCard[dragOver="true"] {{ border: 2px dashed {accent}; background: {accent_soft}; }}
QFrame#recentCard {{ border: 1px solid {panel}; background: {panel}; border-radius: 10px; }}
QFrame#recentCard:hover, QFrame#recentCard:focus {{ border-color: {accent}; }}

QWidget#reviewBar {{ background: {panel}; border-bottom: 1px solid {border}; }}
QWidget#reviewBar > QPushButton, QToolButton#barMoreBtn, QToolButton#barQuickExportMenu {{
    min-height: 24px; padding: 4px 9px; background: {panel}; border: 1px solid {border}; border-radius: 7px;
}}
QWidget#reviewBar QPushButton#barTitle {{ text-align: left; padding-left: 4px; border-color: transparent; font-weight: 600; }}
QWidget#reviewBar > QPushButton:hover:enabled, QToolButton#barMoreBtn:hover, QToolButton#barQuickExportMenu:hover {{ background: {panel_alt}; border-color: {brand_ink}; }}
QWidget#reviewBar > QPushButton:focus, QToolButton#barMoreBtn:focus, QToolButton#barQuickExportMenu:focus {{ border-color: {brand_ink}; }}
QWidget#reviewBar QPushButton#barNextChange:enabled {{ background: {brand_violet}; color: {brand_ink}; font-weight: 600; border-color: {brand_violet}; }}
QWidget#reviewBar QPushButton#barNextChange:hover:enabled {{ border-color: {brand_ink}; }}
QWidget#reviewBar QPushButton#barLanReviewBtn {{ background: #5745d9; color: white; border-color: #5745d9; font-weight: 600; padding: 4px 13px; }}
QWidget#reviewBar QPushButton#barLanReviewBtn:hover {{ background: #4631bf; }}
QWidget#reviewBar QPushButton#barLanReviewBtn:focus {{ border-color: {text}; }}
QWidget#reviewBar QPushButton#barQuickExportBtn {{ border-top-right-radius: 0; border-bottom-right-radius: 0; }}
QToolButton#barQuickExportMenu {{ padding: 4px 3px; border-top-left-radius: 0; border-bottom-left-radius: 0; border-left: none; }}
QToolButton#barMoreBtn {{ padding: 4px 6px; font-weight: 600; }}
QWidget#reviewBar > QPushButton:pressed, QToolButton#barMoreBtn:pressed, QToolButton#barQuickExportMenu:pressed {{ background: {brand_violet}; color: {brand_ink}; }}
QWidget#reviewBar > QPushButton:disabled {{ color: {disabled_text}; background: {window}; }}
QFrame#readingViews {{ background: {panel_alt}; border-radius: 8px; }}
QFrame#readingViews QPushButton {{ background: transparent; border: none; color: {text_muted}; padding: 3px 11px; }}
QFrame#readingViews QPushButton:checked, QFrame#readingViews QPushButton:checked:hover {{ background: {panel}; color: {text}; font-weight: 600; }}
QLabel#changePosition {{ color: {text_muted}; }}
QTreeView#readerTree {{ border: none; background: transparent; outline: none; }}
QTreeView#readerTree::item {{ padding: 6px 2px; border-radius: 5px; }}
QTreeView#readerTree::item:hover:!selected {{ background: {panel}; color: {text}; }}
QTreeView#readerTree::item:selected {{ background: {selection_bg}; color: {selection_fg}; }}
QDockWidget#chapterTreeDock::title {{ {font_heading} background: {window}; padding: 9px 12px; border: none; }}
QPushButton#treeMenu {{ padding: 4px; min-width: 24px; font-size: 13pt; }}
QTextBrowser#deletedChapter {{ background: {panel}; border: none; padding: 24px 36px; font-size: 12pt; }}
QLineEdit#chapterSearch {{ border-radius: 7px; padding: 6px 9px; }}
QLineEdit#chapterSearch:focus {{ border-color: {accent}; }}
QPushButton#clearMarkers, QPushButton#chapterFilter {{ {font_small} background: transparent; color: {text_muted}; border: 1px solid transparent; padding: 3px 7px; }}
QPushButton#clearMarkers:hover, QPushButton#clearMarkers:focus,
QPushButton#chapterFilter:hover, QPushButton#chapterFilter:focus {{ background: {panel}; border-color: {border}; }}
QPushButton#chapterFilter:checked {{ background: {accent_soft}; color: {text}; border-color: {accent}; }}
QPlainTextEdit#sourceView {{ border: none; background: {panel}; font-family: "{mono}", "Microsoft YaHei UI"; font-size: 12pt; padding: 12px; }}

/* --- 语义色标签 --- */
{tone_rules}
""".format(
        font_body=_font_rule(FONT_BODY),
        font_small=_font_rule(FONT_SMALL),
        font_small_pt=FONT_SMALL,
        font_body_bold=_font_rule(FONT_BODY, bold=True),
        font_heading=_font_rule(FONT_HEADING, bold=True),
        title=_font_rule(FONT_TITLE, bold=True),
        accent_soft=c["accent_soft"],
        mono=FONT_FAMILY_MONO,
        tone_rules=tone_qss,
        window=c["window"],
        panel=c["panel"],
        brand_mint="#1c383b" if dark else "#dcf8f4",
        brand_violet="#332c50" if dark else "#eae6ff",
        brand_ink="#c8bcff" if dark else "#4936c4",
        panel_alt=c["panel_alt"],
        border=c["border"],
        text=c["text"],
        text_muted=c["text_muted"],
        text_on_accent=c["text_on_accent"],
        accent=c["accent"],
        accent_hover=c["accent_hover"],
        accent_press=c["accent_press"],
        selection_bg=c["selection_bg"],
        selection_fg=c["selection_fg"],
        input_bg=c["input_bg"],
        disabled_text=c["disabled_text"],
        running_hl=running_hl,
        pdf_icon_bg=c["pdf_icon_bg"],
        pdf_icon_fg=c["pdf_icon_fg"],
        success_soft=c["success_soft"],
        warning_soft=c["warning_soft"],
        failure_soft=c["failure_soft"],
        success=sem["success"],
        failure=sem["failure"],
        warning=sem["warning"],
    )


class _ThemeEvents(QObject):
    changed = Signal(bool)


def theme_events(app) -> _ThemeEvents:
    events = getattr(app, "_doc_tool_theme_events", None)
    if events is None:
        events = _ThemeEvents(app)
        app._doc_tool_theme_events = events
    return events


def apply_theme(app, dark: bool = False) -> None:
    """Apply both widget styles and the colors used by custom item delegates."""
    tokens = _DARK if dark else _LIGHT
    palette = QPalette(app.palette())
    for role, token in (
        (QPalette.ColorRole.Window, "window"),
        (QPalette.ColorRole.WindowText, "text"),
        (QPalette.ColorRole.Base, "panel"),
        (QPalette.ColorRole.AlternateBase, "panel_alt"),
        (QPalette.ColorRole.Text, "text"),
        (QPalette.ColorRole.Button, "panel"),
        (QPalette.ColorRole.ButtonText, "text"),
        (QPalette.ColorRole.PlaceholderText, "text_muted"),
        (QPalette.ColorRole.Highlight, "selection_bg"),
        (QPalette.ColorRole.HighlightedText, "selection_fg"),
    ):
        palette.setColor(role, QColor(tokens[token]))
    app.setPalette(palette)
    app.setStyleSheet(build_qss(dark))
    app.setProperty("docToolDarkTheme", dark)
    theme_events(app).changed.emit(dark)


def is_dark_theme(app) -> bool:
    """Return the application's active workbench theme."""
    return bool(app.property("docToolDarkTheme")) if app is not None else False


def semantic_colors(app=None) -> dict:
    """返回当前活动主题对应的语义色板。"""
    if app is None:
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
        except Exception:
            app = None
    return SEMANTIC_COLORS_DARK if is_dark_theme(app) else SEMANTIC_COLORS


def theme_tokens(app=None) -> dict:
    """返回当前活动主题的界面色板。"""
    if app is None:
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
        except Exception:
            app = None
    return _DARK if is_dark_theme(app) else _LIGHT


def toggle_theme(app) -> bool:
    """切换浅色/深色主题，返回切换后的深色状态。"""
    target_dark = not is_dark_theme(app)
    apply_theme(app, dark=target_dark)
    return target_dark


def setup_high_dpi() -> None:
    """高 DPI 由 Qt 原生处理；保留为空操作以兼容旧调用与测试。"""
    return None


def set_window_icon(window) -> bool:
    """为 QWindow 设置应用图标。

    开发态从 ``doc_tool/resources/app.ico`` 读取，打包态从 PyInstaller
    资源目录读取。图标缺失时静默跳过（不阻断启动）。

    返回 True 表示图标已应用，False 表示图标不可用。
    """
    icon = resource_path("app.ico")
    if not os.path.isfile(icon):
        return False
    try:
        from PySide6.QtGui import QIcon

        window.setWindowIcon(QIcon(icon))
        return True
    except Exception:
        return False
