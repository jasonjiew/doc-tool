# -*- coding: utf-8 -*-
"""局域网网页评审控制弹窗：起停服务、复制链接、同步批注收件箱与停服保护。"""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from doc_tool.application.review.comment_sync import SyncResult
from doc_tool.application.review.lan_server import LanReviewServer


class LanReviewDialog(QDialog):
    """本地局域网临时网页评审控制面板。"""

    def __init__(
        self,
        *,
        get_server: Callable[[], Optional[LanReviewServer]],
        on_start: Callable[[int], LanReviewServer],
        on_stop: Callable[[], None],
        on_sync: Callable[[], Optional[SyncResult]],
        has_drafts: Callable[[], bool] = lambda: False,
        on_refresh_snapshot: Optional[Callable[[], None]] = None,
        on_open_review_panel: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("局域网网页评审")
        self.setMinimumSize(560, 360)
        self._get_server = get_server
        self._on_start = on_start
        self._has_drafts = has_drafts
        self._on_stop = on_stop
        self._on_sync = on_sync
        self._on_refresh_snapshot = on_refresh_snapshot
        self._on_open_review_panel = on_open_review_panel

        self._build_ui()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self.refresh_state)
        self._poll_timer.start()
        self.refresh_state()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        intro = QLabel(
            "启动临时只读网页服务，同事在局域网浏览器打开链接即可阅读 Markdown/Mermaid 并按段落打批注；"
            "新批注会自动实时同步到「评审」面板并在编辑区顶部提醒。",
            self,
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # 状态与时长控制行
        ctrl_row = QHBoxLayout()
        self._status_label = QLabel("状态：未启动", self)
        self._status_label.setStyleSheet("font-weight: 600;")
        ctrl_row.addWidget(self._status_label, 1)

        ctrl_row.addWidget(QLabel("自动停服：", self))
        self._ttl_combo = QComboBox(self)
        self._ttl_combo.addItem("30 分钟", 1800)
        self._ttl_combo.addItem("2 小时（推荐）", 7200)
        self._ttl_combo.addItem("手动停服", 0)
        self._ttl_combo.setCurrentIndex(1)
        ctrl_row.addWidget(self._ttl_combo)

        self._start_btn = QPushButton("开启网页评审", self)
        self._start_btn.setProperty("btnRole", "primary")
        self._start_btn.clicked.connect(self._handle_start)
        ctrl_row.addWidget(self._start_btn)

        self._stop_btn = QPushButton("停止共享", self)
        self._stop_btn.setProperty("btnRole", "secondary")
        self._stop_btn.clicked.connect(self._handle_stop)
        ctrl_row.addWidget(self._stop_btn)
        layout.addLayout(ctrl_row)

        # 链接区
        url_frame = QFrame(self)
        url_frame.setProperty("card", True)
        url_layout = QVBoxLayout(url_frame)
        url_layout.setContentsMargins(10, 8, 10, 8)
        url_layout.setSpacing(6)

        url_row = QHBoxLayout()
        self._url_edit = QLineEdit(self)
        self._url_edit.setReadOnly(True)
        self._url_edit.setPlaceholderText("启动后将生成带一次性随机口令的访问链接")
        url_row.addWidget(self._url_edit, 1)

        self._copy_btn = QPushButton("复制链接", self)
        self._copy_btn.clicked.connect(self._handle_copy)
        url_row.addWidget(self._copy_btn)

        self._refresh_snap_btn = QPushButton("刷新快照", self)
        self._refresh_snap_btn.setToolTip("将当前编辑区的最新内容热更新到网页端（不改变访问链接与口令）")
        self._refresh_snap_btn.clicked.connect(self._handle_refresh_snapshot)
        url_row.addWidget(self._refresh_snap_btn)
        url_layout.addLayout(url_row)

        nic_row = QHBoxLayout()
        self._nic_label = QLabel("切换网卡地址：", self)
        self._nic_combo = QComboBox(self)
        self._nic_combo.currentTextChanged.connect(self._on_nic_changed)
        nic_row.addWidget(self._nic_label)
        nic_row.addWidget(self._nic_combo, 1)
        self._nic_label.setVisible(False)
        self._nic_combo.setVisible(False)
        url_layout.addLayout(nic_row)

        self._meta_label = QLabel("", self)
        self._meta_label.setWordWrap(True)
        url_layout.addWidget(self._meta_label)
        layout.addWidget(url_frame)

        # 批注同步与快捷查看区
        inbox_row = QHBoxLayout()
        self._inbox_label = QLabel("自动实时同步已开启 · 累计 0 条批注", self)
        inbox_row.addWidget(self._inbox_label, 1)

        self._open_panel_btn = QPushButton("打开评审面板", self)
        self._open_panel_btn.setProperty("btnRole", "primary")
        self._open_panel_btn.clicked.connect(self._handle_open_panel)
        self._open_panel_btn.setVisible(self._on_open_review_panel is not None)
        inbox_row.addWidget(self._open_panel_btn)

        self._sync_btn = QPushButton("手动重新同步", self)
        self._sync_btn.setProperty("btnRole", "secondary")
        self._sync_btn.clicked.connect(self._handle_sync)
        inbox_row.addWidget(self._sync_btn)
        layout.addLayout(inbox_row)

        tip = QLabel(
            "提示：仅开放当前快照只读浏览与批注写入，不暴露本地源文件写权限。"
            "若同事因公司防火墙或跨网段无法打开链接，可在网页端点击「导出离线批注 .json」后拖入评审面板导入。",
            self,
        )
        tip.setWordWrap(True)
        tip.setObjectName("statusMuted")
        layout.addWidget(tip)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("关闭窗口", self)
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

    def refresh_state(self) -> None:
        srv = self._get_server()
        running = srv is not None and srv.is_running and srv.session_info is not None
        self._start_btn.setEnabled(not running)
        self._ttl_combo.setEnabled(not running)
        self._stop_btn.setEnabled(running)
        self._copy_btn.setEnabled(running)
        self._refresh_snap_btn.setEnabled(running)

        if running and srv is not None and srv.session_info is not None:
            info = srv.session_info
            unsynced = srv.inbox.unsynced_count()
            total = len(srv.inbox.list_comments())
            self._status_label.setText("状态：● 评审服务运行中")
            cands = list(getattr(info, "candidate_urls", ()) or ())
            if len(cands) > 1:
                self._nic_label.setVisible(True)
                self._nic_combo.setVisible(True)
                cur_items = [self._nic_combo.itemText(i) for i in range(self._nic_combo.count())]
                if cur_items != cands:
                    self._nic_combo.blockSignals(True)
                    self._nic_combo.clear()
                    self._nic_combo.addItems(cands)
                    self._nic_combo.blockSignals(False)
                self._url_edit.setText(self._nic_combo.currentText() or info.url)
            else:
                self._nic_label.setVisible(False)
                self._nic_combo.setVisible(False)
                self._url_edit.setText(info.url)
            lan_hint = "局域网可访问" if info.is_lan else "仅本机回环（未检测到局域网 IP）"
            exp_hint = f"自动停服：{info.expires_at}" if info.expires_at else "手动停服"
            frozen = getattr(srv, "review", None)
            draft_hint = "含未保存内容" if frozen and frozen.drafts else "仅已保存内容"
            self._meta_label.setText(
                f"{draft_hint} · {lan_hint} · 章节 {info.chapter_count}（改动 {info.changed_count}）· {exp_hint}"
            )
            if unsynced > 0:
                self._inbox_label.setText(f"自动同步中：{unsynced} 条待入库（累计 {total} 条）")
            else:
                self._inbox_label.setText(f"自动实时同步已开启 · 累计 {total} 条（已全部入库）")
            self._sync_btn.setEnabled(total > 0)
        else:
            self._status_label.setText("状态：未启动")
            self._url_edit.clear()
            self._nic_label.setVisible(False)
            self._nic_combo.setVisible(False)
            hint = "将包含未保存内容" if self._has_drafts() else "仅含已保存内容"
            self._meta_label.setText(f"开启时冻结当前文档快照 · {hint}")
            self._inbox_label.setText("自动实时同步 · 启动服务后生效")
            self._sync_btn.setEnabled(False)

    def _handle_start(self) -> None:
        ttl = int(self._ttl_combo.currentData() or 0)
        try:
            self._on_start(ttl)
        except Exception as exc:
            QMessageBox.warning(self, "启动失败", str(exc))
        self.refresh_state()

    def _handle_stop(self) -> None:
        self._on_stop()
        self.refresh_state()

    def _handle_refresh_snapshot(self) -> None:
        if self._on_refresh_snapshot is not None:
            try:
                self._on_refresh_snapshot()
            except (OSError, RuntimeError, ValueError) as exc:
                QMessageBox.warning(self, "刷新失败", str(exc))
                return
        else:
            srv = self._get_server()
            if srv is not None and srv.is_running:
                srv.refresh_snapshot()
        self.refresh_state()
        self._status_label.setText("快照已刷新，网页端将在 5 秒内自动更新。")

    def _on_nic_changed(self, url: str) -> None:
        if url:
            self._url_edit.setText(url)

    def _handle_copy(self) -> None:
        url = self._url_edit.text().strip()
        if url:
            QGuiApplication.clipboard().setText(url)
            self._meta_label.setText("已复制访问链接到剪贴板，可直接发给同事在浏览器打开。")

    def _handle_open_panel(self) -> None:
        self.accept()
        if self._on_open_review_panel is not None:
            self._on_open_review_panel()

    def _handle_sync(self) -> None:
        result = self._on_sync()
        self.refresh_state()
        if result is not None:
            QMessageBox.information(
                self,
                "同步完成",
                f"新增入库 {result.imported_count} 条，跳过重复 {result.skipped_count} 条，"
                f"自动重定位行号 {result.relocated_count} 条，需人工核对 {result.stale_count} 条。",
            )

    def closeEvent(self, event) -> None:  # noqa: N802
        self._poll_timer.stop()
        super().closeEvent(event)
