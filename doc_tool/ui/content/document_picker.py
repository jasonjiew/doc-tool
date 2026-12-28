"""Personal document selection across workspace members and independent projects."""

from dataclasses import dataclass
import json
import os
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QPushButton

from doc_tool.application.content.writer import atomic_write
from doc_tool.application.project_service import (
    _config_dir, discover_project_dirs, is_project_dir,
    load_recent_projects, remove_recent_project,
)
from doc_tool.application.workspace import load_workspace
from doc_tool.domain.errors import DocToolError
from doc_tool.domain.manifest import ProjectManifest
from doc_tool.ui.content.searchable_picker import PickerEntry, SearchablePickerPopup
from doc_tool.ui.operation_loading_overlay import AsyncOperationWorker


@dataclass(frozen=True)
class DocumentChoice:
    path: str
    title: str
    number: str = ""
    group: str = ""
    available: bool = True
    favorite_root: str = ""


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _favorite_paths() -> list[str]:
    try:
        values = json.loads((_config_dir() / "document-picker.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in values if isinstance(item, str) and item] if isinstance(values, list) else []


def _save_favorites(paths) -> None:
    by_key = {_key(path): path for path in paths}
    atomic_write(_config_dir() / "document-picker.json", json.dumps(list(by_key.values()), ensure_ascii=False))


def _scan_documents(favorites) -> list[DocumentChoice]:
    choices = {}
    for favorite in favorites:
        try:
            root = Path(favorite).resolve()
            if (root / "workspace.yml").is_file():
                members = load_workspace(root).members
                projects = [root / member.relative_path for member in members]
            else:
                projects = discover_project_dirs(root)
        except (OSError, ValueError, DocToolError):
            projects = []
        found = False
        for directory in projects:
            try:
                path = str(directory.resolve())
                manifest = ProjectManifest.load(Path(path))
            except (OSError, ValueError, DocToolError):
                continue
            found = True
            choices[_key(path)] = DocumentChoice(
                path, manifest.documentName or directory.name, manifest.documentNo, "常用", favorite_root=favorite,
            )
        if not found:
            choices[_key(favorite)] = DocumentChoice(
                favorite, Path(favorite).name or favorite, group="常用", available=False, favorite_root=favorite,
            )
    for entry in load_recent_projects(include_unavailable=True):
        if not entry.path:
            continue
        try:
            resolved = str(Path(entry.path).resolve())
            available = is_project_dir(Path(resolved))
        except (OSError, ValueError):
            resolved, available = entry.path, False
        choices.setdefault(
            _key(resolved), DocumentChoice(
                resolved, entry.document_name or entry.name, entry.document_no, "最近", available,
            ),
        )
    return list(choices.values())


class DocumentPicker(SearchablePickerPopup):
    open_requested = Signal(str, bool)

    def __init__(self, parent, opened):
        super().__init__(parent, placeholder="搜索文档名称、编号或路径…")
        self._opened = opened
        self._generation = 0
        self._scanned = []
        self._favorites = _favorite_paths()
        self._add_directory = QPushButton("添加常用目录…", self)
        self._add_directory.clicked.connect(self._pick_directory)
        self.footer.addWidget(self._add_directory)
        self.footer.addStretch(1)
        self.entry_selected.connect(self._select_document)
        self.entry_action.connect(self._row_action)
        self._render()

    def show_anchored(self, anchor=None):
        super().show_anchored(anchor)
        self._refresh()

    def _render(self):
        choices = {_key(choice.path): choice for choice in self._scanned}
        opened = {_key(choice.path): choice for choice in self._opened}
        choices = opened | {key: choice for key, choice in choices.items() if key not in opened}
        self.set_entries([
            PickerEntry(
                key, choice.title, choice.path, choice.group,
                "" if choice.available else "位置不可用",
                "新窗口" if choice.available else "⋯", choice.number, choice,
            )
            for key, choice in choices.items()
        ])

    def _refresh(self):
        self._generation += 1
        generation = self._generation
        favorites = tuple(self._favorites)
        self.set_loading(True, "正在查找文档…")
        app = QApplication.instance()
        worker = AsyncOperationWorker(_scan_documents, favorites, parent=None)
        worker.sig_finished.connect(
            lambda choices: self._receive(generation, choices),
            Qt.ConnectionType.QueuedConnection,
        )
        worker.sig_error.connect(
            lambda failure: self._receive(generation, None, str(failure)),
            Qt.ConnectionType.QueuedConnection,
        )
        if app is not None:
            app.aboutToQuit.connect(worker.wait)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _receive(self, generation, choices, error=""):
        if self._generation != generation:
            return
        self.set_loading(False, error)
        if choices is not None:
            self._scanned = choices
            self._render()

    def hideEvent(self, event):
        # The worker can finish after the popup has closed.
        self._generation += 1
        super().hideEvent(event)

    def _select_document(self, entry):
        if entry.payload.available:
            self.hide()
            self.open_requested.emit(entry.payload.path, False)
            self.accept()

    def _row_action(self, entry, position):
        choice = entry.payload
        if choice.available:
            self.hide()
            self.open_requested.emit(choice.path, True)
            self.accept()
            return
        menu = QMenu(self)
        menu.addAction("重新定位…", lambda: self._pick_directory(choice))
        menu.addAction("从个人记录移除", lambda: self._remove(choice))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(position)

    def _pick_directory(self, old=None):
        self.hide()
        path = QFileDialog.getExistingDirectory(self.parentWidget(), "选择常用文档目录")
        if path:
            try:
                favorites = list(self._favorites)
                if old and old.favorite_root:
                    favorites = [item for item in favorites if item != old.favorite_root]
                favorites.append(path)
                _save_favorites(favorites)
                if old and not old.favorite_root:
                    remove_recent_project(old.path)
                self._favorites = _favorite_paths()
            except OSError as exc:
                self.set_loading(False, str(exc))
        self.show_anchored(self._anchor)

    def _remove(self, choice):
        try:
            if choice.favorite_root:
                self._favorites = [item for item in self._favorites if item != choice.favorite_root]
                _save_favorites(self._favorites)
            else:
                remove_recent_project(choice.path)
        except OSError as exc:
            self.set_loading(False, str(exc))
            return
        self._refresh()
