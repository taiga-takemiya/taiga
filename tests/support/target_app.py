"""A small practice window that Hayate operates in the end-to-end checks.

usage: python target_app.py STATE.json [--pos X,Y]

It has an ordinary Japanese form, a pad that records every mouse and key event it receives,
a long list to scroll and three coloured markers. After every change it writes its whole
state to STATE.json, including where each control is on the screen (in physical pixels), so a
check can tell exactly what arrived without reading pixels.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

TITLE = "ハヤテ練習帳 - 顧客メモ"
MARKERS = {"m1": (255, 0, 128), "m2": (0, 200, 255), "m3": (255, 200, 0)}
BUTTONS = {Qt.LeftButton: "left", Qt.RightButton: "right", Qt.MiddleButton: "middle"}
MAX_EVENTS = 300


def modifiers_of(event) -> list[str]:
    mods = event.modifiers()
    names = []
    for flag, name in ((Qt.ControlModifier, "ctrl"), (Qt.ShiftModifier, "shift"), (Qt.AltModifier, "alt"), (Qt.MetaModifier, "meta")):
        if mods & flag:
            names.append(name)
    return names


class Pad(QWidget):
    """Records what it receives: presses, releases, double clicks, wheel steps, drags and keys."""

    def __init__(self, on_change):
        super().__init__()
        self.setObjectName("pad")
        self.setFocusPolicy(Qt.ClickFocus)
        self.setMinimumSize(260, 150)
        self.setContextMenuPolicy(Qt.PreventContextMenu)
        self.events: list[dict] = []
        self.keys: list[dict] = []
        self.on_change = on_change

    def _point(self, event) -> list[int]:
        ratio = self.devicePixelRatioF()
        pos = event.globalPosition()
        return [round(pos.x() * ratio), round(pos.y() * ratio)]

    def _add(self, entry: dict) -> None:
        self.events.append(entry)
        del self.events[:-MAX_EVENTS]
        self.update()
        self.on_change()

    def mousePressEvent(self, event):
        self._add({"type": "press", "button": BUTTONS.get(event.button(), "other"), "at": self._point(event), "mods": modifiers_of(event)})

    def mouseReleaseEvent(self, event):
        self._add({"type": "release", "button": BUTTONS.get(event.button(), "other"), "at": self._point(event), "mods": modifiers_of(event)})

    def mouseDoubleClickEvent(self, event):
        self._add({"type": "double", "button": BUTTONS.get(event.button(), "other"), "at": self._point(event), "mods": modifiers_of(event)})

    def mouseMoveEvent(self, event):  # only delivered while a button is held
        last = self.events[-1] if self.events else None
        if last is not None and last["type"] == "drag":
            last["count"] += 1
            last["at"] = self._point(event)
            self.on_change()
        else:
            self._add({"type": "drag", "count": 1, "at": self._point(event)})

    def wheelEvent(self, event):
        delta = event.angleDelta()
        self._add({"type": "wheel", "dx": delta.x(), "dy": delta.y(), "at": self._point(event), "mods": modifiers_of(event)})
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta):
            return
        self.keys.append({"combo": QKeySequence(event.keyCombination()).toString(), "text": event.text(), "repeat": event.isAutoRepeat()})
        del self.keys[:-MAX_EVENTS]
        self.update()
        self.on_change()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(235, 240, 250) if self.hasFocus() else QColor(245, 245, 245))
        painter.setPen(QColor(120, 130, 150))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        painter.setPen(QColor(60, 70, 90))
        painter.drawText(8, 20, f"記録パッド  マウス {len(self.events)} 件 / キー {len(self.keys)} 件")
        if self.events:
            painter.drawText(8, 42, json.dumps(self.events[-1], ensure_ascii=False)[:60])
        if self.keys:
            painter.drawText(8, 62, json.dumps(self.keys[-1], ensure_ascii=False)[:60])


class Form(QWidget):
    def __init__(self, state_path: Path):
        super().__init__()
        self.state_path = state_path
        self.setWindowTitle(TITLE)
        self.seq = 0
        self.saved = 0
        self.deleted = 0
        self.items: list[str] = []
        self.dialog: QMessageBox | None = None
        self._last = ""

        self.name = QLineEdit(objectName="name", placeholderText="例: 山田 太郎")
        self.mail = QLineEdit(objectName="mail", placeholderText="例: taro@example.com")
        self.category = QComboBox(objectName="category")
        self.category.addItems(["未選択", "仕事", "個人", "その他"])
        self.important = QCheckBox("重要としてマークする", objectName="important")
        self.memo = QTextEdit(objectName="memo", placeholderText="メモを入力")
        self.memo.setAcceptRichText(False)
        self.status = QLabel("未保存", objectName="status")
        self.save = QPushButton("保存", objectName="save", clicked=self.on_save)
        self.add = QPushButton("一覧に追加", objectName="add", clicked=self.on_add)
        self.clear = QPushButton("入力をクリア", objectName="clear", clicked=self.on_clear)
        self.delete = QPushButton("すべて削除", objectName="delete", clicked=self.on_delete)
        for button in (self.save, self.add, self.clear, self.delete):
            button.setAutoDefault(False)
        self.pad = Pad(self.changed)
        self.rows = QListWidget(objectName="rows")
        self.rows.addItems([f"{i:02d} 行目の項目" for i in range(1, 61)])
        self.rows.setFixedHeight(130)
        self.listw = QListWidget(objectName="saved_list")
        self.listw.setFixedHeight(70)
        self.markers = {}
        for name, colour in MARKERS.items():
            marker = QFrame(objectName=name)
            marker.setFixedSize(28, 28)
            marker.setStyleSheet(f"background: rgb{colour}; border: none;")
            self.markers[name] = marker

        form = QFormLayout()
        form.addRow("名前", self.name)
        form.addRow("メール", self.mail)
        form.addRow("カテゴリ", self.category)
        form.addRow("", self.important)
        form.addRow("メモ", self.memo)
        buttons = QHBoxLayout()
        for button in (self.save, self.add, self.clear, self.delete):
            buttons.addWidget(button)
        left = QVBoxLayout()
        top = QHBoxLayout()
        top.addWidget(self.markers["m1"])
        top.addStretch(1)
        left.addLayout(top)
        left.addLayout(form)
        left.addLayout(buttons)
        left.addWidget(self.status)
        left.addWidget(QLabel("保存済みの一覧"))
        left.addWidget(self.listw)
        right = QVBoxLayout()
        corner = QHBoxLayout()
        corner.addStretch(1)
        corner.addWidget(self.markers["m2"])
        right.addLayout(corner)
        right.addWidget(self.pad, 1)
        right.addWidget(QLabel("スクロール用の一覧"))
        right.addWidget(self.rows)
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        bottom.addWidget(self.markers["m3"])
        right.addLayout(bottom)
        root = QHBoxLayout(self)
        root.addLayout(left, 3)
        root.addLayout(right, 2)

        for widget in (self.name, self.mail, self.memo):
            widget.textChanged.connect(self.changed)
        self.category.currentIndexChanged.connect(self.changed)
        self.important.toggled.connect(self.changed)
        self.rows.verticalScrollBar().valueChanged.connect(self.changed)
        self.timer = QTimer(self, interval=120, timeout=self.dump)  # catches moves, focus and activation
        self.timer.start()

    # ---- actions
    def on_save(self):
        self.saved += 1
        self.status.setText(f"保存しました（{self.saved}回目）")
        self.changed()

    def on_add(self):
        text = self.name.text().strip()
        if text:
            self.items.append(text)
            self.listw.addItem(text)
        self.changed()

    def on_clear(self):
        self.name.clear()
        self.mail.clear()
        self.memo.clear()
        self.category.setCurrentIndex(0)
        self.important.setChecked(False)
        self.changed()

    def on_delete(self):
        box = QMessageBox(QMessageBox.Warning, "確認", "一覧をすべて削除します。よろしいですか？", QMessageBox.Yes | QMessageBox.No, self)
        box.button(QMessageBox.Yes).setText("削除する")
        box.button(QMessageBox.No).setText("キャンセル")
        box.button(QMessageBox.Yes).setObjectName("dialog_yes")
        box.button(QMessageBox.No).setObjectName("dialog_no")
        self.dialog = box
        answer = box.exec()
        self.dialog = None
        if answer == QMessageBox.Yes:
            self.deleted += 1
            self.items.clear()
            self.listw.clear()
        self.changed()

    # ---- state
    def rect_of(self, widget: QWidget) -> list[int]:
        ratio = widget.devicePixelRatioF()
        origin = widget.mapToGlobal(QPoint(0, 0))
        return [round(origin.x() * ratio), round(origin.y() * ratio), round(widget.width() * ratio), round(widget.height() * ratio)]

    def snapshot(self) -> dict:
        named = [self.name, self.mail, self.category, self.important, self.memo, self.save, self.add, self.clear,
                 self.delete, self.pad, self.rows, self.status, *self.markers.values()]
        geometry = {w.objectName(): self.rect_of(w) for w in named if w.isVisible()}
        ratio = self.devicePixelRatioF()
        frame = self.frameGeometry()
        geometry["window"] = [round(frame.x() * ratio), round(frame.y() * ratio), round(frame.width() * ratio), round(frame.height() * ratio)]
        if self.dialog is not None and self.dialog.isVisible():
            for button in self.dialog.buttons():
                geometry[button.objectName()] = self.rect_of(button)
        focus = QApplication.focusWidget()
        active = QApplication.activeWindow()
        return {
            "pid": os.getpid(), "title": TITLE, "ratio": ratio,
            "active": active is not None, "focus": focus.objectName() if focus is not None else "",
            "dialog": self.dialog is not None and self.dialog.isVisible(),
            "name": self.name.text(), "mail": self.mail.text(), "category": self.category.currentText(),
            "important": self.important.isChecked(), "memo": self.memo.toPlainText(), "status": self.status.text(),
            "saved": self.saved, "deleted": self.deleted, "items": list(self.items),
            "scroll": self.rows.verticalScrollBar().value(),
            "events": list(self.pad.events), "keys": list(self.pad.keys),
            "geometry": geometry,
        }

    def changed(self, *_):
        QTimer.singleShot(0, self.dump)

    def dump(self):
        if not self.isVisible():
            return
        state = self.snapshot()
        text = json.dumps(state, ensure_ascii=False)
        if text == self._last:
            return
        self._last = text
        self.seq += 1
        state["seq"] = self.seq
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        for _ in range(20):  # a reader may hold the file for a moment on Windows
            try:
                os.replace(tmp, self.state_path)
                break
            except PermissionError:
                QApplication.processEvents()


def main(argv: list[str]) -> int:
    state_path = Path(argv[1])
    pos = (60, 50)
    if "--pos" in argv:
        x, y = argv[argv.index("--pos") + 1].split(",")
        pos = (int(x), int(y))
    app = QApplication(argv[:1])
    form = Form(state_path)
    form.resize(820, 520)
    form.move(*pos)
    form.show()
    form.raise_()
    form.activateWindow()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
