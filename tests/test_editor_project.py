"""Contract tests for the standalone multi-source editor project model."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from app.core.editor_project import (
    AudioClip,
    EditorProject,
    ExportPreset,
    MediaProbeError,
    MediaRelinkError,
    MissingMediaError,
    ProjectValidationError,
    TextOverlay,
    VideoClip,
    probe_media,
)


ROOT = Path(__file__).resolve().parents[1]


def video_metadata(
    *, duration: float = 10, video_duration: float | None = None,
    width: int = 1920, height: int = 1080, audio: bool = False,
    rotation: int | None = None, tags_rotation: str | None = None,
    rate: str = "30000/1001",
) -> dict:
    video = {
        "index": 0, "codec_type": "video", "codec_name": "h264",
        "width": width, "height": height,
        "duration": str(video_duration if video_duration is not None else duration),
        "avg_frame_rate": rate, "r_frame_rate": "30/1",
    }
    if rotation is not None:
        video["side_data_list"] = [{"rotation": rotation}]
    if tags_rotation is not None:
        video["tags"] = {"rotate": tags_rotation}
    streams = [video]
    if audio:
        streams.append({
            "index": 1, "codec_type": "audio", "codec_name": "aac",
            "duration": str(duration), "sample_rate": "48000", "channels": 2,
        })
    return {"format": {"duration": str(duration)}, "streams": streams}


def audio_metadata(*, duration: float = 10, cover: bool = False) -> dict:
    streams = [{
        "index": 1 if cover else 0,
        "codec_type": "audio", "codec_name": "mp3",
        "duration": str(duration), "sample_rate": "44100", "channels": 2,
    }]
    if cover:
        streams.insert(0, {
            "index": 0, "codec_type": "video", "codec_name": "mjpeg",
            "disposition": {"attached_pic": 1}, "width": 600, "height": 600,
        })
    return {"format": {"duration": str(duration)}, "streams": streams}


class EditorProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.probes: dict[Path, dict] = {}
        mock_run = patch(
            "app.core.editor_project.subprocess.run", side_effect=self._run_probe
        )
        self.run_probe = mock_run.start()
        self.addCleanup(mock_run.stop)

    def _run_probe(self, command: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.assertEqual(command[1:4], ["-v", "error", "-show_format"])
        self.assertEqual(command[4:7], ["-show_streams", "-of", "json"])
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["timeout"], 30)
        return subprocess.CompletedProcess(
            command, 0, json.dumps(self.probes[Path(command[-1])]), ""
        )

    def source(self, name: str, metadata: dict) -> Path:
        path = self.root / "assets" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"mocked ffprobe input")
        self.probes[path] = metadata
        return path

    def timeline(self):
        project = EditorProject()
        project, video_a = project.import_media(
            self.source("a.mp4", video_metadata(audio=True)), "ffprobe"
        )
        project, video_b = project.import_media(
            self.source("b.mp4", video_metadata()), "ffprobe"
        )
        project, video_c = project.import_media(
            self.source("c.mp4", video_metadata()), "ffprobe"
        )
        project, song = project.import_media(
            self.source("song.mp3", audio_metadata()), "ffprobe"
        )
        project, voice = project.import_media(
            self.source("voice.mp3", audio_metadata()), "ffprobe"
        )
        project, first = project.add_video(
            video_a.id, source_in=1, source_out=5
        )  # 4 seconds
        project, middle = project.add_video(
            video_b.id, source_in=2, source_out=8, speed=2
        )  # 3 seconds
        project, last = project.add_video(
            video_c.id, source_out=2
        )  # 2 seconds
        project = project.set_dissolve(first.id, 1)
        project = project.set_dissolve(middle.id, 1)
        project = project.set_fades(fade_in=0.75, fade_out=0.5)
        return project, (first, middle, last), (song, voice)

    def test_strict_probe_reports_display_orientation_and_mixed_streams(self) -> None:
        phone = self.source(
            "phone.mp4",
            video_metadata(
                duration=6, video_duration=5.9, width=1920, height=1080,
                audio=True, rotation=-90, tags_rotation="0",
            ),
        )
        with patch(
            "app.core.editor_project.no_window_kwargs",
            return_value={"creationflags": 17},
        ):
            info = probe_media(phone, "ffprobe")
        self.assertEqual(self.run_probe.call_args.kwargs["creationflags"], 17)
        self.assertEqual((info.width, info.height, info.rotation), (1080, 1920, 270))
        self.assertAlmostEqual(info.frame_rate, 30000 / 1001)
        self.assertEqual((info.video_duration, info.audio_duration), (5.9, 6))
        self.assertEqual((info.video_stream_index, info.audio_stream_index), (0, 1))
        self.assertEqual((info.audio_sample_rate, info.audio_channels), (48000, 2))
        music = probe_media(
            self.source("cover.mp3", audio_metadata(cover=True)), "ffprobe"
        )
        self.assertFalse(music.has_video)
        self.assertTrue(music.has_audio)
        self.assertIsNone(music.width)

        project = EditorProject(media=(info,))
        project, _ = project.add_video(info.id)
        self.assertEqual(
            (project.export_settings.format, project.export_settings.width,
             project.export_settings.height, project.export_settings.fps),
            ("mp4", 1080, 1920, 30),
        )
        with self.assertRaisesRegex(ProjectValidationError, "exceeds source"):
            project.add_video(info.id, source_out=6)

        tagged = probe_media(
            self.source(
                "tag.mp4", video_metadata(width=1920, height=1080, tags_rotation="90")
            ), "ffprobe",
        )
        self.assertEqual((tagged.width, tagged.height, tagged.rotation), (1080, 1920, 90))

    def test_timeline_math_independent_audio_and_composition_fades(self) -> None:
        project, clips, audio = self.timeline()
        project, first_audio = project.add_audio(
            audio[0].id, start=1, source_in=2, source_out=5, volume=0.5
        )
        project, second_audio = project.add_audio(
            audio[1].id, start=2, source_in=1, source_out=4, volume=1.5
        )
        project, overlay = project.add_text("你好", start=4, end=6, x=0.2, y=0.8)
        self.assertEqual(len(project.video_clips), 3)
        self.assertEqual(
            [(p.start, p.end, p.incoming_overlap, p.outgoing_overlap)
             for p in project.video_placements],
            [(0, 4, 0, 1), (3, 6, 1, 1), (5, 7, 1, 0)],
        )
        self.assertEqual(project.duration, 7)
        self.assertEqual((first_audio.end, second_audio.end), (4, 5))
        self.assertEqual((overlay.start, overlay.end), (4, 6))
        self.assertEqual((project.fade_in, project.fade_out), (0.75, 0.5))
        self.assertEqual(project.video_clips[0].media_id, clips[0].media_id)

    def test_split_uses_playhead_and_speed_and_keeps_boundary_ids(self) -> None:
        project, clips, _ = self.timeline()
        original_transition = project.get_video_clip(clips[1].id).transition_out
        after, right = project.split_clip(clips[1].id, playhead=4.5)
        left = after.get_video_clip(clips[1].id)
        self.assertEqual((left.source_in, left.source_out), (2, 5))
        self.assertEqual((right.source_in, right.source_out), (5, 8))
        self.assertNotEqual(right.id, clips[1].id)
        self.assertIsNone(left.transition_out)
        self.assertEqual(right.transition_out.id, original_transition.id)
        self.assertEqual(
            [(place.start, place.end) for place in after.video_placements],
            [(0, 4), (3, 4.5), (4.5, 6), (5, 7)],
        )
        self.assertEqual(after.duration, project.duration)
        self.assertEqual((after.fade_in, after.fade_out), (0.75, 0.5))
        self.assertEqual(len(project.video_clips), 3)
        for invalid_playhead in (3, 3.25, 5.75, 6):
            with self.subTest(playhead=invalid_playhead):
                with self.assertRaises(ProjectValidationError):
                    project.split_clip(clips[1].id, invalid_playhead)

    def test_invalid_dissolve_or_fade_overlaps_are_rejected(self) -> None:
        project, (first, middle, last), _ = self.timeline()
        with self.assertRaisesRegex(ProjectValidationError, "overlap"):
            project.set_dissolve(first.id, 3)
        with self.assertRaisesRegex(ProjectValidationError, "overlap"):
            project.set_dissolve(middle.id, 2.5)
        with self.assertRaisesRegex(ProjectValidationError, "fade overlaps dissolve"):
            project.set_fades(fade_in=3.5, fade_out=0)
        with self.assertRaisesRegex(ProjectValidationError, "fade overlaps dissolve"):
            project.set_fades(fade_in=0, fade_out=1.5)
        with self.assertRaisesRegex(ProjectValidationError, "fades overlap"):
            project.set_fades(fade_in=4, fade_out=4)
        with self.assertRaisesRegex(ProjectValidationError, "Last video"):
            project.set_dissolve(last.id, 0.5)
        with self.assertRaises(ProjectValidationError):
            project.set_dissolve(first.id, 0)
        updated = project.set_dissolve(first.id, 0.5)
        self.assertEqual(
            updated.video_clips[0].transition_out.id,
            project.video_clips[0].transition_out.id,
        )
        self.assertEqual(project.duration, 7)
        with self.assertRaisesRegex(ProjectValidationError, "preceding dissolve"):
            project.add_video(first.media_id, source_out=1, index=1)
        with self.assertRaisesRegex(ProjectValidationError, "incoming dissolve"):
            project.remove_video_clip(middle.id)

    def test_dissolves_cannot_exhaust_end_or_middle_clip(self) -> None:
        info = probe_media(
            self.source("boundary.mp4", video_metadata()), "ffprobe"
        )
        for first_length, second_length in ((2, 3), (3, 2)):
            with self.subTest(first=first_length, second=second_length):
                project = EditorProject(media=(info,))
                project, first = project.add_video(info.id, source_out=first_length)
                project, _ = project.add_video(info.id, source_out=second_length)
                with self.assertRaisesRegex(ProjectValidationError, "exhaust"):
                    project.set_dissolve(first.id, 2)

        project = EditorProject(media=(info,))
        project, first = project.add_video(info.id, source_out=2)
        project, _ = project.add_video(info.id, source_out=3)
        with self.assertRaisesRegex(ProjectValidationError, "exhaust"):
            project.set_dissolve(first.id, 2 - 5e-8)
        self.assertEqual(project.set_dissolve(first.id, 2 - 1e-5).duration, 3.00001)

        middle_project = EditorProject(media=(info,))
        middle_project, first = middle_project.add_video(info.id, source_out=2)
        middle_project, middle = middle_project.add_video(info.id, source_out=3)
        middle_project, _ = middle_project.add_video(info.id, source_out=4)
        middle_project = middle_project.set_dissolve(first.id, 1)
        with self.assertRaisesRegex(ProjectValidationError, "exhaust"):
            middle_project.set_dissolve(middle.id, 2)

    def test_invalid_trim_speed_volume_text_and_track_bounds(self) -> None:
        project, (first, _, _), audio = self.timeline()
        for invalid in (0.49, 2.01, float("nan"), True):
            with self.subTest(speed=invalid):
                with self.assertRaises(ProjectValidationError):
                    project.replace_video_clip(replace(first, speed=invalid))
        for invalid in (-1, 2.1, float("inf")):
            with self.subTest(volume=invalid):
                with self.assertRaises(ProjectValidationError):
                    project.add_audio(
                        audio[0].id, start=0, source_out=1, volume=invalid
                    )
        with self.assertRaises(ProjectValidationError):
            VideoClip(media_id=first.media_id, source_in=1, source_out=1)
        with self.assertRaisesRegex(ProjectValidationError, "exceeds source"):
            project.add_video(first.media_id, source_out=11)
        with self.assertRaisesRegex(ProjectValidationError, "ends after video"):
            project.add_audio(audio[0].id, start=6, source_out=2)
        with self.assertRaisesRegex(ProjectValidationError, "ends after video"):
            project.add_text("late", start=6, end=8)
        with self.assertRaises(ProjectValidationError):
            TextOverlay(text="  ", start=0, end=1)
        with self.assertRaises(ProjectValidationError):
            TextOverlay(text="caption", start=0, end=1, color="red")
        with self.assertRaises(ProjectValidationError):
            AudioClip(media_id=audio[0].id, source_in=0, source_out=1, start=-1)
        with self.assertRaises(ProjectValidationError):
            project.set_fades(fade_in=float("nan"), fade_out=0)
        self.assertEqual((project.fade_in, project.fade_out), (0.75, 0.5))

    def test_round_trip_relative_paths_from_another_working_directory(self) -> None:
        project, clips, audio = self.timeline()
        project, _ = project.add_audio(audio[0].id, start=1, source_out=3)
        project, _ = project.add_text("手动文字\n第二行", start=1, end=2)
        project = project.set_export_preset(
            ExportPreset(resolution="720p", fps=24, orientation="portrait")
        )
        destination = self.root / "projects" / "session.json"
        project.save(destination)
        raw = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 1)
        self.assertTrue(raw["media"])
        self.assertTrue(all(not Path(item["path"]).is_absolute() for item in raw["media"]))
        self.assertEqual(raw["fade_in"], 0.75)
        self.assertEqual(raw["export_preset"]["resolution"], "720p")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        previous = Path.cwd()
        try:
            os.chdir(elsewhere)
            reloaded = EditorProject.load(destination, "ffprobe")
        finally:
            os.chdir(previous)
        self.assertEqual(reloaded, project)
        self.assertEqual(
            (reloaded.export_settings.width, reloaded.export_settings.height,
             reloaded.export_settings.fps), (720, 1280, 24),
        )
        self.assertEqual(
            reloaded.video_clips[0].id, clips[0].id,
        )
        self.assertEqual(reloaded.text_overlays[0].text, "手动文字\n第二行")

    def test_missing_media_requires_explicit_atomic_relink(self) -> None:
        project, clips, _ = self.timeline()
        destination = self.root / "edit.json"
        project.save(destination)
        old_path = project.get_media(clips[0].media_id).path
        old_path.unlink()
        with self.assertRaises(MissingMediaError) as missing:
            EditorProject.load(destination, "ffprobe")
        self.assertEqual(missing.exception.missing, {clips[0].media_id: old_path})
        unresolved = EditorProject.load(
            destination, "ffprobe", allow_missing_media=True
        )
        self.assertEqual(unresolved.duration, 7)
        self.assertEqual(unresolved.missing_media, {clips[0].media_id: old_path})
        with self.assertRaises(MissingMediaError):
            unresolved.validate()
        with self.assertRaises(MissingMediaError):
            unresolved.save(self.root / "invalid.json")
        replacement_audio = self.source("wrong.mp3", audio_metadata())
        with self.assertRaisesRegex(MediaRelinkError, "without video"):
            unresolved.relink_media(clips[0].media_id, replacement_audio, "ffprobe")
        replacement_short = self.source("short.mp4", video_metadata(duration=4))
        with self.assertRaisesRegex(MediaRelinkError, "exceeds source"):
            unresolved.relink_media(clips[0].media_id, replacement_short, "ffprobe")
        replacement = self.source(
            "replacement.mp4", video_metadata(duration=8, width=1080, height=1920)
        )
        fixed = unresolved.relink_media(clips[0].media_id, replacement, "ffprobe")
        self.assertEqual(unresolved.missing_media, {clips[0].media_id: old_path})
        self.assertEqual(fixed.missing_media, {})
        self.assertEqual(fixed.get_media(clips[0].media_id).path, replacement)
        self.assertEqual(fixed.export_settings.width, 1080)
        fixed.save(destination)
        self.assertEqual(EditorProject.load(destination, "ffprobe"), fixed)

    def test_probe_rejects_bad_metadata_and_accepts_explicit_stream_duration(self) -> None:
        asset = self.source("problem.bin", video_metadata())
        errors = [
            {"format": {"duration": "0"}, "streams": video_metadata()["streams"]},
            {"format": {"duration": "5"}, "streams": [{"codec_type": "data"}]},
            {"format": {"duration": "5"}, "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "unknown",
                 "width": 640, "height": 480},
            ]},
            video_metadata(rate="invalid fps"),
            video_metadata(audio=True, width=0),
        ]
        errors[-1]["streams"][1]["sample_rate"] = "0"
        for data in errors:
            with self.subTest(data=data):
                self.probes[asset] = data
                with self.assertRaises(MediaProbeError):
                    probe_media(asset, "ffprobe")
        self.probes[asset] = video_metadata()
        self.probes[asset]["format"].pop("duration")
        self.assertEqual(probe_media(asset, "ffprobe").duration, 10)
        self.probes[asset]["streams"][0].pop("duration")
        with self.assertRaisesRegex(MediaProbeError, "positive duration"):
            probe_media(asset, "ffprobe")
        mixed = video_metadata(audio=True)
        mixed["format"].pop("duration")
        mixed["streams"][0].pop("duration")
        self.probes[asset] = mixed
        with self.assertRaisesRegex(MediaProbeError, "video duration"):
            probe_media(asset, "ffprobe")
        self.probes[asset] = video_metadata(rate="0/1")
        self.assertEqual(probe_media(asset, "ffprobe").frame_rate, 30)
        self.probes[asset] = video_metadata(rate="0/0")
        self.probes[asset]["streams"][0]["r_frame_rate"] = "0/0"
        self.assertIsNone(probe_media(asset, "ffprobe").frame_rate)
        with self.assertRaises(MissingMediaError):
            probe_media(self.root / "absent.mp4", "ffprobe")
        self.run_probe.side_effect = lambda *a, **k: subprocess.CompletedProcess(
            a[0], 1, "", "unsupported codec"
        )
        with self.assertRaisesRegex(MediaProbeError, "ffprobe failed"):
            probe_media(asset, "ffprobe")
        self.run_probe.side_effect = lambda *a, **k: subprocess.CompletedProcess(
            a[0], 0, "not json", ""
        )
        with self.assertRaisesRegex(MediaProbeError, "invalid JSON"):
            probe_media(asset, "ffprobe")
        self.run_probe.side_effect = subprocess.TimeoutExpired("ffprobe", 30)
        with self.assertRaisesRegex(MediaProbeError, "Cannot probe"):
            probe_media(asset, "ffprobe")

    def test_json_schema_and_preset_errors_are_explicit(self) -> None:
        project, _, _ = self.timeline()
        path = self.root / "edit.json"
        project.save(path)
        content = json.loads(path.read_text(encoding="utf-8"))
        for altered in (
            {**content, "version": 2},
            {**content, "unknown": True},
            {**content, "export_preset": {**content["export_preset"], "fps": 31}},
            {**content, "video_clips": [
                {**content["video_clips"][0], "source_out": "not a time"},
                *content["video_clips"][1:],
            ]},
            {**content, "video_clips": [
                {key: value for key, value in content["video_clips"][0].items()
                 if key != "transition_out"},
                *content["video_clips"][1:],
            ]},
        ):
            with self.subTest(altered=altered):
                path.write_text(json.dumps(altered), encoding="utf-8")
                with self.assertRaises(ProjectValidationError):
                    EditorProject.load(path, "ffprobe")
        for fields in (
            {"resolution": "4k"}, {"fps": 31},
            {"orientation": "diagonal"}, {"format": "mkv"},
        ):
            with self.subTest(preset=fields):
                with self.assertRaises(ProjectValidationError):
                    ExportPreset(**fields)
        with self.assertRaises(ProjectValidationError):
            EditorProject().export_settings


if __name__ == "__main__":
    unittest.main()
