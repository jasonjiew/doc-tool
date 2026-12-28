"""Searchable model/view picker for workbench navigation."""

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QModelIndex, QPoint, QSize, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit,
    QListView, QProgressBar, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget,
)


@dataclass(frozen=True)
class PickerEntry:
    key: str
    title: str
    subtitle: str = ""
    group: str = ""
    badge: str = ""
    action: str = ""
    search_text: str = ""
    payload: object = None


ENTRY_ROLE = Qt.ItemDataRole.UserRole + 1


class _PickerFilter(QSortFilterProxyModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.query = ""

    def set_query(self, query):
        self.query = query.strip().casefold()
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        entry = self.sourceModel().index(row, 0, parent).data(ENTRY_ROLE)
        return entry is not None and self.query in " ".join((
            entry.title, entry.subtitle, entry.search_text,
        )).casefold()


class _PickerDelegate(QStyledItemDelegate):
    @staticmethod
    def _has_heading(index, entry):
        if not entry.group:
            return False
        previous = index.siblingAtRow(index.row() - 1).data(ENTRY_ROLE)
        return previous is None or previous.group != entry.group

    @staticmethod
    def _heading_height(metrics):
        return metrics.height() + 4

    def sizeHint(self, option, index):
        entry = index.data(ENTRY_ROLE)
        metrics = option.fontMetrics
        lines = 2 if entry.subtitle else 1
        height = lines * metrics.height() + 12
        if self._has_heading(index, entry):
            height += self._heading_height(metrics)
        return QSize(0, height)

    def action_rect(self, option, index):
        entry = index.data(ENTRY_ROLE)
        rect = option.rect.adjusted(8, 0, -8, 0)
        if self._has_heading(index, entry):
            rect.adjust(0, self._heading_height(option.fontMetrics), 0, 0)
        width = option.fontMetrics.horizontalAdvance(entry.action) + 14
        rect.setLeft(rect.right() - width)
        return rect

    def paint(self, painter, option, index):
        entry = index.data(ENTRY_ROLE)
        if entry is None:
            return
        from PySide6.QtGui import QColor, QFont, QPainter

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        base_font = QFont(option.font)
        painter.setFont(base_font)
        palette = option.palette
        metrics = option.fontMetrics
        rect = option.rect.adjusted(8, 0, -8, 0)

        if self._has_heading(index, entry):
            heading_height = self._heading_height(metrics)
            hdr_font = QFont(base_font)
            if hdr_font.pointSize() > 8:
                hdr_font.setPointSize(hdr_font.pointSize() - 1)
            hdr_font.setBold(True)
            painter.setFont(hdr_font)
            painter.setPen(palette.placeholderText().color())
            painter.drawText(rect.left() + 2, rect.top() + metrics.ascent() + 1, entry.group)
            painter.setFont(base_font)
            rect.adjust(0, heading_height, 0, 0)

        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            bg_rect = rect.adjusted(-4, 2, 4, -2)
            fill_color = palette.highlight().color() if selected else palette.alternateBase().color()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill_color)
            painter.drawRoundedRect(bg_rect, 6, 6)

        foreground = palette.highlightedText() if selected else palette.text()
        if entry.action:
            action = self.action_rect(option, index)
            painter.setPen(foreground.color())
            painter.drawText(action, Qt.AlignmentFlag.AlignCenter, entry.action)
            rect.setRight(action.left() - 6)

        if entry.badge:
            badge_font = QFont(base_font)
            if badge_font.pointSize() > 8:
                badge_font.setPointSize(badge_font.pointSize() - 1)
            badge_font.setBold("当前" in entry.badge)
            painter.setFont(badge_font)
            b_metrics = painter.fontMetrics()
            badge_w = b_metrics.horizontalAdvance(entry.badge) + 14
            badge_h = min(rect.height() - 6, b_metrics.height() + 4)
            badge_y = rect.top() + (rect.height() - badge_h) // 2
            badge_rect = rect.adjusted(rect.width() - badge_w, 0, 0, 0)
            badge_rect.setTop(badge_y)
            badge_rect.setHeight(badge_h)
            pill_bg = QColor(foreground.color())
            pill_bg.setAlpha(38 if selected else 22)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(pill_bg)
            painter.drawRoundedRect(badge_rect, badge_h / 2.0, badge_h / 2.0)
            painter.setPen(foreground.color())
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, entry.badge)
            painter.setFont(base_font)
            rect.setRight(badge_rect.left() - 8)

        offset = (rect.height() - (2 if entry.subtitle else 1) * metrics.height()) // 2
        top = rect.top() + offset + metrics.ascent()
        if entry.badge and "当前" in entry.badge:
            cur_font = QFont(base_font)
            cur_font.setBold(True)
            painter.setFont(cur_font)
        painter.setPen(foreground.color())
        title = painter.fontMetrics().elidedText(entry.title, Qt.TextElideMode.ElideRight, max(0, rect.width()))
        painter.drawText(rect.left() + 2, top, title)
        painter.setFont(base_font)
        if entry.subtitle:
            sub_font = QFont(base_font)
            if sub_font.pointSize() > 8:
                sub_font.setPointSize(sub_font.pointSize() - 1)
            painter.setFont(sub_font)
            painter.setPen((foreground if selected else palette.placeholderText()).color())
            subtitle = painter.fontMetrics().elidedText(entry.subtitle, Qt.TextElideMode.ElideMiddle, max(0, rect.width()))
            painter.drawText(rect.left() + 2, top + metrics.height(), subtitle)
        painter.restore()


class _PickerList(QListView):
    action_clicked = Signal(object, QPoint)

    def mouseReleaseEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        entry = index.data(ENTRY_ROLE)
        if event.button() == Qt.MouseButton.LeftButton and entry is not None and entry.action:
            option = self.viewOptions() if hasattr(self, "viewOptions") else self._option()
            option.rect = self.visualRect(index)
            if self.itemDelegate().action_rect(option, index).contains(event.position().toPoint()):
                self.action_clicked.emit(entry, event.globalPosition().toPoint())
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def _option(self):
        from PySide6.QtWidgets import QStyleOptionViewItem

        option = QStyleOptionViewItem()
        self.initViewItemOption(option)
        return option


class SearchablePickerPopup(QDialog):
    entry_selected = Signal(object)
    entry_action = Signal(object, QPoint)
    empty_activated = Signal()

    def __init__(self, parent=None, *, placeholder="", empty_text="没有匹配结果"):
        super().__init__(parent, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("searchablePickerPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._anchor = None
        self._previous_focus = None
        self._items = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        self.top_bar = QHBoxLayout()
        self.top_bar.setSpacing(6)
        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("pickerSearchInput")
        self._search_input.setPlaceholderText(placeholder)
        self._search_input.setClearButtonEnabled(True)
        self.top_bar.addWidget(self._search_input, 1)
        layout.addLayout(self.top_bar)
        self._loading = QProgressBar(self)
        self._loading.setRange(0, 0)
        self._loading.setTextVisible(False)
        self._loading.setMaximumHeight(4)
        self._loading.hide()
        layout.addWidget(self._loading)
        self._status = QLabel(self)
        self._status.setWordWrap(True)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.hide()
        layout.addWidget(self._status)

        self._model = QStandardItemModel(self)
        self._proxy = _PickerFilter(self)
        self._proxy.setSourceModel(self._model)
        self._list_widget = _PickerList(self)
        self._list_widget.setModel(self._proxy)
        self._list_widget.setItemDelegate(_PickerDelegate(self._list_widget))
        self._list_widget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_widget.setMouseTracking(True)
        self._list_widget.clicked.connect(self._select)
        self._list_widget.action_clicked.connect(self.entry_action)
        self._list_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list_widget.customContextMenuRequested.connect(self._context_action)
        layout.addWidget(self._list_widget, 1)
        self._empty_label = QLabel(empty_text, self)
        self._empty_label.setTextFormat(Qt.TextFormat.PlainText)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._empty_label)
        self.footer = QHBoxLayout()
        layout.addLayout(self.footer)
        self._search_input.textChanged.connect(self._change_query)

    def set_entries(self, entries):
        selected = self._list_widget.currentIndex().data(ENTRY_ROLE)
        top_index = self._list_widget.indexAt(QPoint(4, 0))
        top_entry = top_index.data(ENTRY_ROLE)
        top_offset = -self._list_widget.visualRect(top_index).top() if top_entry else 0
        scroll_bar = self._list_widget.verticalScrollBar()
        scroll = scroll_bar.value()
        keys = {entry.key for entry in entries}
        for key in self._items.keys() - keys:
            self._model.removeRow(self._items.pop(key).row())
        for row, entry in enumerate(entries):
            item = self._items.get(entry.key)
            if item is None:
                item = QStandardItem()
                item.setEditable(False)
                self._items[entry.key] = item
            if item.data(ENTRY_ROLE) != entry:
                item.setData(entry, ENTRY_ROLE)
                item.setText(entry.title)
                item.setToolTip("\n".join(filter(None, (entry.title, entry.subtitle, entry.badge))))
            source_row = item.row()
            if source_row != row:
                if source_row >= 0:
                    self._model.takeRow(source_row)
                self._model.insertRow(row, item)

        self._update_empty()
        index = self._index_for(selected)
        self._list_widget.setCurrentIndex(index if index.isValid() else self._proxy.index(0, 0))
        top = self._index_for(top_entry)
        if top.isValid():
            self._list_widget.scrollTo(top, QAbstractItemView.ScrollHint.PositionAtTop)
            scroll_bar.setValue(scroll_bar.value() + top_offset)
        else:
            scroll_bar.setValue(scroll)

    def _index_for(self, entry):
        item = self._items.get(entry.key) if entry is not None else None
        return self._proxy.mapFromSource(item.index()) if item is not None else QModelIndex()

    def _change_query(self, query):
        selected = self._list_widget.currentIndex().data(ENTRY_ROLE)
        self._proxy.set_query(query)
        index = self._index_for(selected)
        self._list_widget.setCurrentIndex(index if index.isValid() else self._proxy.index(0, 0))
        self._update_empty()

    def _update_empty(self):
        empty = self._proxy.rowCount() == 0
        self._empty_label.setVisible(empty)
        self._list_widget.setVisible(not empty)

    def set_loading(self, busy, message=""):
        self._loading.setVisible(busy)
        self._status.setText(message)
        self._status.setVisible(bool(message))

    def _select(self, index):
        entry = index.data(ENTRY_ROLE)
        if entry is not None:
            self.entry_selected.emit(entry)

    def _context_action(self, position):
        index = self._list_widget.indexAt(position)
        entry = index.data(ENTRY_ROLE)
        if entry is not None and entry.action:
            self.entry_action.emit(entry, self._list_widget.viewport().mapToGlobal(position))

    def eventFilter(self, watched, event):
        if watched in (self._search_input, self._list_widget) and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            index = self._list_widget.currentIndex()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if not index.isValid():
                    self.empty_activated.emit()
                elif event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    self._context_action(self._list_widget.visualRect(index).bottomRight())
                else:
                    self._select(index)
                return True
            if watched == self._search_input and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                target = index.row() + (1 if key == Qt.Key.Key_Down else -1)
                if 0 <= target < self._proxy.rowCount():
                    self._list_widget.setCurrentIndex(self._proxy.index(target, 0))
                return True
        if self.isVisible() and event.type() == QEvent.Type.MouseButtonPress:
            if isinstance(watched, QWidget) and watched is not self and not self.isAncestorOf(watched):
                self.reject()
        return super().eventFilter(watched, event)

    def show_anchored(self, anchor=None):
        self._anchor = anchor
        self._previous_focus = QApplication.focusWidget()
        screen = (anchor.screen() if anchor is not None else self.screen()).availableGeometry()
        cell = self.fontMetrics().height()
        width = min(cell * 30, screen.width() - 16)
        height = min(cell * 23, screen.height() - 16)
        self.resize(width, height)
        if anchor is not None and anchor.isVisible():
            position = anchor.mapToGlobal(QPoint(0, anchor.height() + 4))
            above = anchor.mapToGlobal(QPoint(0, 0)).y() - height - 4
            if anchor.property("popupAbove"):
                position.setX(position.x() + anchor.width() - width)
                if above >= screen.top() + 8 or position.y() + height > screen.bottom():
                    position.setY(above)
            elif position.y() + height > screen.bottom():
                position.setY(above)
        else:
            position = screen.center() - QPoint(width // 2, height // 2)
        x = max(screen.left() + 8, min(position.x(), screen.right() - width - 7))
        y = max(screen.top() + 8, min(position.y(), screen.bottom() - height - 7))
        self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self._search_input.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        QApplication.instance().installEventFilter(self)

    def hideEvent(self, event):
        QApplication.instance().removeEventFilter(self)
        super().hideEvent(event)
        focus = self._previous_focus or self._anchor
        if focus is not None and focus.isVisible():
            focus.setFocus()
