"""视频处理工具应用入口。

运行：``python main.py``
"""
from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("Video Maker")
    app.setApplicationDisplayName("视频处理工具")

    window = MainWindow()
    window.resize(900, 760)
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
