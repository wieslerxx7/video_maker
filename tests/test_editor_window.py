"""Source selection, project persistence and controls in the standalone editor."""
from __future__ import annotations

import os
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsRectItem, QMessageBox

from app.core.config import AppConfig
from app.core.editor_project import EditorProject, MediaInfo
from app.core.ffmpeg_utils import FFmpegPaths, no_window_kwargs
from app.editor_window import EditorWindow
from app.main_window import MainWindow


class EditorWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.videos = [self.root / name for name in ("片段甲.mp4", "片段乙.mp4")]
        self.audio = self.root / "配音.wav"
        for path in (*self.videos, self.audio):
            path.touch()
        probe = patch(
            "app.core.editor_project.probe_media", side_effect=self._probe
        )
        self.run_probe = probe.start()
        self.addCleanup(probe.stop)
        self.window = EditorWindow(FFmpegPaths("ffmpeg", "ffprobe"))
        preview = patch.object(self.window.player, "load")
        preview.start()
        self.addCleanup(preview.stop)
        self.addCleanup(self._close_window)

    def _close_window(self) -> None:
        if self.window._import_worker is not None:
            self.window._import_worker.requestInterruption()
            self.window._import_worker.wait(5000)
            self.app.processEvents()
        self.window.timeline.mark_clean()
        self.window.close()

    def _wait_for_import(self) -> None:
        deadline = time.monotonic() + 5
        while self.window._import_worker is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertIsNone(self.window._import_worker, "视频导入未在预期时间内完成")

    def _probe(
        self, path: str | Path, _ffprobe: str, *, media_id: str | None = None,
    ) -> MediaInfo:
        file = Path(path).resolve()
        if file.suffix.lower() == ".wav":
            return MediaInfo(
                id=media_id or uuid4().hex, path=file, duration=2,
                audio_stream_index=0, audio_duration=2,
                audio_sample_rate=48000, audio_channels=1,
            )
        return MediaInfo(
            id=media_id or uuid4().hex, path=file, duration=4,
            video_stream_index=0, video_duration=4,
            width=320, height=240,
        )

    def test_import_edit_undo_save_and_reopen(self) -> None:
        self.window._add_videos([str(path) for path in self.videos])
        self._wait_for_import()
        self.assertEqual(len(self.window.project.video_clips), 2)
        self.window.timeline.undo_stack.undo()
        self.assertEqual(len(self.window.project.video_clips), 0)
        self.window.timeline.undo_stack.redo()
        self.window.timeline.set_playhead(1)
        with patch(
            "app.editor_window.QFileDialog.getOpenFileNames",
            return_value=([str(self.audio)], ""),
        ):
            self.window._import_audios()
        with patch(
            "app.editor_window.QInputDialog.getMultiLineText",
            return_value=("手工字幕", True),
        ):
            self.window._add_text()
        self.assertEqual(len(self.window.project.audio_clips), 1)
        self.assertEqual(len(self.window.project.text_overlays), 1)
        first = self.window.project.video_clips[0]
        self.window.timeline.select_item("video", first.id)
        self.window.properties.video_speed.setValue(1.5)
        self.window.properties.video_speed.editingFinished.emit()
        self.assertEqual(self.window.project.video_clips[0].speed, 1.5)
        self.window.timeline.undo_stack.undo()
        self.assertEqual(self.window.project.video_clips[0].speed, 1)
        self.window.timeline.undo_stack.redo()

        destination = self.root / "剪辑工程.vmproj"
        with patch(
            "app.editor_window.QFileDialog.getSaveFileName",
            return_value=(str(destination), ""),
        ):
            self.assertTrue(self.window._save_project_as())
        self.assertTrue(destination.is_file())
        self.assertTrue(self.window.timeline.undo_stack.isClean())
        self.window._new_project()
        self.assertEqual(len(self.window.project.video_clips), 0)
        with patch(
            "app.editor_window.QFileDialog.getOpenFileName",
            return_value=(str(destination), ""),
        ):
            self.window._open_project()
        self.assertEqual(len(self.window.project.video_clips), 2)
        self.assertEqual(len(self.window.project.audio_clips), 1)
        self.assertEqual(self.window.project.text_overlays[0].text, "手工字幕")
        self.assertTrue(self.window.timeline.undo_stack.isClean())

    def test_imported_videos_reorder_by_drag_and_reopen_in_new_order(self) -> None:
        self.window._add_videos([str(path) for path in self.videos])
        self._wait_for_import()
        self.window.show()
        self.app.processEvents()
        timeline = self.window.timeline
        first, second = self.window.project.video_clips
        timeline.mark_clean()

        def clip_center(clip_id: str):
            item = next(
                item for item in timeline.scene().items()
                if isinstance(item, QGraphicsRectItem)
                and item.data(0) == ("video", clip_id, "body")
            )
            return timeline.mapFromScene(item.sceneBoundingRect().center())

        target = timeline.viewport()
        QTest.mousePress(
            target, Qt.MouseButton.LeftButton, pos=clip_center(second.id),
        )
        QTest.mouseMove(target, pos=clip_center(first.id))
        QTest.mouseRelease(
            target, Qt.MouseButton.LeftButton, pos=clip_center(first.id),
        )
        self.app.processEvents()
        self.assertEqual(
            [self.window.project.get_media(clip.media_id).path.name
             for clip in self.window.project.video_clips],
            [self.videos[1].name, self.videos[0].name],
        )
        self.assertFalse(timeline.undo_stack.isClean())
        timeline.undo_stack.undo()
        self.assertEqual(timeline.project.video_clips[0].id, first.id)
        timeline.undo_stack.redo()
        self.assertEqual(timeline.project.video_clips[0].id, second.id)

        destination = self.root / "重排项目.vmproj"
        self.window._project_path = destination
        self.assertTrue(self.window._save_project())
        self.window._new_project()
        with patch(
            "app.editor_window.QFileDialog.getOpenFileName",
            return_value=(str(destination), ""),
        ):
            self.window._open_project()
        self.assertEqual(
            [clip.id for clip in self.window.project.video_clips],
            [second.id, first.id],
        )
        self.assertTrue(timeline.undo_stack.isClean())

    def test_missing_source_requires_relink_without_changing_original_project(self) -> None:
        self.window._add_videos([str(self.videos[0])])
        self._wait_for_import()
        original_id = self.window.project.video_clips[0].media_id
        destination = self.root / "可恢复.vmproj"
        self.window._project_path = destination
        self.assertTrue(self.window._save_project())
        relocated = self.root / "新位置.mp4"
        self.videos[0].rename(relocated)
        self.window._new_project()

        with patch(
            "app.editor_window.QFileDialog.getOpenFileName",
            side_effect=[
                (str(destination), ""),
                ("", ""),
            ],
        ):
            self.window._open_project()
        self.assertFalse(self.window.project.video_clips)

        with patch(
            "app.editor_window.QFileDialog.getOpenFileName",
            side_effect=[
                (str(destination), ""),
                (str(relocated), ""),
            ],
        ):
            self.window._open_project()
        self.assertEqual(self.window.project.video_clips[0].media_id, original_id)
        self.assertEqual(self.window.project.get_media(original_id).path, relocated)
        self.assertTrue(self.window.timeline.undo_stack.isClean())

    def test_existing_main_window_opens_separate_editor(self) -> None:
        with (
            patch("app.main_window.AppConfig.load", return_value=AppConfig()),
            patch(
                "app.main_window.detect_ffmpeg",
                return_value=FFmpegPaths("ffmpeg", "ffprobe"),
            ),
            patch("app.main_window.QTimer"),
        ):
            main = MainWindow()
        try:
            main._open_editor()
            self.assertIsInstance(main._editor_window, EditorWindow)
            self.assertTrue(main._editor_window.isVisible())
            self.assertEqual(main.transcode_btn.parentWidget().title(), "转码设置")
        finally:
            if main._editor_window is not None:
                main._editor_window.timeline.mark_clean()
            main.close()

    def test_new_project_respects_unsaved_changes_cancel(self) -> None:
        self.window._add_videos([str(self.videos[0])])
        self._wait_for_import()
        self.assertFalse(self.window.timeline.undo_stack.isClean())
        with patch(
            "app.editor_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Cancel,
        ):
            self.window._new_project()
        self.assertEqual(len(self.window.project.video_clips), 1)
        with patch(
            "app.editor_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Discard,
        ):
            self.window._new_project()
        self.assertFalse(self.window.project.video_clips)
        self.assertTrue(self.window.timeline.undo_stack.isClean())

    def test_video_import_shows_live_progress_without_blocking_editor(self) -> None:
        def delayed_probe(path, ffprobe, *, media_id=None):
            time.sleep(0.12)
            return self._probe(path, ffprobe, media_id=media_id)

        self.run_probe.side_effect = delayed_probe
        self.window.show()
        timer_fired: list[bool] = []
        QTimer.singleShot(20, lambda: timer_fired.append(True))
        with patch(
            "app.editor_window.QFileDialog.getOpenFileNames",
            return_value=([str(path) for path in self.videos], ""),
        ):
            self.window._import_videos()
        self.assertIsNotNone(self.window._import_worker)
        self.assertTrue(self.window.import_progress.isVisible())
        self.assertEqual(self.window.import_progress.maximum(), 2)
        self.assertFalse(self.window.import_video_btn.isEnabled())
        deadline = time.monotonic() + 2
        while self.window.import_progress.value() < 1:
            self.app.processEvents()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(self.window.import_progress.value(), 1)
        self.assertIsNotNone(self.window._import_worker)
        self.assertIn("2/2", self.window.import_label.text())
        self._wait_for_import()
        self.assertTrue(timer_fired, "导入期间主界面事件循环应保持响应")
        self.assertEqual(self.window.import_progress.value(), 2)
        self.assertIn("2 个视频", self.window.import_label.text())
        self.assertEqual(len(self.window.project.video_clips), 2)
        self.assertTrue(self.window.import_video_btn.isEnabled())

    def test_single_video_import_indicates_indeterminate_probe_then_completion(self) -> None:
        def delayed_probe(path, ffprobe, *, media_id=None):
            time.sleep(0.12)
            return self._probe(path, ffprobe, media_id=media_id)

        self.run_probe.side_effect = delayed_probe
        self.window._add_videos([str(self.videos[0])])
        self.assertEqual(
            (self.window.import_progress.minimum(), self.window.import_progress.maximum()),
            (0, 0),
        )
        deadline = time.monotonic() + 2
        while "正在导入 1/1" not in self.window.import_label.text():
            self.app.processEvents()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(self.window.import_progress.maximum(), 0)
        self._wait_for_import()
        self.assertEqual(self.window.import_progress.maximum(), 1)
        self.assertEqual(self.window.import_progress.value(), 1)
        self.assertEqual(len(self.window.project.video_clips), 1)

    def test_import_cancellation_stops_after_current_file_and_prevents_close(self) -> None:
        def delayed_probe(path, ffprobe, *, media_id=None):
            time.sleep(0.15)
            return self._probe(path, ffprobe, media_id=media_id)

        self.run_probe.side_effect = delayed_probe
        self.window._add_videos([str(path) for path in self.videos])
        deadline = time.monotonic() + 2
        while "正在导入 1/2" not in self.window.import_label.text():
            self.app.processEvents()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        with patch("app.editor_window.QMessageBox.information") as info:
            self.assertFalse(self.window.close())
        info.assert_called_once()
        self.window.cancel_import_btn.click()
        self.assertFalse(self.window.cancel_import_btn.isEnabled())
        self._wait_for_import()
        self.assertEqual(len(self.window.project.video_clips), 1)
        self.assertEqual(self.window.import_progress.value(), 1)
        self.assertIn("已取消", self.window.import_label.text())
        self.assertTrue(self.window.import_video_btn.isEnabled())

    def test_cancel_during_only_video_does_not_claim_unprocessed_files(self) -> None:
        def delayed_probe(path, ffprobe, *, media_id=None):
            time.sleep(0.12)
            return self._probe(path, ffprobe, media_id=media_id)

        self.run_probe.side_effect = delayed_probe
        self.window._add_videos([str(self.videos[0])])
        deadline = time.monotonic() + 2
        while "正在导入 1/1" not in self.window.import_label.text():
            self.app.processEvents()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.window.cancel_import_btn.click()
        self._wait_for_import()
        self.assertEqual(len(self.window.project.video_clips), 1)
        self.assertEqual(self.window.import_label.text(), "已导入 1 个视频")

    def test_failed_video_is_reported_and_progress_reaches_selected_total(self) -> None:
        failures: list[str] = []
        with patch(
            "app.editor_window.QMessageBox.warning",
            side_effect=lambda *args: failures.append(str(args[-1])),
        ):
            self.window._add_videos([str(self.audio), str(self.videos[0])])
            self._wait_for_import()
        self.assertEqual(len(failures), 1)
        self.assertIn(self.audio.name, failures[0])
        self.assertEqual(self.window.import_progress.value(), 2)
        self.assertEqual(len(self.window.project.video_clips), 1)
        self.assertIn("失败 1 个", self.window.import_label.text())

    def test_preview_invalidation_and_export_use_actual_editor_worker(self) -> None:
        binaries = Path(__file__).resolve().parents[1] / "vendor" / "ffmpeg" / "bin"
        ffmpeg, ffprobe = binaries / "ffmpeg.exe", binaries / "ffprobe.exe"
        if not ffmpeg.is_file() or not ffprobe.is_file():
            self.skipTest("Bundled FFmpeg/FFprobe are required for an actual render")
        source = self.root / "generated.mp4"
        generated = subprocess.run(
            [
                str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=red:s=160x90:r=15:d=0.8",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
            ],
            capture_output=True, timeout=30, **no_window_kwargs(),
        )
        self.assertEqual(generated.returncode, 0, generated.stderr)
        media = MediaInfo(
            id="generated", path=source, duration=0.8,
            video_stream_index=0, video_duration=0.8, width=160, height=90,
        )
        project, _ = EditorProject(media=(media,)).add_video(media.id)
        self.window._ffmpeg = FFmpegPaths(str(ffmpeg), str(ffprobe))
        self.window.timeline.set_project(project)
        self.window.timeline.mark_clean()
        errors: list[str] = []

        def wait_until_finished() -> None:
            deadline = time.monotonic() + 30
            while self.window._render_worker is not None and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.03)
            self.app.processEvents()
            self.assertIsNone(self.window._render_worker, "渲染任务未结束")

        with (
            patch(
                "app.editor_window.QMessageBox.critical",
                side_effect=lambda *args: errors.append(str(args[-1])),
            ),
            patch(
                "app.editor_window.QMessageBox.warning",
                side_effect=lambda *args: errors.append(str(args[-1])),
            ),
            patch("app.editor_window.QMessageBox.information"),
        ):
            self.window._start_preview()
            wait_until_finished()
            self.assertFalse(errors)
            cached = Path(self.window._preview_path)
            self.assertTrue(cached.is_file())
            self.assertEqual(self.window._preview_project, self.window.project)
            self.window.timeline.apply_project(
                project.set_fades(fade_in=0.1, fade_out=0), "调整画面"
            )
            self.app.processEvents()
            self.assertFalse(cached.exists())
            output = self.root / "result.mp4"
            with patch(
                "app.editor_window.QFileDialog.getSaveFileName",
                return_value=(str(output), ""),
            ):
                self.window._start_export()
                wait_until_finished()
            self.assertFalse(errors)
        result = subprocess.run(
            [
                str(ffprobe), "-v", "error", "-show_entries",
                "format=duration:stream=codec_name", "-of", "json", str(output),
            ],
            capture_output=True, text=True, timeout=30, **no_window_kwargs(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        metadata = json.loads(result.stdout)
        self.assertAlmostEqual(
            float(metadata["format"]["duration"]), project.duration, delta=0.1
        )
        self.assertEqual(
            {item["codec_name"] for item in metadata["streams"]},
            {"h264", "aac"},
        )


if __name__ == "__main__":
    unittest.main()
