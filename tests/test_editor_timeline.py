"""Offscreen mouse interaction tests for the immutable-project timeline."""
from __future__ import annotations

import os
import time
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsRectItem

from app.core.editor_project import (
    AudioClip,
    EditorProject,
    ExportPreset,
    MediaInfo,
    TextOverlay,
    VideoClip,
)
from app.widgets.editor_timeline import EditorTimeline


def project_with_tracks() -> EditorProject:
    source = Path(__file__).resolve()
    video = MediaInfo(
        id="video-source", path=source, duration=30,
        video_stream_index=0, video_duration=30, width=1920, height=1080,
    )
    audio = MediaInfo(
        id="audio-source", path=source, duration=20,
        audio_stream_index=0, audio_duration=20,
        audio_sample_rate=48000, audio_channels=2,
    )
    return EditorProject(
        media=(video, audio),
        video_clips=tuple(
            VideoClip(
                media_id=video.id, source_in=0, source_out=4, id=clip_id,
            ) for clip_id in ("v1", "v2", "v3")
        ),
        audio_clips=(
            AudioClip(
                media_id=audio.id, source_in=1, source_out=3,
                start=1, volume=0.6, id="a1",
            ),
        ),
        text_overlays=(
            TextOverlay(
                text="Title", start=1, end=3, color="#abcdef", id="t1",
            ),
        ),
    )


class EditorTimelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.initial = project_with_tracks()
        self.timeline = EditorTimeline(self.initial)
        self.timeline.resize(1050, 320)
        self.timeline.show()
        self.app.processEvents()
        self.addCleanup(self.timeline.close)

    def rect(self, kind: str, item_id: str, part: str = "body"):
        matches = [
            item.sceneBoundingRect()
            for item in self.timeline.scene().items()
            if isinstance(item, QGraphicsRectItem)
            and item.data(0) == (kind, item_id, part)
        ]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def point(self, kind: str, item_id: str, part: str = "body") -> QPoint:
        return self.timeline.mapFromScene(self.rect(kind, item_id, part).center())

    def scene_x(self, seconds: float) -> float:
        first = self.timeline.project.video_clips[0]
        placement = self.timeline.project.video_placements[0]
        rect = self.rect("video", first.id)
        return rect.left() + (
            (seconds - placement.start) * rect.width() / placement.duration
        )

    def drag(self, start: QPoint, end: QPoint) -> None:
        target = self.timeline.viewport()
        QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(target, pos=end)
        QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=end)
        self.app.processEvents()

    def drag_by(
        self, kind: str, item_id: str, part: str, seconds: float,
    ) -> None:
        start = self.point(kind, item_id, part)
        end = QPoint(
            start.x() + round(seconds * self.timeline.pixels_per_second),
            start.y(),
        )
        self.drag(start, end)

    def drag_to(
        self, kind: str, item_id: str, part: str, seconds: float,
    ) -> None:
        start = self.point(kind, item_id, part)
        end = self.timeline.mapFromScene(
            QPointF(self.scene_x(seconds), self.rect(kind, item_id).center().y()),
        )
        self.drag(start, end)

    def click(self, point: QPoint) -> None:
        QTest.mouseClick(
            self.timeline.viewport(), Qt.MouseButton.LeftButton, pos=point,
        )
        self.app.processEvents()

    def test_video_edge_trims_and_body_reorder_change_project_and_undo(self) -> None:
        original_width = self.rect("video", "v1").width()
        selections: list[tuple[str, str]] = []
        self.timeline.selection_changed.connect(
            lambda kind, item_id: selections.append((kind, item_id)),
        )

        self.drag_by("video", "v1", "right", 1)
        self.assertAlmostEqual(
            self.timeline.project.get_video_clip("v1").source_out, 5,
        )
        self.assertGreater(self.rect("video", "v1").width(), original_width)
        self.assertEqual(self.timeline.selected_item, ("video", "v1"))
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, self.initial)
        self.assertAlmostEqual(
            self.rect("video", "v1").width(), original_width, delta=2,
        )
        self.timeline.undo_stack.redo()

        self.drag_by("video", "v2", "left", 0.5)
        self.assertAlmostEqual(
            self.timeline.project.get_video_clip("v2").source_in, 0.5,
        )
        self.drag_to("video", "v1", "body", 11.8)
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips],
            ["v2", "v3", "v1"],
        )
        self.assertEqual(self.timeline.selected_item, ("video", "v1"))
        self.assertIn(("video", "v2"), selections)
        self.assertEqual(self.timeline.undo_stack.count(), 3)
        self.timeline.undo_stack.undo()
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips],
            ["v1", "v2", "v3"],
        )
        self.timeline.undo_stack.undo()
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, self.initial)
        for _ in range(3):
            self.timeline.undo_stack.redo()
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips],
            ["v2", "v3", "v1"],
        )

    def test_two_video_clips_reorder_in_both_directions_at_target_center(self) -> None:
        initial = replace(self.initial, video_clips=self.initial.video_clips[:2])
        self.timeline.set_project(initial)
        self.drag_to("video", "v2", "body", 2)
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips], ["v2", "v1"],
        )
        self.assertEqual(self.timeline.selected_item, ("video", "v2"))
        self.assertEqual(self.timeline.project.audio_clips, initial.audio_clips)
        self.assertEqual(self.timeline.project.text_overlays, initial.text_overlays)
        self.assertEqual(self.timeline.undo_stack.count(), 1)
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, initial)
        self.timeline.undo_stack.redo()
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips], ["v2", "v1"],
        )
        self.timeline.undo_stack.undo()

        self.drag_to("video", "v1", "body", 6)
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips], ["v2", "v1"],
        )
        self.assertEqual(self.timeline.selected_item, ("video", "v1"))
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, initial)

        count = self.timeline.undo_stack.count()
        self.drag_by("video", "v2", "body", -0.25)
        self.assertEqual(self.timeline.project, initial)
        self.assertEqual(self.timeline.undo_stack.count(), count)

    def test_drag_across_scrolled_long_timeline_reorders_video(self) -> None:
        long_source = replace(
            self.initial.media[0], duration=120, video_duration=120,
        )
        project = replace(
            self.initial,
            media=(long_source, self.initial.media[1]),
            video_clips=(
                replace(self.initial.video_clips[0], source_out=80),
                replace(self.initial.video_clips[1], source_out=5),
            ),
            audio_clips=(), text_overlays=(),
        )
        self.timeline.set_project(project)
        self.timeline.resize(360, 300)
        self.timeline.set_zoom(12)
        self.app.processEvents()
        bar = self.timeline.horizontalScrollBar()
        self.assertGreater(bar.maximum(), 500)
        bar.setValue(round(
            self.rect("video", "v2").center().x()
            - self.timeline.viewport().width() / 2
        ))
        self.app.processEvents()
        start = self.point("video", "v2")
        self.assertTrue(self.timeline.viewport().rect().contains(start))
        target = self.timeline.viewport()
        QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(target, pos=QPoint(2, start.y()))
        before_scroll = bar.value()
        deadline = time.monotonic() + 5
        while bar.value() > bar.minimum() and time.monotonic() < deadline:
            QTest.qWait(30)
        self.assertLess(bar.value(), before_scroll)
        self.assertEqual(bar.value(), bar.minimum())
        end = self.timeline.mapFromScene(QPointF(
            self.scene_x(1), self.rect("video", "v1").center().y(),
        ))
        QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=end)
        self.app.processEvents()
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips], ["v2", "v1"],
        )
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, project)

        start = self.timeline.mapFromScene(QPointF(
            self.scene_x(1), self.rect("video", "v1").center().y(),
        ))
        self.assertTrue(target.rect().contains(start))
        QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(target, pos=QPoint(target.width() - 2, start.y()))
        before_scroll = bar.value()
        deadline = time.monotonic() + 5
        while bar.value() < bar.maximum() and time.monotonic() < deadline:
            QTest.qWait(30)
        self.assertGreater(bar.value(), before_scroll)
        self.assertEqual(bar.value(), bar.maximum())
        QTest.mouseRelease(
            target, Qt.MouseButton.LeftButton, pos=self.point("video", "v2"),
        )
        self.app.processEvents()
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips], ["v2", "v1"],
        )

    def test_split_clip_is_reordered_independently_of_its_source(self) -> None:
        project, right = self.initial.split_clip("v1", 2)
        self.timeline.set_project(project)
        self.drag_to("video", right.id, "body", 10)
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips],
            ["v1", "v2", "v3", right.id],
        )
        self.assertEqual(
            (self.timeline.project.get_video_clip(right.id).source_in,
             self.timeline.project.get_video_clip(right.id).source_out),
            (2, 4),
        )
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, project)

    def test_imported_audio_and_text_move_and_trim_with_undo_redo(self) -> None:
        self.drag_by("audio", "a1", "body", 2)
        audio = self.timeline.project.audio_clips[0]
        self.assertAlmostEqual(audio.start, 3)
        self.assertAlmostEqual(audio.end, 5)
        self.drag_by("audio", "a1", "left", 0.5)
        audio = self.timeline.project.audio_clips[0]
        self.assertAlmostEqual(audio.start, 3.5)
        self.assertAlmostEqual(audio.source_in, 1.5)
        self.assertAlmostEqual(audio.end, 5)
        self.drag_by("audio", "a1", "right", 1)
        self.assertAlmostEqual(self.timeline.project.audio_clips[0].source_out, 4)
        self.assertAlmostEqual(self.timeline.project.audio_clips[0].end, 6)

        self.drag_by("text", "t1", "body", 4)
        overlay = self.timeline.project.text_overlays[0]
        self.assertAlmostEqual(overlay.start, 5)
        self.assertAlmostEqual(overlay.end, 7)
        self.drag_by("text", "t1", "left", 0.5)
        self.drag_by("text", "t1", "right", 1)
        overlay = self.timeline.project.text_overlays[0]
        self.assertAlmostEqual(overlay.start, 5.5)
        self.assertAlmostEqual(overlay.end, 8)
        self.assertEqual(overlay.color, "#abcdef")
        self.assertEqual(self.timeline.project.audio_clips[0].volume, 0.6)
        edited = self.timeline.project
        self.assertEqual(self.timeline.undo_stack.count(), 6)
        for _ in range(6):
            self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, self.initial)
        for _ in range(6):
            self.timeline.undo_stack.redo()
        self.assertEqual(self.timeline.project, edited)
        self.assertEqual(self.timeline.selected_item, ("text", "t1"))

    def test_overlapping_audio_and_text_are_individually_editable(self) -> None:
        audio = replace(
            self.initial.audio_clips[0], id="a2", start=1.5,
            source_in=2, source_out=3.5,
        )
        text = replace(
            self.initial.text_overlays[0], id="t2", text="Second",
            start=1.5, end=2.5,
        )
        project = replace(
            self.initial,
            audio_clips=(*self.initial.audio_clips, audio),
            text_overlays=(*self.initial.text_overlays, text),
        )
        self.timeline.set_project(project)
        self.assertNotEqual(
            self.rect("audio", "a1").top(), self.rect("audio", "a2").top(),
        )
        self.assertNotEqual(
            self.rect("text", "t1").top(), self.rect("text", "t2").top(),
        )
        self.drag_by("audio", "a2", "body", 2)
        self.assertEqual(self.timeline.selected_item, ("audio", "a2"))
        self.assertAlmostEqual(self.timeline.project.audio_clips[0].start, 1)
        self.assertAlmostEqual(self.timeline.project.audio_clips[1].start, 3.5)
        self.drag_by("text", "t2", "right", 0.5)
        self.assertEqual(self.timeline.selected_item, ("text", "t2"))
        self.assertAlmostEqual(self.timeline.project.text_overlays[0].end, 3)
        self.assertAlmostEqual(self.timeline.project.text_overlays[1].end, 3)
        self.timeline.undo_stack.undo()
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, project)

    def test_speed_aware_video_trim_rejects_source_overrun(self) -> None:
        fast = replace(
            self.initial.video_clips[0], source_in=2, source_out=10, speed=2,
        )
        project = replace(
            self.initial,
            video_clips=(fast, *self.initial.video_clips[1:]),
        )
        self.timeline.set_project(project)
        self.drag_by("video", "v1", "left", 0.5)
        self.assertAlmostEqual(
            self.timeline.project.get_video_clip("v1").source_in, 3,
        )
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, project)

        errors: list[str] = []
        self.timeline.edit_error.connect(errors.append)
        self.drag_by("video", "v1", "right", 11)
        self.assertEqual(self.timeline.project, project)
        self.assertEqual(self.timeline.undo_stack.count(), 1)
        self.assertIn("exceeds source", errors[-1])

    def test_dissolve_marker_and_reorder_clean_up_changed_boundaries(self) -> None:
        initial = self.initial.set_dissolve("v1", 1).set_dissolve("v2", 0.5)
        self.timeline.set_project(initial)
        dissolve_id = initial.video_clips[0].transition_out.id
        warnings: list[str] = []
        self.timeline.edit_warning.connect(warnings.append)

        self.click(self.point("transition", dissolve_id, "transition"))
        self.assertEqual(self.timeline.selected_item, ("transition", dissolve_id))
        self.drag_by("transition", dissolve_id, "transition", -0.25)
        self.assertAlmostEqual(
            self.timeline.project.get_video_clip("v1").transition_out.duration,
            1.25,
        )
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, initial)

        self.drag_to("video", "v1", "body", 9.6)
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips],
            ["v2", "v3", "v1"],
        )
        self.assertIsNone(self.timeline.project.get_video_clip("v1").transition_out)
        self.assertIsNotNone(
            self.timeline.project.get_video_clip("v2").transition_out,
        )
        self.assertTrue(warnings)
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, initial)
        self.assertEqual(
            self.timeline.project.video_clips[0].transition_out.id,
            initial.video_clips[0].transition_out.id,
        )

        self.timeline.select_item("video", "v2")
        self.assertTrue(self.timeline.delete_selected())
        self.assertEqual(
            [clip.id for clip in self.timeline.project.video_clips], ["v1", "v3"],
        )
        self.assertIsNone(self.timeline.project.video_clips[0].transition_out)
        self.assertIn("2", warnings[-1])
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, initial)
        self.assertEqual(self.timeline.selected_item, ("video", "v2"))
        self.timeline.undo_stack.redo()
        self.assertIsNone(self.timeline.selected_item)

        self.timeline.set_project(initial)
        self.timeline.select_item("transition", dissolve_id)
        self.assertTrue(self.timeline.delete_selected())
        self.assertIsNone(self.timeline.project.video_clips[0].transition_out)
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, initial)
        self.assertEqual(self.timeline.selected_item, ("transition", dissolve_id))

    def test_reorder_with_incompatible_fade_keeps_project_and_history(self) -> None:
        project = self.initial.set_dissolve("v2", 1).set_fades(
            fade_in=3.5, fade_out=0,
        )
        self.timeline.set_project(project)
        errors: list[str] = []
        self.timeline.edit_error.connect(errors.append)
        self.drag_to("video", "v1", "body", 9.5)
        self.assertEqual(self.timeline.project, project)
        self.assertEqual(self.timeline.undo_stack.count(), 0)
        self.assertIn("fade overlaps dissolve", errors[-1])

    def test_split_invalid_edits_and_failed_delete_are_atomic(self) -> None:
        initial = self.initial.set_dissolve("v1", 1)
        self.timeline.set_project(initial)
        errors: list[str] = []
        integration_errors: list[str] = []
        self.timeline.edit_error.connect(errors.append)
        self.timeline.error.connect(integration_errors.append)
        self.timeline.select_item("video", "v2")
        self.timeline.set_playhead(3.2)
        self.assertFalse(self.timeline.split_selected())
        self.assertEqual(self.timeline.project, initial)
        self.assertEqual(self.timeline.undo_stack.count(), 0)
        self.assertTrue(errors)
        self.assertEqual(integration_errors, errors)

        self.timeline.set_playhead(5)
        self.assertTrue(self.timeline.split_at_playhead())
        self.assertEqual(len(self.timeline.project.video_clips), 4)
        self.assertEqual(self.timeline.project.duration, initial.duration)
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, initial)
        self.timeline.undo_stack.redo()
        self.assertEqual(len(self.timeline.project.video_clips), 4)

        self.assertFalse(self.timeline.set_dissolve("v3", 1))
        self.assertIn("Last video clip", errors[-1])
        count = self.timeline.undo_stack.count()
        before = self.timeline.project
        self.drag_by("audio", "a1", "body", 10)
        self.assertEqual(self.timeline.project, before)
        self.assertEqual(self.timeline.undo_stack.count(), count)
        self.assertIn("ends after video", errors[-1])

        late_audio = replace(
            self.initial.audio_clips[0], start=10, source_in=0, source_out=2,
        )
        blocking = replace(self.initial, audio_clips=(late_audio,))
        self.timeline.set_project(blocking)
        self.timeline.select_item("video", "v3")
        self.assertFalse(self.timeline.delete_selected())
        self.assertEqual(self.timeline.project, blocking)
        self.assertEqual(self.timeline.undo_stack.count(), 0)
        self.assertIn("ends after video", errors[-1])
        self.assertEqual(integration_errors, errors)

    def test_ruler_seek_zoom_scroll_and_shared_save_history(self) -> None:
        seeks: list[float] = []
        changes: list[EditorProject] = []
        self.timeline.seek_requested.connect(seeks.append)
        self.timeline.project_changed.connect(changes.append)
        ruler = lambda seconds: self.timeline.mapFromScene(
            QPointF(self.scene_x(seconds), 15),
        )
        self.click(ruler(2))
        self.assertAlmostEqual(self.timeline.playhead, 2, places=1)
        self.assertAlmostEqual(seeks[-1], 2, places=1)
        self.drag(ruler(2), ruler(6))
        self.assertAlmostEqual(seeks[-1], 6, places=1)
        self.timeline.set_playhead(1)
        self.assertAlmostEqual(seeks[-1], 6, places=1)

        self.timeline.resize(360, 290)
        self.app.processEvents()
        width = self.rect("video", "v1").width()
        self.assertTrue(self.timeline.set_zoom(120))
        self.assertAlmostEqual(
            self.rect("video", "v1").width(), 2 * width, delta=2,
        )
        scroll = self.timeline.horizontalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        scroll.setValue(scroll.maximum() // 2)
        self.assertGreater(scroll.value(), 0)

        updated = self.timeline.project.set_export_preset(
            ExportPreset(resolution="720p", fps=24),
        )
        self.assertTrue(self.timeline.apply_project(updated, "Export preset"))
        self.assertEqual(changes[-1], updated)
        self.timeline.mark_clean()
        self.assertTrue(self.timeline.undo_stack.isClean())
        edited = self.timeline.project.replace_text_overlay(replace(
            self.timeline.project.text_overlays[0], text="Edited",
        ))
        self.assertTrue(self.timeline.apply_project(edited, "Edit title"))
        self.assertFalse(self.timeline.undo_stack.isClean())
        self.timeline.undo_stack.undo()
        self.assertTrue(self.timeline.undo_stack.isClean())
        self.assertEqual(self.timeline.project, updated)
        self.timeline.set_project(self.initial)
        self.assertEqual(self.timeline.undo_stack.count(), 0)
        self.assertTrue(self.timeline.undo_stack.isClean())
        self.assertEqual(self.timeline.project, self.initial)
        self.rect("text", "t1")
        self.assertTrue(self.timeline.set_project(
            updated, clear_history=False,
        ))
        self.assertEqual(self.timeline.undo_stack.count(), 1)
        self.timeline.undo_stack.undo()
        self.assertEqual(self.timeline.project, self.initial)

    def test_selection_clear_signal_uses_empty_strings(self) -> None:
        selections: list[tuple[str, str]] = []
        self.timeline.selection_changed.connect(
            lambda kind, item_id: selections.append((kind, item_id)),
        )
        self.click(self.point("audio", "a1"))
        self.assertEqual(selections[-1], ("audio", "a1"))
        self.timeline.delete_selected()
        self.assertEqual(selections[-1], ("", ""))
        self.timeline.undo_stack.undo()
        self.assertEqual(selections[-1], ("audio", "a1"))


if __name__ == "__main__":
    unittest.main()
