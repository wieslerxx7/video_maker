"""Offscreen interaction tests for the editor's property panel."""
from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton

from app.core.editor_project import EditorProject, MediaInfo
from app.widgets.editor_properties import EditorProperties


class EditorPropertiesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        video = root / "片段.mp4"
        audio = root / "旁白.wav"
        video.touch()
        audio.touch()
        sources = (
            MediaInfo(
                id="video", path=video, duration=5, video_stream_index=0,
                video_duration=5, width=320, height=240,
            ),
            MediaInfo(
                id="audio", path=audio, duration=3, audio_stream_index=0,
                audio_duration=3, audio_sample_rate=48000, audio_channels=1,
            ),
        )
        project = EditorProject(media=sources)
        project, self.first = project.add_video("video", source_out=4)
        project, self.last = project.add_video("video", source_out=1)
        project, self.voice = project.add_audio("audio", start=1, source_out=1)
        project, self.title = project.add_text("你好", start=0, end=2)
        self.project = project
        self.panel = EditorProperties()
        self.addCleanup(self.panel.close)
        self.changes = []
        self.errors = []
        self.panel.project_changed.connect(
            lambda project, description: self.changes.append((project, description))
        )
        self.panel.error.connect(self.errors.append)

    def test_video_speed_and_transition_emit_one_valid_edit(self) -> None:
        self.panel.set_selection(self.project, "video", self.first.id)
        self.panel.video_speed.setValue(2)
        self.panel.video_dissolve.setValue(0.3)
        self.panel.video_speed.editingFinished.emit()
        self.assertEqual(len(self.changes), 1)
        updated, description = self.changes[0]
        self.assertEqual(updated.get_video_clip(self.first.id).speed, 2)
        self.assertAlmostEqual(
            updated.get_video_clip(self.first.id).transition_out.duration, 0.3
        )
        self.assertEqual(self.project.get_video_clip(self.first.id).speed, 1)
        self.assertIn("视频", description)

    def test_invalid_audio_edit_is_reported_without_mutating_project(self) -> None:
        self.panel.set_selection(self.project, "audio", self.voice.id)
        self.panel.audio_start.setValue(4.5)
        self.panel.audio_start.editingFinished.emit()
        self.assertFalse(self.changes)
        self.assertTrue(self.errors)
        self.assertEqual(self.panel.audio_start.value(), 1)
        self.assertEqual(self.project.audio_clips[0].start, 1)

    def test_manual_text_edit_prepares_new_project(self) -> None:
        self.panel.set_selection(self.project, "text", self.title.id)
        self.panel.text_value.setPlainText("新标题")
        self.panel.text_x.setValue(20)
        self.panel.text_color.setText("#AABBCC")
        buttons = self.panel.findChildren(QPushButton)
        next(button for button in buttons
             if button.text() == "应用文字属性").click()
        self.assertEqual(len(self.changes), 1)
        updated, _ = self.changes[0]
        edited = updated.text_overlays[0]
        self.assertEqual((edited.text, edited.x, edited.color), (
            "新标题", 0.2, "#AABBCC"
        ))
        self.assertEqual(self.project.text_overlays[0].text, "你好")

    def test_editing_one_property_preserves_unrounded_source_values(self) -> None:
        precise = replace(
            self.first, source_out=1.9999, speed=1.2345, volume=0.733333
        )
        project = self.project.replace_video_clip(precise)
        self.panel.set_selection(project, "video", precise.id)
        self.panel.video_dissolve.setValue(0.1)
        self.panel.video_dissolve.editingFinished.emit()
        self.assertEqual(len(self.changes), 1)
        clip = self.changes[0][0].get_video_clip(precise.id)
        self.assertEqual(
            (clip.source_out, clip.speed, clip.volume),
            (precise.source_out, precise.speed, precise.volume),
        )


if __name__ == "__main__":
    unittest.main()
