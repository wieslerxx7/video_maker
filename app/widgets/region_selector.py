"""屏幕区域选择：全屏半透明遮罩上拖拽框选矩形。"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget


class RegionSelector(QWidget):
    """覆盖整个虚拟桌面的遮罩，供用户拖拽选择一个矩形区域。

    选定有效区域后发出 :attr:`selected` (x, y, w, h)（虚拟桌面全局坐标）；
    按 Esc 或选区过小则发出 :attr:`cancelled`。
    """

    selected = Signal(int, int, int, int)
    cancelled = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setCursor(Qt.CursorShape.CrossCursor)

        # 覆盖所有屏幕的联合几何（虚拟桌面），多屏时左上角可能为负
        geo = QRect()
        for screen in QGuiApplication.screens():
            geo = geo.united(screen.geometry())
        self._virtual_geo = geo
        self.setGeometry(geo)

        self._origin: QPoint | None = None
        self._rubber = QRect()

    def _to_global(self, rect: QRect) -> QRect:
        return rect.translated(self._virtual_geo.topLeft())

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._origin = event.position().toPoint()
            self._rubber = QRect(self._origin, self._origin)
            self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._origin is not None:
            self._rubber = QRect(
                self._origin, event.position().toPoint()
            ).normalized()
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._origin is None:
            return
        rect = self._rubber.normalized()
        self._origin = None
        if rect.width() >= 8 and rect.height() >= 8:
            g = self._to_global(rect)
            # 宽高取偶数（H.264 要求）
            width = max(g.width() - (g.width() % 2), 2)
            height = max(g.height() - (g.height() % 2), 2)
            self.selected.emit(g.x(), g.y(), width, height)
        else:
            self.cancelled.emit()
        self.close()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            self.close()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 110))
        if not self._rubber.isNull():
            # 挖空选区，露出真实屏幕内容
            painter.setCompositionMode(
                QPainter.CompositionMode.CompositionMode_Clear
            )
            painter.fillRect(self._rubber, Qt.GlobalColor.transparent)
            painter.setCompositionMode(
                QPainter.CompositionMode.CompositionMode_SourceOver
            )
            painter.setPen(QPen(QColor(0, 180, 255), 2))
            painter.drawRect(self._rubber)
            label = f"{self._rubber.width()} × {self._rubber.height()}"
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(
                self._rubber.x() + 4, max(self._rubber.y() - 6, 14), label
            )
        painter.end()
