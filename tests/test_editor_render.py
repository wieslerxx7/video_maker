"""Small end-to-end renders made solely from generated FFmpeg test sources."""
from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsRectItem

from app.core.editor_project import EditorProject, VideoClip, probe_media
from app.core.editor_render import (
    EditorRenderError,
    EditorRenderWorker,
    RenderCancelled,
    render_project,
)
from app.core.ffmpeg_utils import no_window_kwargs
from app.widgets.editor_timeline import EditorTimeline

ROOT = Path(__file__).resolve().parents[1]
FFMPEG = ROOT / "vendor" / "ffmpeg" / "bin" / "ffmpeg.exe"
FFPROBE = ROOT / "vendor" / "ffmpeg" / "bin" / "ffprobe.exe"


def _run(*args: str | Path, timeout: int = 45) -> bytes:
    result = subprocess.run(
        [str(arg) for arg in args], capture_output=True, timeout=timeout,
        **no_window_kwargs(),
    )
    if result.returncode:
        raise AssertionError(
            f"Command failed ({result.returncode}):\n"
            f"{result.stderr.decode('utf-8', errors='replace')[-3000:]}"
        )
    return result.stdout


def _probe(path: Path) -> dict:
    return json.loads(_run(
        FFPROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json", path
    ))


def _frame(path: Path, at: float) -> tuple[int, int, bytes]:
    video = next(
        stream for stream in _probe(path)["streams"]
        if stream["codec_type"] == "video"
    )
    width, height = video["width"], video["height"]
    pixels = _run(
        FFMPEG, "-hide_banner", "-loglevel", "error", "-ss", str(at), "-i", path,
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    )
    if len(pixels) != width * height * 3:
        raise AssertionError(f"No frame at {at}s in {path}")
    return width, height, pixels


def _pixel(frame: tuple[int, int, bytes], x: float = 0.5, y: float = 0.5) -> tuple[int, ...]:
    width, height, pixels = frame
    offset = (int(y * (height - 1)) * width + int(x * (width - 1))) * 3
    return tuple(pixels[offset:offset + 3])


def _samples(path: Path, at: float, length: float = 0.16) -> tuple[int, ...]:
    raw = _run(
        FFMPEG, "-hide_banner", "-loglevel", "error", "-ss", str(at), "-i", path,
        "-map", "0:a:0", "-t", str(length), "-ac", "1", "-ar", "8000",
        "-f", "s16le", "pipe:1",
    )
    return struct.unpack(f"<{len(raw) // 2}h", raw)


def _tone(samples: tuple[int, ...], frequency: int) -> float:
    if not samples:
        return 0
    angle = 2 * math.pi * frequency / 8000
    cosine = sum(sample * math.cos(angle * index) for index, sample in enumerate(samples))
    sine = sum(sample * math.sin(angle * index) for index, sample in enumerate(samples))
    return math.hypot(cosine, sine) / len(samples)


def _rms(samples: tuple[int, ...]) -> float:
    return math.sqrt(sum(sample * sample for sample in samples) / max(len(samples), 1))


class EditorRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not FFMPEG.is_file() or not FFPROBE.is_file():
            raise unittest.SkipTest("The vendored FFmpeg/FFprobe are required")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.application = QApplication.instance() or QApplication([])
        cls.root = ROOT / f".editor-render-fixtures-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(shutil.rmtree, cls.root, ignore_errors=True)
        cls.red = cls.root / "红色 素材.mp4"
        red_for_probe = cls.root / "red.mp4"
        cls.blue = cls.root / "blue portrait.mp4"
        cls.green = cls.root / "green.mp4"
        cls.music = cls.root / "music.m4a"
        cls._video(red_for_probe, "red", "160x90", 30, 1.6, 440, 0.8)
        cls._video(cls.blue, "blue", "120x160", 15, 1.4)
        cls._video(cls.green, "green", "160x90", 24, 1.5, 660, 1.5)
        _run(
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=2",
            "-c:a", "aac", cls.music,
        )
        cls.sources = {
            name: probe_media(path, str(FFPROBE))
            for name, path in (
                ("red", red_for_probe), ("blue", cls.blue),
                ("green", cls.green), ("music", cls.music),
            )
        }
        red_for_probe.rename(cls.red)
        cls.sources["red"] = replace(cls.sources["red"], path=cls.red)

    @classmethod
    def _video(
        cls, path: Path, color: str, dimensions: str, fps: int,
        duration: float, frequency: int | None = None,
        audio_duration: float | None = None,
    ) -> None:
        command = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
            "-i", f"color=c={color}:s={dimensions}:r={fps}:d={duration}",
        ]
        if frequency:
            command += [
                "-f", "lavfi", "-i",
                f"sine=frequency={frequency}:sample_rate=48000:"
                f"duration={audio_duration}",
            ]
        command += [
            "-map", "0:v:0", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p",
        ]
        if frequency:
            command += ["-map", "1:a:0", "-c:a", "aac"]
        command.append(path)
        _run(*command)

    def project(self) -> EditorProject:
        return EditorProject(media=tuple(self.sources.values()))

    def output(self, suffix: str) -> Path:
        return self.root / f"{self._testMethodName}-{suffix}.mp4"

    def assert_duration(self, path: Path, expected: float) -> None:
        self.assertAlmostEqual(
            float(_probe(path)["format"]["duration"]), expected, delta=0.09
        )

    def assert_clean(self, path: Path) -> None:
        self.assertEqual(list(path.parent.glob(f".{path.stem}.render-*")), [])

    def test_dragging_second_video_to_front_changes_exported_frame_order(self) -> None:
        project = self.project()
        project, red = project.add_video(self.sources["red"].id, source_out=0.6)
        project, blue = project.add_video(self.sources["blue"].id, source_out=0.6)
        timeline = EditorTimeline(project)
        timeline.resize(700, 300)
        timeline.show()
        self.application.processEvents()
        try:
            def clip_center(clip_id: str):
                item = next(
                    item for item in timeline.scene().items()
                    if isinstance(item, QGraphicsRectItem)
                    and item.data(0) == ("video", clip_id, "body")
                )
                return timeline.mapFromScene(item.sceneBoundingRect().center())

            target = timeline.viewport()
            QTest.mousePress(
                target, Qt.MouseButton.LeftButton, pos=clip_center(blue.id),
            )
            QTest.mouseMove(target, pos=clip_center(red.id))
            QTest.mouseRelease(
                target, Qt.MouseButton.LeftButton, pos=clip_center(red.id),
            )
            self.application.processEvents()
            self.assertEqual(
                [clip.id for clip in timeline.project.video_clips],
                [blue.id, red.id],
            )
            output = self.output("reordered")
            render_project(timeline.project, output, preview_size=(160, 90))
            self.assert_duration(output, 1.2)
            self.assertGreater(_pixel(_frame(output, 0.2))[2], 190)
            self.assertGreater(_pixel(_frame(output, 0.9))[0], 190)
            self.assert_clean(output)
        finally:
            timeline.close()

    def test_hard_cut_speed_pitch_unicode_source_and_short_audio_padding(self) -> None:
        project = self.project()
        project, _ = project.add_video(
            self.sources["red"].id, source_in=0.2, source_out=1.4, speed=2
        )
        project, _ = project.add_video(
            self.sources["blue"].id, source_in=0.2, source_out=1.0
        )
        project, _ = project.add_video(
            self.sources["red"].id, source_in=1.0, source_out=1.4
        )
        self.assertLess(
            self.sources["red"].audio_duration, project.video_clips[0].source_out
        )
        path = self.output("cut")
        self.assertEqual(render_project(project, path, preview_size=(160, 90)), path)
        data = _probe(path)
        self.assertEqual(
            (data["streams"][0]["codec_name"], data["streams"][0]["width"],
             data["streams"][0]["height"], data["streams"][0]["r_frame_rate"]),
            ("h264", 160, 90, "30/1"),
        )
        self.assertIn("aac", [stream["codec_name"] for stream in data["streams"]])
        self.assert_duration(path, project.duration)
        self.assertGreater(_pixel(_frame(path, 0.5))[0], 200)
        self.assertGreater(_pixel(_frame(path, 0.7))[2], 200)
        self.assertGreater(_pixel(_frame(path, 1.55))[0], 200)
        active = _samples(path, 0.1)
        self.assertGreater(_tone(active, 440), 300)
        self.assertGreater(_tone(active, 440), 3 * _tone(active, 880))
        self.assertLess(_rms(_samples(path, 0.43)), 100)
        self.assertLess(_rms(_samples(path, 0.9)), 100)
        self.assertLess(_rms(_samples(path, 1.55)), 100)
        self.assert_clean(path)

    def test_default_export_1080p_and_half_speed_audio(self) -> None:
        project = self.project()
        project, _ = project.add_video(
            self.sources["red"].id, source_out=0.3, speed=0.5
        )
        path = self.output("full")
        render_project(project, path)
        streams = _probe(path)["streams"]
        video = next(stream for stream in streams if stream["codec_type"] == "video")
        audio = next(stream for stream in streams if stream["codec_type"] == "audio")
        self.assertEqual(
            (video["width"], video["height"], video["r_frame_rate"],
             video["codec_name"], video["pix_fmt"], audio["codec_name"]),
            (1920, 1080, "30/1", "h264", "yuv420p", "aac"),
        )
        self.assert_duration(path, project.duration)
        self.assertGreater(_pixel(_frame(path, 0.3))[0], 200)
        samples = _samples(path, 0.2)
        self.assertGreater(_tone(samples, 440), 300)
        self.assertGreater(_tone(samples, 440), 3 * _tone(samples, 220))
        self.assert_clean(path)

    def test_consecutive_dissolves_mixed_fps_portrait_silence_and_fades(self) -> None:
        project = self.project()
        project, first = project.add_video(
            self.sources["blue"].id, source_out=1.2
        )
        project, middle = project.add_video(
            self.sources["red"].id, source_out=1.2
        )
        project, _ = project.add_video(
            self.sources["green"].id, source_out=1.2
        )
        project = project.set_dissolve(first.id, 0.3)
        project = project.set_dissolve(middle.id, 0.4)
        project = project.set_fades(fade_in=0.2, fade_out=0.2)
        path = self.output("transitions")
        render_project(project, path, preview_size=(90, 160))
        video = next(s for s in _probe(path)["streams"] if s["codec_type"] == "video")
        self.assertEqual((video["width"], video["height"], video["r_frame_rate"]),
                         (90, 160, "30/1"))
        self.assert_duration(path, project.duration)
        self.assertGreater(_pixel(_frame(path, 0.5))[2], 200)
        first_mix = _pixel(_frame(path, 1.05))
        self.assertGreater(first_mix[0], 35)
        self.assertGreater(first_mix[2], 35)
        self.assertGreater(_pixel(_frame(path, 1.45))[0], 190)
        second_mix = _pixel(_frame(path, 1.9))
        self.assertGreater(second_mix[0], 35)
        self.assertGreater(second_mix[1], 20)
        self.assertGreater(_pixel(_frame(path, 2.4))[1], 80)
        self.assertLess(sum(_pixel(_frame(path, 0))), 25)
        self.assertLess(
            sum(_pixel(_frame(path, project.duration - 0.04))),
            sum(_pixel(_frame(path, 2.4))) / 2,
        )
        self.assertLess(_rms(_samples(path, 0.3)), 100)
        self.assertGreater(_tone(_samples(path, 1.3), 440), 300)
        self.assertGreater(_tone(_samples(path, 2.35), 660), 300)
        self.assert_clean(path)

    def test_timed_title_audio_mix_volumes_and_preview_parity(self) -> None:
        project = self.project()
        project, _ = project.add_video(self.sources["red"].id, source_out=1.0)
        project, _ = project.add_video(self.sources["blue"].id, source_out=1.2)
        music = self.sources["music"].id
        project, _ = project.add_audio(
            music, start=0.2, source_in=0.1, source_out=0.4, volume=0.4
        )
        project, _ = project.add_audio(
            music, start=1.2, source_in=0, source_out=0.35, volume=0.25
        )
        project, _ = project.add_audio(
            music, start=1.65, source_in=0.5, source_out=0.85, volume=1
        )
        project, _ = project.add_text(
            "TITLE\nTEST", start=0.3, end=0.8, x=0.5, y=0.5,
            font_size=240, color="#FFFFFF",
        )
        small, large = self.output("small"), self.output("large")
        render_project(project, small, preview_size=(160, 90))
        render_project(project, large, preview_size=(320, 180))
        for path, size in ((small, (160, 90)), (large, (320, 180))):
            self.assert_duration(path, project.duration)
            video = next(
                stream for stream in _probe(path)["streams"]
                if stream["codec_type"] == "video"
            )
            self.assertEqual((video["width"], video["height"]), size)
            frame = _frame(path, 0.5)
            white = sum(
                frame[2][index] > 170
                and frame[2][index + 1] > 170
                and frame[2][index + 2] > 170
                for index in range(0, len(frame[2]), 3)
            )
            self.assertGreater(white, 15)
            self.assertGreater(_pixel(_frame(path, 1.3))[2], 200)
            self.assert_clean(path)
        self.assertLess(
            sum(
                abs(a - b) for a, b in zip(
                    _pixel(_frame(small, 0.9)), _pixel(_frame(large, 0.9))
                )
            ), 40,
        )
        mixed = _samples(small, 0.22)
        self.assertGreater(_tone(mixed, 440), 200)
        self.assertGreater(_tone(mixed, 880), 100)
        self.assertLess(_tone(_samples(small, 0.62), 880), 75)
        quiet = _tone(_samples(small, 1.28), 880)
        loud = _tone(_samples(small, 1.72), 880)
        self.assertGreater(loud, 2.2 * quiet)
        self.assertGreater(quiet, 80)
        self.assertAlmostEqual(
            _tone(_samples(large, 1.72), 880), loud, delta=loud * 0.16
        )

    def test_cjk_title_is_legible_or_reports_missing_glyphs(self) -> None:
        project = self.project()
        project, _ = project.add_video(self.sources["red"].id, source_out=0.8)
        project, _ = project.add_text(
            "中文", start=0.15, end=0.65, x=0.5, y=0.5, font_size=320
        )
        path = self.output("cjk")
        try:
            render_project(project, path, preview_size=(160, 90))
        except EditorRenderError as exc:
            if self.application.platformName() == "windows":
                self.fail(f"Windows Qt should render real CJK glyphs: {exc}")
            self.assertIn("usable CJK glyphs", str(exc))
            self.assertFalse(path.exists())
        else:
            self.assert_duration(path, project.duration)
            frame = _frame(path, 0.35)
            width, _, pixels = frame
            white = [
                (index // 3 % width, index // 3 // width)
                for index in range(0, len(pixels), 3)
                if min(pixels[index:index + 3]) > 170
            ]
            self.assertGreater(len(white), 50)
            middle = (min(x for x, _ in white) + max(x for x, _ in white)) // 2
            shapes = []
            for points in (
                [(x, y) for x, y in white if x <= middle],
                [(x, y) for x, y in white if x > middle],
            ):
                self.assertGreater(len(points), 20)
                left, top = min(x for x, _ in points), min(y for _, y in points)
                shapes.append({(x - left, y - top) for x, y in points})
            self.assertNotEqual(*shapes)
            for time_point in (0.1, 0.72):
                pixels = _frame(path, time_point)[2]
                self.assertFalse(any(
                    min(pixels[index:index + 3]) > 170
                    for index in range(0, len(pixels), 3)
                ))
        self.assert_clean(path)

        worker_path = self.output("cjk-worker")
        worker = EditorRenderWorker(
            project, str(FFMPEG), str(worker_path), preview=True
        )
        successes: list[str] = []
        failures: list[str] = []
        worker.finished_ok.connect(successes.append)
        worker.failed.connect(failures.append)
        worker.start()
        self.assertTrue(worker.wait(45000))
        self.application.processEvents()
        if path.exists():
            self.assertEqual(successes, [str(worker_path)])
            self.assertEqual(failures, [])
        else:
            self.assertEqual(successes, [])
            self.assertEqual(len(failures), 1)
            self.assertIn("usable CJK glyphs", failures[0])
            self.assertFalse(worker_path.exists())
        self.assert_clean(worker_path)

    def test_rejects_output_overwrite_and_surfaces_ffmpeg_stderr(self) -> None:
        project = self.project()
        project, _ = project.add_video(self.sources["red"].id, source_out=0.8)
        source_bytes = self.red.read_bytes()
        with self.assertRaisesRegex(EditorRenderError, "input media"):
            render_project(project, self.red, preview_size=(160, 90))
        self.assertEqual(self.red.read_bytes(), source_bytes)
        existing = self.output("existing")
        existing.write_bytes(b"existing output")
        with self.assertRaisesRegex(EditorRenderError, "already exists"):
            render_project(project, existing, preview_size=(160, 90))
        self.assertEqual(existing.read_bytes(), b"existing output")
        raced = self.output("race")

        def claim_destination(message: str) -> None:
            if message == "Rendering media":
                raced.write_bytes(b"another writer's output")

        with self.assertRaisesRegex(EditorRenderError, "already exists"):
            render_project(
                project, raced, preview_size=(160, 90),
                status=claim_destination,
            )
        self.assertEqual(raced.read_bytes(), b"another writer's output")
        self.assert_clean(raced)
        with self.assertRaisesRegex(EditorRenderError, "positive even"):
            render_project(project, self.output("odd"), preview_size=(159, 90))
        with self.assertRaisesRegex(EditorRenderError, "directory does not exist"):
            render_project(
                project, self.root / "missing" / "out.mp4", preview_size=(160, 90)
            )
        broken = self.root / "broken.mp4"
        broken.write_bytes(b"not a movie")
        info = replace(self.sources["red"], path=broken)
        bad_project = EditorProject(
            media=(info,),
            video_clips=(VideoClip(info.id, source_in=0, source_out=0.6),),
        )
        failed = self.output("failed")
        with self.assertRaises(EditorRenderError) as error:
            render_project(bad_project, failed, preview_size=(160, 90))
        self.assertIn("FFmpeg render failed (exit code", str(error.exception))
        self.assertIn("Invalid data", str(error.exception))
        self.assertFalse(failed.exists())
        self.assert_clean(failed)

    def test_cancellation_and_worker_signals_leave_no_partial_output(self) -> None:
        project = self.project()
        project, _ = project.add_video(self.sources["red"].id, source_out=1.4)
        project, _ = project.add_video(self.sources["blue"].id, source_out=1.2)
        cancelled = threading.Event()
        output = self.output("cancel-sync")

        def cancel_after_launch(message: str) -> None:
            if message == "Rendering media":
                cancelled.set()
                time.sleep(0.15)

        with self.assertRaises(RenderCancelled):
            render_project(
                project, output, preview_size=(640, 360),
                status=cancel_after_launch, cancel_event=cancelled,
            )
        self.assertFalse(output.exists())
        self.assert_clean(output)

        completed = self.output("worker-ok")
        worker = EditorRenderWorker(
            project, str(FFMPEG), str(completed), preview=True
        )
        statuses: list[str] = []
        percentages: list[int] = []
        successes: list[str] = []
        failures: list[str] = []
        worker.status.connect(statuses.append)
        worker.progress.connect(percentages.append)
        worker.finished_ok.connect(successes.append)
        worker.failed.connect(failures.append)
        worker.start()
        self.assertTrue(worker.wait(45000))
        self.application.processEvents()
        self.assertEqual(successes, [str(completed)])
        self.assertEqual(failures, [])
        self.assertIn("Rendering media", statuses)
        self.assertEqual(percentages[0], 0)
        self.assertEqual(percentages[-1], 100)
        video = next(
            stream for stream in _probe(completed)["streams"]
            if stream["codec_type"] == "video"
        )
        self.assertEqual((video["width"], video["height"]), (640, 360))
        self.assert_duration(completed, project.duration)
        self.assert_clean(completed)

        protected = self.output("worker-existing")
        protected.write_bytes(b"keep")
        worker = EditorRenderWorker(project, str(FFMPEG), str(protected))
        failures = []
        worker.failed.connect(failures.append)
        worker.start()
        self.assertTrue(worker.wait(45000))
        self.application.processEvents()
        self.assertEqual(len(failures), 1)
        self.assertIn("already exists", failures[0])
        self.assertEqual(protected.read_bytes(), b"keep")

        stopped = self.output("worker-cancel")
        worker = EditorRenderWorker(project, str(FFMPEG), str(stopped), preview=True)
        notifications: list[str] = []
        worker.cancelled.connect(lambda: notifications.append("cancelled"))
        worker.failed.connect(lambda message: notifications.append(message))
        worker.start()
        worker.cancel()
        self.assertTrue(worker.wait(45000))
        self.application.processEvents()
        self.assertEqual(notifications, ["cancelled"])
        self.assertFalse(stopped.exists())
        self.assert_clean(stopped)


if __name__ == "__main__":
    unittest.main()
