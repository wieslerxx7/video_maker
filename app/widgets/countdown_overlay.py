"""录制前的 3-2-1 倒计时全屏遮罩（仿 Screenpresso）。"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter
from PySide6.QtWidgets import QWidget


class CountdownOverlay(QWidget):
    """覆盖单个屏幕的半透明遮罩，居中显示倒计时数字。

    调用 :meth:`start` 开始倒计时，结束时发出 :attr:`finished` 并自动关闭。
    遮罩点击穿透，且在录制开始前即关闭，不会被录进画面。
    """

    finished = Signal()

    def __init__(self, seconds: int = 3, screen=None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        target = screen or QGuiApplication.primaryScreen()
        self.setGeometry(target.geometry())

        self._remaining = max(1, int(seconds))
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self.show()
        self.raise_()
        self.update()
        self._timer.start()

    def _tick(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self._timer.stop()
            self.close()
            self.finished.emit()
        else:
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 90))

        # 外圈深色描边 + 白色数字，保证在任意背景上都清晰
        font = QFont()
        font.setPointSize(140)
        font.setBold(True)
        painter.setFont(font)
        text = str(self._remaining)
        painter.setPen(QColor(0, 0, 0, 160))
        painter.drawText(self.rect().adjusted(4, 4, 4, 4), Qt.AlignmentFlag.AlignCenter, text)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, text)
        painter.end()
