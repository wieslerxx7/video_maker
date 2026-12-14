"""Render an immutable editor project to H.264/AAC MP4.

``render_project`` is the synchronous entry point. ``EditorRenderWorker`` runs
the same renderer in a cancellable QThread. Preview and export differ only in
canvas size; trims, transitions, titles and audio use the same filtergraph.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections import deque
from pathlib import Path
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QThread, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QGuiApplication, QImage, QPainter, QRawFont,
)

from .editor_project import EditorProject, ExportSettings, TextOverlay
from .ffmpeg_utils import no_window_kwargs

_SAMPLE_RATE = 48000
_PROGRESS_TIME = re.compile(r"^out_time=(\d+):(\d+):(\d+(?:\.\d+)?)$")
_VENDORED_FFMPEG = (
    Path(__file__).resolve().parents[2] / "vendor" / "ffmpeg" / "bin" / "ffmpeg.exe"
)
_FONT_DIRECTORIES = (
    Path(__file__).resolve().parents[1] / "resources" / "fonts",
    Path(__file__).resolve().parents[1] / "assets" / "fonts",
)


class EditorRenderError(RuntimeError):
    """The renderer could not produce a complete output file."""


class RenderCancelled(EditorRenderError):
    """Rendering was cancelled; no output file was published."""


def _seconds(value: float) -> str:
    return f"{max(0.0, value):.9f}".rstrip("0").rstrip(".") or "0"


def _ffmpeg_executable(ffmpeg: str | Path | None) -> str:
    if ffmpeg is None:
        if _VENDORED_FFMPEG.is_file():
            return str(_VENDORED_FFMPEG)
        ffmpeg = "ffmpeg"
    executable = os.fspath(ffmpeg)
    if not executable.strip() or not (
        Path(executable).is_file() or shutil.which(executable)
    ):
        raise EditorRenderError(f"FFmpeg executable not found: {executable!r}")
    return executable


def _settings(
    project: EditorProject, preview_size: tuple[int, int] | None
) -> ExportSettings:
    settings = project.export_settings
    if preview_size is None:
        return settings
    if not isinstance(preview_size, tuple) or len(preview_size) != 2 or any(
        type(value) is not int or value < 2 or value % 2 for value in preview_size
    ):
        raise EditorRenderError("Preview size must be a pair of positive even dimensions")
    return ExportSettings(*preview_size, fps=settings.fps)


def _gui_application() -> QGuiApplication | None:
    existing = QCoreApplication.instance()
    if existing is None:
        if threading.current_thread() is not threading.main_thread():
            raise EditorRenderError(
                "Create a QGuiApplication on the main thread before rendering titles"
            )
        return QGuiApplication([])
    if not isinstance(existing, QGuiApplication):
        raise EditorRenderError("Rendering titles requires a QGuiApplication")
    return None


def _app_font_families() -> tuple[str, ...]:
    families: list[str] = []
    for directory in _FONT_DIRECTORIES:
        if not directory.is_dir():
            continue
        for path in sorted((*directory.glob("*.ttf"), *directory.glob("*.otf"))):
            font_id = QFontDatabase.addApplicationFont(str(path))
            if font_id >= 0:
                families.extend(QFontDatabase.applicationFontFamilies(font_id))
    return tuple(dict.fromkeys(families))


def _is_cjk(character: str) -> bool:
    code = ord(character)
    return (
        0x2E80 <= code <= 0x303F
        or 0x31C0 <= code <= 0x31EF
        or 0x3400 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x323AF
    )


def _glyph_shape(font: QFont, character: str) -> frozenset[tuple[int, int]]:
    image = QImage(96, 96, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        sample_font = QFont(font)
        sample_font.setPixelSize(48)
        painter.setFont(sample_font)
        painter.setPen(Qt.GlobalColor.white)
        painter.drawText(image.rect(), Qt.AlignmentFlag.AlignCenter, character)
    finally:
        painter.end()
    pixels = [
        (x, y) for y in range(image.height()) for x in range(image.width())
        if image.pixelColor(x, y).alpha() > 64
    ]
    if not pixels:
        return frozenset()
    left = min(x for x, _ in pixels)
    top = min(y for _, y in pixels)
    return frozenset((x - left, y - top) for x, y in pixels)


def _has_cjk_glyphs(font: QFont, characters: tuple[str, ...]) -> bool:
    missing = _glyph_shape(font, "\U0010FFFF")
    first, second = _glyph_shape(font, "中"), _glyph_shape(font, "文")
    if not first or not second or first == second or first == missing or second == missing:
        return False
    shapes = [_glyph_shape(font, character) for character in characters]
    return (
        all(shape and shape != missing for shape in shapes)
        and (len(shapes) < 2 or any(shape != shapes[0] for shape in shapes[1:]))
    )


def _title_font(
    text: str, pixel_size: int, app_families: tuple[str, ...],
) -> QFont:
    characters = tuple(char for char in dict.fromkeys(text) if not char.isspace())
    cjk = tuple(char for char in characters if _is_cjk(char))
    families: tuple[str | None, ...] = (*app_families, None)
    for family in families:
        font = QFont(family) if family else QGuiApplication.font()
        font.setPixelSize(pixel_size)
        if family or not cjk:
            raw = QRawFont.fromFont(font)
            if not raw.isValid() or not all(
                raw.supportsCharacter(ord(char)) for char in characters
            ):
                continue
        if not cjk or _has_cjk_glyphs(font, cjk):
            return font
    if cjk:
        missing = ", ".join(f"U+{ord(char):04X}" for char in cjk)
        raise EditorRenderError(
            f"No font with usable CJK glyphs for {missing} on the active Qt platform; "
            "use the Windows Qt platform or provide a licensed .ttf/.otf in "
            "app/resources/fonts or app/assets/fonts"
        )
    raise EditorRenderError("No available font covers all text overlay characters")


def _paint_title(
    overlay: TextOverlay, path: Path, settings: ExportSettings,
    export_settings: ExportSettings, app_families: tuple[str, ...],
) -> None:
    image = QImage(
        settings.width, settings.height, QImage.Format.Format_ARGB32_Premultiplied
    )
    if image.isNull():
        raise EditorRenderError(f"Cannot allocate title image: {path}")
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        scale = min(
            settings.width / export_settings.width,
            settings.height / export_settings.height,
        )
        painter.setFont(_title_font(
            overlay.text, max(1, round(overlay.font_size * scale)), app_families,
        ))
        painter.setPen(QColor(overlay.color))
        metrics = painter.fontMetrics()
        lines = overlay.text.split("\n")
        line_height = metrics.lineSpacing()
        top = round(settings.height * overlay.y - len(lines) * line_height / 2)
        if len(lines) * line_height <= settings.height:
            top = max(0, min(top, settings.height - len(lines) * line_height))
        for index, line in enumerate(lines):
            line_width = metrics.horizontalAdvance(line)
            left = round(settings.width * overlay.x - line_width / 2)
            if line_width <= settings.width:
                left = max(0, min(left, settings.width - line_width))
            painter.drawText(left, top + metrics.ascent() + index * line_height, line)
    finally:
        painter.end()
    if not image.save(str(path), "PNG"):
        raise EditorRenderError(f"Cannot save title image: {path}")


def _build_command(
    project: EditorProject, output: Path, ffmpeg: str,
    settings: ExportSettings, title_paths: list[Path],
) -> list[str]:
    input_args: list[str] = []
    filters: list[str] = []
    duration = _seconds(project.duration)

    for index, clip in enumerate(project.video_clips):
        media = project.get_media(clip.media_id)
        input_index = index
        input_args += ["-i", str(media.path)]
        playback = _seconds(clip.playback_duration)
        filters.append(
            f"[{input_index}:{media.video_stream_index}]"
            f"trim=start={_seconds(clip.source_in)}:end={_seconds(clip.source_out)},"
            f"setpts=(PTS-STARTPTS)/{_seconds(clip.speed)},"
            f"scale={settings.width}:{settings.height}:force_original_aspect_ratio=decrease,"
            f"pad={settings.width}:{settings.height}:(ow-iw)/2:(oh-ih)/2,"
            f"setsar=1,fps={settings.fps},format=yuv420p,settb=AVTB,"
            f"tpad=stop_mode=clone:stop_duration={playback},"
            f"trim=duration={playback},setpts=PTS-STARTPTS[v{index}]"
        )
        audio_end = min(clip.source_out, media.audio_duration or 0)
        if media.has_audio and audio_end - clip.source_in >= (
            1 / (media.audio_sample_rate or _SAMPLE_RATE)
        ):
            filters.append(
                f"[{input_index}:{media.audio_stream_index}]"
                f"atrim=start={_seconds(clip.source_in)}:end={_seconds(audio_end)},"
                f"asetpts=PTS-STARTPTS,atempo={_seconds(clip.speed)},"
                f"aformat=sample_rates={_SAMPLE_RATE}:channel_layouts=stereo,"
                f"volume={_seconds(clip.volume)},asetpts=N/SR/TB,"
                f"apad=whole_dur={playback},atrim=duration={playback},"
                f"asetpts=N/SR/TB[a{index}]"
            )
        else:
            filters.append(
                f"anullsrc=r={_SAMPLE_RATE}:cl=stereo,atrim=duration={playback},"
                f"asetpts=PTS-STARTPTS[a{index}]"
            )

    for clip in project.audio_clips:
        input_args += ["-i", str(project.get_media(clip.media_id).path)]
    for title_path in title_paths:
        input_args += [
            "-loop", "1", "-framerate", str(settings.fps), "-i", str(title_path)
        ]

    video = "v0"
    audio = "a0"
    for index, placement in enumerate(project.video_placements[1:], start=1):
        next_video = f"joined_v{index}"
        next_audio = f"joined_a{index}"
        if placement.incoming_overlap:
            overlap = _seconds(placement.incoming_overlap)
            filters.append(
                f"[{video}][v{index}]xfade=transition=fade:duration={overlap}:"
                f"offset={_seconds(placement.start)}[{next_video}]"
            )
            filters.append(
                f"[{audio}][a{index}]acrossfade=d={overlap}:c1=tri:c2=tri"
                f"[{next_audio}]"
            )
        else:
            filters.append(
                f"[{video}][v{index}]concat=n=2:v=1:a=0[{next_video}]"
            )
            filters.append(
                f"[{audio}][a{index}]concat=n=2:v=0:a=1[{next_audio}]"
            )
        video, audio = next_video, next_audio

    for index, overlay in enumerate(project.text_overlays):
        input_index = len(project.video_clips) + len(project.audio_clips) + index
        next_video = f"title_v{index}"
        filters.append(
            f"[{video}][{input_index}:v]overlay=0:0:shortest=1:"
            f"enable='gte(t,{_seconds(overlay.start)})*"
            f"lt(t,{_seconds(overlay.end)})'[{next_video}]"
        )
        video = next_video

    base_video = (
        f"[{video}]tpad=stop_mode=clone:stop_duration={duration},"
        f"trim=duration={duration},setpts=PTS-STARTPTS"
    )
    if project.fade_in:
        base_video += f",fade=t=in:st=0:d={_seconds(project.fade_in)}"
    if project.fade_out:
        base_video += (
            f",fade=t=out:st={_seconds(project.duration - project.fade_out)}:"
            f"d={_seconds(project.fade_out)}"
        )
    filters.append(base_video + ",format=yuv420p[vout]")
    filters.append(
        f"[{audio}]asetpts=N/SR/TB,apad=whole_dur={duration},"
        f"atrim=duration={duration},asetpts=N/SR/TB[base_audio]"
    )

    extras: list[str] = []
    for index, clip in enumerate(project.audio_clips):
        media = project.get_media(clip.media_id)
        input_index = len(project.video_clips) + index
        label = f"extra_a{index}"
        delay = round(clip.start * _SAMPLE_RATE)
        segment = (
            f"[{input_index}:{media.audio_stream_index}]"
            f"atrim=start={_seconds(clip.source_in)}:end={_seconds(clip.source_out)},"
            f"asetpts=PTS-STARTPTS,"
            f"aformat=sample_rates={_SAMPLE_RATE}:channel_layouts=stereo,"
            f"volume={_seconds(clip.volume)}"
        )
        if delay:
            segment += f",adelay=delays={delay}S:all=1"
        # adelay can leave discontinuous packet timestamps despite inserting silence.
        filters.append(
            segment + f",asetpts=N/SR/TB,apad=whole_dur={duration},"
            f"atrim=duration={duration},asetpts=N/SR/TB[{label}]"
        )
        extras.append(label)
    if extras:
        inputs = "".join(f"[{label}]" for label in ["base_audio", *extras])
        filters.append(
            f"{inputs}amix=inputs={len(extras) + 1}:duration=first:"
            "dropout_transition=0:normalize=0[aout]"
        )
    else:
        filters.append("[base_audio]anull[aout]")

    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        *input_args, "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-r", str(settings.fps),
        "-c:a", "aac", "-b:a", "160k", "-ar", str(_SAMPLE_RATE), "-ac", "2",
        "-movflags", "+faststart", "-t", duration,
        "-stats_period", "0.2", "-progress", "pipe:1", "-nostats", str(output),
    ]


def _execute(
    command: list[str], duration: float, cancel_event: threading.Event,
    progress: Callable[[int], None] | None, status: Callable[[str], None] | None,
) -> None:
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **no_window_kwargs(),
        )
    except OSError as exc:
        raise EditorRenderError(f"Cannot start FFmpeg: {exc}") from exc

    errors: deque[str] = deque(maxlen=32)

    def collect_errors() -> None:
        assert process.stderr is not None
        with process.stderr:
            for line in process.stderr:
                errors.append(line[-2048:])

    stopped = threading.Event()

    def stop_on_cancel() -> None:
        while not stopped.wait(0.1):
            if cancel_event.is_set():
                if process.poll() is None:
                    try:
                        process.terminate()
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    except OSError:
                        pass
                return

    error_reader = threading.Thread(target=collect_errors, daemon=True)
    cancellation_watcher = threading.Thread(target=stop_on_cancel, daemon=True)
    error_reader.start()
    cancellation_watcher.start()
    last_progress = 0
    try:
        if status:
            status("Rendering media")
        assert process.stdout is not None
        with process.stdout:
            for line in process.stdout:
                match = _PROGRESS_TIME.match(line.strip())
                if match and progress:
                    hours, minutes, seconds = match.groups()
                    elapsed = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                    percent = min(99, int(elapsed / duration * 100))
                    if percent > last_progress:
                        progress(percent)
                        last_progress = percent
        code = process.wait()
    finally:
        stopped.set()
        cancellation_watcher.join()
        if process.poll() is None:
            process.kill()
        process.wait()
        error_reader.join()
    if cancel_event.is_set():
        raise RenderCancelled("Render cancelled")
    if code:
        details = "".join(errors)[-8000:].strip()
        raise EditorRenderError(
            f"FFmpeg render failed (exit code {code}):\n{details or '(no stderr)'}"
        )


def _render_project(
    project: EditorProject,
    output_path: str | Path,
    *,
    preview_size: tuple[int, int] | None = None,
    ffmpeg: str | Path | None = None,
    progress: Callable[[int], None] | None = None,
    status: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    app_families: tuple[str, ...] | None = None,
) -> Path:
    if not isinstance(project, EditorProject):
        raise EditorRenderError("An EditorProject is required")
    project.validate()
    if not project.video_clips:
        raise EditorRenderError("At least one video clip is required")
    settings = _settings(project, preview_size)
    if not isinstance(output_path, (str, Path)) or not str(output_path).strip():
        raise EditorRenderError("An MP4 output path is required")
    try:
        output = Path(output_path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise EditorRenderError(f"Invalid MP4 output path: {exc}") from exc
    if output.suffix.lower() != ".mp4":
        raise EditorRenderError("Output must have an .mp4 extension")
    if any(
        os.path.normcase(str(output)) == os.path.normcase(str(media.path.resolve()))
        for media in project.media
    ):
        raise EditorRenderError("Output path is an input media path")
    if output.exists() or output.is_symlink():
        raise EditorRenderError(f"Output already exists: {output}")
    if not output.parent.is_dir():
        raise EditorRenderError(f"Output directory does not exist: {output.parent}")
    executable = _ffmpeg_executable(ffmpeg)
    cancelled = cancel_event if cancel_event is not None else threading.Event()
    if cancelled.is_set():
        raise RenderCancelled("Render cancelled")

    prefix = f".{output.stem}.render-{uuid4().hex}"
    partial = output.with_name(prefix + ".mp4")
    titles = [
        output.with_name(f"{prefix}-title-{index}.png")
        for index in range(len(project.text_overlays))
    ]
    application = _gui_application() if titles else None
    try:
        if titles and app_families is None:
            app_families = _app_font_families()
        if status:
            status("Preparing render")
        if progress:
            progress(0)
        for overlay, title_path in zip(project.text_overlays, titles):
            if cancelled.is_set():
                raise RenderCancelled("Render cancelled")
            _paint_title(
                overlay, title_path, settings, project.export_settings,
                app_families or (),
            )
        if cancelled.is_set():
            raise RenderCancelled("Render cancelled")
        command = _build_command(project, partial, executable, settings, titles)
        _execute(command, project.duration, cancelled, progress, status)
        if cancelled.is_set():
            raise RenderCancelled("Render cancelled")
        if not partial.is_file() or not partial.stat().st_size:
            raise EditorRenderError("FFmpeg completed without producing an MP4 file")
        try:
            os.link(partial, output)
        except FileExistsError as exc:
            raise EditorRenderError(f"Output already exists: {output}") from exc
        except OSError as exc:
            raise EditorRenderError(f"Cannot publish rendered MP4: {exc}") from exc
        if progress:
            progress(100)
        if status:
            status("Render complete")
        return output
    finally:
        partial.unlink(missing_ok=True)
        for title in titles:
            title.unlink(missing_ok=True)
        del application


def render_project(
    project: EditorProject,
    output_path: str | Path,
    *,
    preview_size: tuple[int, int] | None = None,
    ffmpeg: str | Path | None = None,
    progress: Callable[[int], None] | None = None,
    status: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Render MP4 without overwriting existing output or source media.

    ``preview_size`` replaces only the canvas dimensions (even width/height);
    the preset FPS, editing graph and output codec remain unchanged. Output is
    atomically published only on success. An optional event cancels an active
    FFmpeg process; errors include the end of FFmpeg's stderr. CJK titles
    require usable glyphs from the active Qt platform or an app-local font.
    """
    return _render_project(
        project, output_path, preview_size=preview_size, ffmpeg=ffmpeg,
        progress=progress, status=status, cancel_event=cancel_event,
    )


class EditorRenderWorker(QThread):
    """Cancellable renderer; ``preview=True`` uses a 640-pixel long edge."""

    progress = Signal(int)
    status = Signal(str)
    finished_ok = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self, project: EditorProject, ffmpeg: str, output_path: str,
        *, preview: bool = False, parent=None,
    ) -> None:
        super().__init__(parent)
        self.project = project
        self.output_path = output_path
        self.ffmpeg = ffmpeg
        self.preview = preview
        self._cancel_event = threading.Event()
        self._application = _gui_application() if project.text_overlays else None
        self._app_families = _app_font_families() if project.text_overlays else ()

    def cancel(self) -> None:
        """Request cancellation, including while FFmpeg is actively rendering."""
        self._cancel_event.set()

    def run(self) -> None:
        try:
            if type(self.preview) is not bool:
                raise EditorRenderError("Preview must be a boolean")
            preview_size = None
            if self.preview:
                settings = self.project.export_settings
                scale = min(1.0, 640 / max(settings.width, settings.height))
                preview_size = (
                    max(2, 2 * round(settings.width * scale / 2)),
                    max(2, 2 * round(settings.height * scale / 2)),
                )
            output = _render_project(
                self.project, self.output_path, preview_size=preview_size,
                ffmpeg=self.ffmpeg, progress=self.progress.emit,
                status=self.status.emit, cancel_event=self._cancel_event,
                app_families=self._app_families,
            )
        except RenderCancelled:
            self.status.emit("Render cancelled")
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.finished_ok.emit(str(output))
