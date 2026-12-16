"""视频处理工具应用入口。

运行：``python main.py``
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from app.main_window import MainWindow


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("Video Maker")
    app.setApplicationDisplayName("视频处理工具")

    icon_path = Path(__file__).resolve().with_name("screenshot_348.png")
    icon = QIcon(str(icon_path))
    if icon.pixmap(32, 32).isNull():
        QMessageBox.critical(None, "启动失败", f"无法加载应用图标：\n{icon_path}")
        sys.exit(1)
    app.setWindowIcon(icon)

    window = MainWindow()
    window.resize(900, 760)
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
