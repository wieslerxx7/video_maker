"""录制范围提示：环绕录制区域的闪烁红框（仿 Screenpresso）。"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget


class RecordingBorder(QWidget):
    """点击穿透的置顶边框，绘制在录制区域之外，标示录制范围。

    边框绘制在录制区域外沿（宽度 ``thickness`` 的环内），因此不会遮挡、
    也不会被 gdigrab 录进画面。录制中红框闪烁，暂停时变灰。
    """

    def __init__(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        thickness: int = 3,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self._thickness = max(1, int(thickness))
        # 窗口比录制区域四周各大 thickness，让描边落在录制区域之外
        self.setGeometry(
            x - self._thickness,
            y - self._thickness,
            width + 2 * self._thickness,
            height + 2 * self._thickness,
        )

        self._bright = True
        self._paused = False
        self._timer = QTimer(self)
        self._timer.setInterval(600)
        self._timer.timeout.connect(self._blink)
        self._timer.start()

    def _blink(self) -> None:
        self._bright = not self._bright
        self.update()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self.update()

    def close_border(self) -> None:
        self._timer.stop()
        self.close()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        if self._paused:
            color = QColor(150, 150, 150)
        elif self._bright:
            color = QColor(255, 40, 40)
        else:
            color = QColor(255, 150, 150)

        half = self._thickness / 2.0
        pen = QPen(color, self._thickness)
        pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
        painter.setPen(pen)
        # 描边中心落在环的中线上，使笔画正好铺满录制区域外的一圈
        painter.drawRect(
            self.rect().adjusted(int(half), int(half), -int(half), -int(half))
        )
        painter.end()
