"""Windows 单文件版的运行时行为。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QGroupBox

import main as entrypoint
from app.core.config import AppConfig
from app.core.ffmpeg_utils import detect_ffmpeg
from app.main_window import MainWindow
from app.settings_dialog import SettingsDialog


class PortableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_ffmpeg_is_found_inside_bundle_without_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            for name in ("ffmpeg.exe", "ffprobe.exe"):
                (bundle / name).touch()
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "_MEIPASS", directory, create=True),
                patch("app.core.ffmpeg_utils.shutil.which", return_value=None),
            ):
                paths = detect_ffmpeg()
            self.assertIsNotNone(paths)
            self.assertEqual(paths.ffmpeg, str(bundle / "ffmpeg.exe"))
            self.assertEqual(paths.ffprobe, str(bundle / "ffprobe.exe"))

    def test_explicit_ffmpeg_directory_takes_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as bundle_dir, tempfile.TemporaryDirectory() as custom_dir:
            for directory in (bundle_dir, custom_dir):
                for name in ("ffmpeg.exe", "ffprobe.exe"):
                    (Path(directory) / name).touch()
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "_MEIPASS", bundle_dir, create=True),
                patch("app.core.ffmpeg_utils.shutil.which", return_value=None),
            ):
                paths = detect_ffmpeg(custom_dir)
            self.assertIsNotNone(paths)
            self.assertEqual(paths.ffmpeg, str(Path(custom_dir) / "ffmpeg.exe"))
            self.assertEqual(paths.ffprobe, str(Path(custom_dir) / "ffprobe.exe"))

    def test_source_mode_still_uses_path(self) -> None:
        with patch.object(sys, "frozen", False, create=True), patch(
            "app.core.ffmpeg_utils.shutil.which", side_effect=lambda name: name
        ):
            paths = detect_ffmpeg()
        self.assertIsNotNone(paths)
        self.assertEqual((paths.ffmpeg, paths.ffprobe), ("ffmpeg", "ffprobe"))

    def test_bundle_exposes_api_only_even_with_old_config(self) -> None:
        with patch.object(sys, "frozen", True, create=True):
            dialog = SettingsDialog(AppConfig(engine="faster_whisper"))
            engines = [
                dialog.engine_combo.itemData(index)
                for index in range(dialog.engine_combo.count())
            ]
            self.assertEqual(engines, ["api"])
            self.assertEqual(dialog.result_config().engine, "api")
            dialog.close()

    def test_source_mode_keeps_local_engines(self) -> None:
        with patch.object(sys, "frozen", False, create=True):
            dialog = SettingsDialog(AppConfig())
            engines = [
                dialog.engine_combo.itemData(index)
                for index in range(dialog.engine_combo.count())
            ]
            self.assertEqual(engines, ["funasr", "faster_whisper", "api"])
            dialog.close()

    def test_old_local_engine_is_rejected_before_starting_subtitles(self) -> None:
        window = SimpleNamespace(
            _ffmpeg=object(),
            _input_path="sample.mp4",
            _config=AppConfig(engine="faster_whisper"),
        )
        with (
            patch.object(sys, "frozen", True, create=True),
            patch("app.main_window.QMessageBox.warning") as warning,
        ):
            MainWindow._start_subtitle(window)
        warning.assert_called_once()
        self.assertIn("API", warning.call_args.args[2])

    def test_transcode_action_is_inside_settings_group(self) -> None:
        with (
            patch("app.main_window.AppConfig.load", return_value=AppConfig()),
            patch("app.main_window.detect_ffmpeg", return_value=None),
            patch("app.main_window.QTimer"),
        ):
            window = MainWindow()
        try:
            group = window.transcode_btn.parentWidget()
            self.assertIsInstance(group, QGroupBox)
            self.assertEqual(group.title(), "转码设置")
        finally:
            window.close()

    def test_entrypoint_loads_supplied_icon_from_source_and_bundle(self) -> None:
        source_main = Path(entrypoint.__file__).resolve()
        source_icon = source_main.with_name("screenshot_348.png")
        expected = QIcon(str(source_icon)).pixmap(64, 64).toImage()
        self.assertFalse(expected.isNull())
        original_icon = self.app.windowIcon()
        try:
            with tempfile.TemporaryDirectory() as directory:
                bundle = Path(directory)
                shutil.copyfile(source_icon, bundle / source_icon.name)
                for frozen, script in ((False, source_main), (True, bundle / "main.py")):
                    with (
                        self.subTest(frozen=frozen),
                        patch.object(sys, "frozen", frozen, create=True),
                        patch.object(entrypoint, "__file__", str(script)),
                        patch.object(entrypoint, "QApplication", return_value=self.app),
                        patch.object(entrypoint, "MainWindow"),
                        patch.object(self.app, "exec", return_value=0),
                    ):
                        self.app.setWindowIcon(QIcon())
                        with self.assertRaises(SystemExit) as result:
                            entrypoint.main()
                        self.assertEqual(result.exception.code, 0)
                        self.assertEqual(
                            self.app.windowIcon().pixmap(64, 64).toImage(), expected
                        )
        finally:
            self.app.setWindowIcon(original_icon)

    def test_entrypoint_reports_missing_icon_instead_of_silent_fallback(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(entrypoint, "__file__", str(Path(directory) / "main.py")),
            patch.object(entrypoint, "QApplication", return_value=self.app),
            patch.object(entrypoint, "MainWindow") as window,
            patch.object(entrypoint.QMessageBox, "critical") as error,
        ):
            with self.assertRaises(SystemExit) as result:
                entrypoint.main()
        self.assertEqual(result.exception.code, 1)
        window.assert_not_called()
        error.assert_called_once()
        self.assertIn("screenshot_348.png", error.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
