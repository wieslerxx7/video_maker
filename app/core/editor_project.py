"""Qt-independent model for a single-track, multi-source video editing project.

All model objects are immutable. Editing methods return a new project (and, when
creating an item, the new item); invalid edits leave the original project intact.
Times, dissolves and composition fades are seconds on the *output* timeline,
while ``source_in`` and ``source_out`` are seconds in the original media. A
video's speed applies to its picture and embedded audio together. Independent
imported audio clips retain their own timeline positions.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field, fields, replace
from fractions import Fraction
from pathlib import Path
from typing import Literal, TypeVar
from uuid import uuid4

from .ffmpeg_utils import no_window_kwargs

SCHEMA_VERSION = 1
EXPORT_RESOLUTIONS = ("1080p", "720p", "480p")
EXPORT_FRAME_RATES = (24, 30, 60)
EXPORT_ORIENTATIONS = ("auto", "portrait", "landscape")
_RESOLUTION_SIZE = {"1080p": (1920, 1080), "720p": (1280, 720), "480p": (854, 480)}
_EPSILON = 1e-7
_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")


class ProjectValidationError(ValueError):
    """The project, an edit, or a saved project field is invalid."""


class MediaProbeError(ProjectValidationError):
    """ffprobe failed or the source has no usable finite-duration media."""


class MissingMediaError(FileNotFoundError):
    """Media paths are missing or have not yet been explicitly relinked."""

    def __init__(self, missing: dict[str, Path]) -> None:
        self.missing = dict(missing)
        details = ", ".join(f"{media_id}: {path}" for media_id, path in missing.items())
        super().__init__(f"Missing media (relink required): {details}")


class MediaRelinkError(ProjectValidationError):
    """A replacement file cannot satisfy the project's existing references."""


def _new_id() -> str:
    return uuid4().hex


def _id(value: object, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ProjectValidationError(f"{label} must be a non-empty string")


def _number(value: object, label: str, *, minimum: float | None = None,
            maximum: float | None = None, positive: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProjectValidationError(f"{label} must be a finite number")
    try:
        finite = math.isfinite(value)
    except (OverflowError, ValueError):
        finite = False
    if not finite:
        raise ProjectValidationError(f"{label} must be a finite number")
    if (positive and value <= 0) or (minimum is not None and value < minimum):
        raise ProjectValidationError(f"{label} is below its allowed range")
    if maximum is not None and value > maximum:
        raise ProjectValidationError(f"{label} is above its allowed range")


def _integer(value: object, label: str, *, minimum: int = 0) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ProjectValidationError(f"{label} must be an integer >= {minimum}")


def _path(path: str | Path) -> Path:
    if not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip():
        raise ProjectValidationError("Path must be a non-empty string or Path")
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ProjectValidationError(f"Cannot resolve path {path!r}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class MediaInfo:
    """Probed source metadata. Dimensions are display dimensions after rotation.

    ``video_duration`` and ``audio_duration`` bound trims for their respective
    streams; a missing stream duration uses the container duration explicitly.
    ``frame_rate=None`` means ffprobe could not determine the source frame rate,
    not that the source has the export frame rate.
    """

    id: str
    path: Path
    duration: float
    video_stream_index: int | None = None
    audio_stream_index: int | None = None
    video_duration: float | None = None
    audio_duration: float | None = None
    width: int | None = None
    height: int | None = None
    rotation: int = 0
    frame_rate: float | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None

    def __post_init__(self) -> None:
        _id(self.id, "Media ID")
        if not isinstance(self.path, Path) or not self.path.is_absolute():
            raise ProjectValidationError("Media path must be an absolute Path")
        _number(self.duration, "Media duration", positive=True)
        if self.video_stream_index is None and self.audio_stream_index is None:
            raise ProjectValidationError("Media must contain video or audio")
        if self.video_stream_index is not None:
            _integer(self.video_stream_index, "Video stream index")
            _number(self.video_duration, "Video duration", positive=True)
            _integer(self.width, "Display width", minimum=1)
            _integer(self.height, "Display height", minimum=1)
            if self.frame_rate is not None:
                _number(self.frame_rate, "Video frame rate", positive=True)
            if self.video_duration > self.duration + _EPSILON:
                raise ProjectValidationError("Video duration exceeds media duration")
        elif any(value is not None for value in
                 (self.video_duration, self.width, self.height, self.frame_rate)):
            raise ProjectValidationError("Video metadata without a video stream")
        _integer(self.rotation, "Video rotation")
        if self.rotation not in (0, 90, 180, 270) or (
            self.video_stream_index is None and self.rotation
        ):
            raise ProjectValidationError("Video rotation must be 0, 90, 180 or 270")
        if self.audio_stream_index is not None:
            _integer(self.audio_stream_index, "Audio stream index")
            _number(self.audio_duration, "Audio duration", positive=True)
            _integer(self.audio_sample_rate, "Audio sample rate", minimum=1)
            _integer(self.audio_channels, "Audio channels", minimum=1)
            if self.audio_duration > self.duration + _EPSILON:
                raise ProjectValidationError("Audio duration exceeds media duration")
        elif any(value is not None for value in
                 (self.audio_duration, self.audio_sample_rate, self.audio_channels)):
            raise ProjectValidationError("Audio metadata without an audio stream")
        if self.video_stream_index == self.audio_stream_index:
            raise ProjectValidationError("Video and audio stream indices must differ")

    @property
    def has_video(self) -> bool:
        return self.video_stream_index is not None

    @property
    def has_audio(self) -> bool:
        return self.audio_stream_index is not None


def _probe_duration(raw: object, label: str) -> float | None:
    if raw is None or raw == "" or raw == "N/A":
        return None
    if isinstance(raw, bool):
        raise MediaProbeError(f"ffprobe returned an invalid {label}: {raw!r}")
    try:
        duration = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MediaProbeError(f"ffprobe returned an invalid {label}: {raw!r}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise MediaProbeError(f"ffprobe returned a non-positive {label}: {raw!r}")
    return duration


def _probe_integer(raw: object, label: str) -> int:
    try:
        if isinstance(raw, bool) or str(int(raw)) != str(raw):
            raise ValueError
        value = int(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MediaProbeError(f"ffprobe returned an invalid {label}: {raw!r}") from exc
    if value < 0:
        raise MediaProbeError(f"ffprobe returned a negative {label}: {value}")
    return value


def _probe_rate(stream: dict) -> float | None:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = stream.get(key)
        if raw in (None, "", "N/A", "0/0", "0"):
            continue
        try:
            rate = float(Fraction(str(raw)))
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            raise MediaProbeError(f"ffprobe returned an invalid {key}: {raw!r}") from exc
        if rate == 0:
            continue
        if not math.isfinite(rate) or rate < 0:
            raise MediaProbeError(f"ffprobe returned an invalid {key}: {raw!r}")
        return rate
    return None


def _probe_rotation(stream: dict) -> int:
    side_data = stream.get("side_data_list") or []
    if not isinstance(side_data, list):
        raise MediaProbeError("ffprobe returned invalid video rotation metadata")
    rotations = [
        item["rotation"] for item in side_data
        if isinstance(item, dict) and "rotation" in item
    ]
    tags = stream.get("tags") or {}
    if not isinstance(tags, dict):
        raise MediaProbeError("ffprobe returned invalid video tags")
    raw = rotations[0] if rotations else tags.get("rotate", 0)
    try:
        degrees = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MediaProbeError(f"Invalid video rotation: {raw!r}") from exc
    if not math.isfinite(degrees) or not degrees.is_integer() or int(degrees) % 90:
        raise MediaProbeError(f"Unsupported video rotation: {raw!r}")
    return int(degrees) % 360


def probe_media(path: str | Path, ffprobe: str, *, media_id: str | None = None) -> MediaInfo:
    """Probe a local file, raising rather than guessing missing or invalid metadata.

    The first non-cover-art video and first audio stream are used. Other streams
    (subtitles, data and attached cover art) are not editor tracks. A missing
    container duration is derived from the selected streams if possible.
    """
    source = _path(path)
    if not source.is_file():
        raise MissingMediaError({media_id or "<import>": source})
    if not isinstance(ffprobe, str) or not ffprobe.strip():
        raise MediaProbeError("An ffprobe executable is required")
    if media_id is not None:
        _id(media_id, "Media ID")
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-show_format", "-show_streams",
             "-of", "json", str(source)],
            capture_output=True, text=True, timeout=30, **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaProbeError(f"Cannot probe {source}: {exc}") from exc
    if result.returncode:
        raise MediaProbeError(
            f"ffprobe failed for {source} (exit {result.returncode}): "
            f"{(result.stderr or '').strip()[:300]}"
        )
    try:
        data = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise MediaProbeError(f"ffprobe returned invalid JSON for {source}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("streams"), list) or (
        not isinstance(data.get("format"), dict)
    ):
        raise MediaProbeError(f"ffprobe returned incomplete metadata for {source}")
    streams = data["streams"]
    if not all(isinstance(stream, dict) for stream in streams):
        raise MediaProbeError(f"ffprobe returned malformed streams for {source}")

    videos = []
    for stream in streams:
        if stream.get("codec_type") != "video":
            continue
        disposition = stream.get("disposition") or {}
        if not isinstance(disposition, dict):
            raise MediaProbeError(f"ffprobe returned invalid video disposition for {source}")
        attached = disposition.get("attached_pic", 0)
        if attached not in (0, 1, "0", "1"):
            raise MediaProbeError(f"ffprobe returned invalid cover-art flag for {source}")
        if attached in (0, "0"):
            videos.append(stream)
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    video = videos[0] if videos else None
    audio = audios[0] if audios else None
    if video is None and audio is None:
        raise MediaProbeError(f"Unsupported media (no video/audio stream): {source}")
    for stream in (video, audio):
        if stream is not None and (
            not isinstance(stream.get("codec_name"), str)
            or stream["codec_name"].lower() in ("", "unknown", "n/a", "none")
        ):
            raise MediaProbeError(f"Unsupported or unknown codec in {source}")

    format_duration = _probe_duration(data["format"].get("duration"), "container duration")
    video_duration = (
        _probe_duration(video.get("duration"), "video stream duration") if video else None
    )
    audio_duration = (
        _probe_duration(audio.get("duration"), "audio stream duration") if audio else None
    )
    duration = format_duration or max(
        (value for value in (video_duration, audio_duration) if value is not None),
        default=None,
    )
    if duration is None:
        raise MediaProbeError(f"ffprobe did not report a positive duration for {source}")
    if video and video_duration is None and format_duration is None:
        raise MediaProbeError(f"ffprobe did not report a video duration for {source}")
    if audio and audio_duration is None and format_duration is None:
        raise MediaProbeError(f"ffprobe did not report an audio duration for {source}")
    video_duration = video_duration or (duration if video else None)
    audio_duration = audio_duration or (duration if audio else None)
    duration = max(duration, video_duration or 0, audio_duration or 0)

    rotation = _probe_rotation(video) if video else 0
    width = _probe_integer(video.get("width"), "video width") if video else None
    height = _probe_integer(video.get("height"), "video height") if video else None
    if rotation in (90, 270):
        width, height = height, width
    sample_rate = _probe_integer(audio.get("sample_rate"), "audio sample rate") if audio else None
    channels = _probe_integer(audio.get("channels"), "audio channels") if audio else None
    try:
        return MediaInfo(
            id=media_id or _new_id(), path=source, duration=duration,
            video_stream_index=(
                _probe_integer(video.get("index"), "video stream index") if video else None
            ),
            audio_stream_index=(
                _probe_integer(audio.get("index"), "audio stream index") if audio else None
            ),
            video_duration=video_duration, audio_duration=audio_duration,
            width=width, height=height, rotation=rotation,
            frame_rate=_probe_rate(video) if video else None,
            audio_sample_rate=sample_rate, audio_channels=channels,
        )
    except ProjectValidationError as exc:
        raise MediaProbeError(f"Invalid ffprobe metadata for {source}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class DissolveTransition:
    """A dissolve from its owning clip to the immediately following video clip."""

    duration: float
    kind: Literal["dissolve"] = "dissolve"
    id: str = field(default_factory=_new_id)

    def __post_init__(self) -> None:
        _id(self.id, "Transition ID")
        _number(self.duration, "Dissolve duration", positive=True)
        if self.kind != "dissolve":
            raise ProjectValidationError(f"Unsupported transition: {self.kind!r}")


@dataclass(frozen=True, slots=True)
class VideoClip:
    """Sequential video clip; volume controls its embedded audio (0–2)."""

    media_id: str
    source_in: float
    source_out: float
    speed: float = 1.0
    volume: float = 1.0
    transition_out: DissolveTransition | None = None
    id: str = field(default_factory=_new_id)

    def __post_init__(self) -> None:
        _id(self.id, "Video clip ID")
        _id(self.media_id, "Video media ID")
        _number(self.source_in, "Video source in", minimum=0)
        _number(self.source_out, "Video source out", positive=True)
        if self.source_out <= self.source_in:
            raise ProjectValidationError("Video source out must exceed source in")
        _number(self.speed, "Video speed", minimum=0.5, maximum=2.0)
        _number(self.volume, "Video audio volume", minimum=0, maximum=2)
        _number(self.playback_duration, "Video playback duration", positive=True)
        if self.transition_out is not None and not isinstance(
            self.transition_out, DissolveTransition
        ):
            raise ProjectValidationError("Video transition must be a dissolve")

    @property
    def playback_duration(self) -> float:
        return (self.source_out - self.source_in) / self.speed


@dataclass(frozen=True, slots=True)
class AudioClip:
    """Independent audio clip; ``start`` is an absolute timeline second."""

    media_id: str
    source_in: float
    source_out: float
    start: float
    volume: float = 1.0
    id: str = field(default_factory=_new_id)

    def __post_init__(self) -> None:
        _id(self.id, "Audio clip ID")
        _id(self.media_id, "Audio media ID")
        _number(self.source_in, "Audio source in", minimum=0)
        _number(self.source_out, "Audio source out", positive=True)
        if self.source_out <= self.source_in:
            raise ProjectValidationError("Audio source out must exceed source in")
        _number(self.start, "Audio start", minimum=0)
        _number(self.volume, "Audio volume", minimum=0, maximum=2)
        _number(self.end, "Audio end", positive=True)

    @property
    def end(self) -> float:
        return self.start + (self.source_out - self.source_in)


@dataclass(frozen=True, slots=True)
class TextOverlay:
    """Manually entered text, with normalized 0–1 screen position."""

    text: str
    start: float
    end: float
    x: float = 0.5
    y: float = 0.9
    font_size: int = 48
    color: str = "#FFFFFF"
    id: str = field(default_factory=_new_id)

    def __post_init__(self) -> None:
        _id(self.id, "Text overlay ID")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ProjectValidationError("Text overlay cannot be empty")
        _number(self.start, "Text start", minimum=0)
        _number(self.end, "Text end", positive=True)
        if self.end <= self.start:
            raise ProjectValidationError("Text end must exceed start")
        _number(self.x, "Text x", minimum=0, maximum=1)
        _number(self.y, "Text y", minimum=0, maximum=1)
        _integer(self.font_size, "Text font size", minimum=1)
        if not isinstance(self.color, str) or not _COLOR.fullmatch(self.color):
            raise ProjectValidationError("Text color must be a six-digit #RRGGBB value")


@dataclass(frozen=True, slots=True)
class VideoPlacement:
    """Output interval [start, end] of a video clip, including its dissolves."""

    clip_id: str
    start: float
    end: float
    incoming_overlap: float
    outgoing_overlap: float

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass(frozen=True, slots=True)
class ExportPreset:
    """User-selectable output preset; ``auto`` follows the first video clip."""

    resolution: Literal["1080p", "720p", "480p"] = "1080p"
    fps: Literal[24, 30, 60] = 30
    orientation: Literal["auto", "portrait", "landscape"] = "auto"
    format: Literal["mp4"] = "mp4"

    def __post_init__(self) -> None:
        if self.resolution not in EXPORT_RESOLUTIONS:
            raise ProjectValidationError(f"Unsupported export resolution: {self.resolution!r}")
        if type(self.fps) is not int or self.fps not in EXPORT_FRAME_RATES:
            raise ProjectValidationError(f"Unsupported export frame rate: {self.fps!r}")
        if self.orientation not in EXPORT_ORIENTATIONS:
            raise ProjectValidationError(f"Unsupported orientation: {self.orientation!r}")
        if self.format != "mp4":
            raise ProjectValidationError(f"Unsupported export format: {self.format!r}")


@dataclass(frozen=True, slots=True)
class ExportSettings:
    """Resolved MP4 frame dimensions, rate and orientation for a renderer."""

    width: int
    height: int
    fps: int = 30
    format: Literal["mp4"] = "mp4"

    def __post_init__(self) -> None:
        _integer(self.width, "Export width", minimum=1)
        _integer(self.height, "Export height", minimum=1)
        _integer(self.fps, "Export frame rate", minimum=1)
        if self.format != "mp4":
            raise ProjectValidationError("Only MP4 export is supported")


T = TypeVar("T")


def _record(raw: object, cls: type[T], label: str) -> T:
    if not isinstance(raw, dict):
        raise ProjectValidationError(f"{label} must be a JSON object")
    expected = {item.name for item in fields(cls)}
    if raw.keys() != expected:
        raise ProjectValidationError(
            f"{label} fields mismatch (missing: {sorted(expected - raw.keys())}, "
            f"unknown: {sorted(raw.keys() - expected)})"
        )
    try:
        return cls(**raw)
    except (TypeError, ValueError) as exc:
        raise ProjectValidationError(f"Invalid {label}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class EditorProject:
    """Validated immutable editor state. All IDs survive save/load and edits.

    Construct with tuples, or use ``import_media``/``add_video``/``add_audio``/
    ``add_text`` and their replace/remove counterparts. ``fade_in`` and
    ``fade_out`` apply to the entire composition, not individual clips.
    ``load`` checks existing sources with ffprobe; ``allow_missing_media=True``
    permits an explicitly unresolved project for ``relink_media``. Saving or
    exporting requires ``validate()`` to pass without missing sources.
    """

    media: tuple[MediaInfo, ...] = ()
    video_clips: tuple[VideoClip, ...] = ()
    audio_clips: tuple[AudioClip, ...] = ()
    text_overlays: tuple[TextOverlay, ...] = ()
    fade_in: float = 0.0
    fade_out: float = 0.0
    export_preset: ExportPreset = field(default_factory=ExportPreset)
    _unresolved_media_ids: frozenset[str] = field(
        default_factory=frozenset, repr=False, compare=False,
    )

    def __post_init__(self) -> None:
        for name in ("media", "video_clips", "audio_clips", "text_overlays"):
            if not isinstance(getattr(self, name), tuple):
                raise ProjectValidationError(f"{name} must be a tuple")
        if not isinstance(self._unresolved_media_ids, frozenset):
            raise ProjectValidationError("Unresolved media IDs must be a frozenset")
        if not isinstance(self.export_preset, ExportPreset):
            raise ProjectValidationError("Expected an export preset")
        self.validate(require_media=False)

    def validate(self, *, require_media: bool = True) -> None:
        """Check IDs, trims, dissolves, composition fades and track boundaries.

        ``require_media=False`` is only for editing an explicitly unresolved
        project; it does not skip any structural or timeline checks.
        """
        seen: set[str] = set()
        for items, cls, name in (
            (self.media, MediaInfo, "media"),
            (self.video_clips, VideoClip, "video clip"),
            (self.audio_clips, AudioClip, "audio clip"),
            (self.text_overlays, TextOverlay, "text overlay"),
        ):
            for item in items:
                if not isinstance(item, cls):
                    raise ProjectValidationError(f"Invalid {name} item")
                if item.id in seen:
                    raise ProjectValidationError(f"Duplicate project ID: {item.id}")
                seen.add(item.id)
                if isinstance(item, VideoClip) and item.transition_out is not None:
                    if item.transition_out.id in seen:
                        raise ProjectValidationError(
                            f"Duplicate project ID: {item.transition_out.id}"
                        )
                    seen.add(item.transition_out.id)

        media_by_id = {item.id: item for item in self.media}
        if not self._unresolved_media_ids.issubset(media_by_id):
            raise ProjectValidationError("Unknown unresolved media ID")
        for clip in self.video_clips:
            source = media_by_id.get(clip.media_id)
            if source is None or source.video_duration is None:
                raise ProjectValidationError(
                    f"Video clip {clip.id} references media without video: {clip.media_id}"
                )
            if clip.source_out > source.video_duration:
                raise ProjectValidationError(
                    f"Video clip {clip.id} exceeds source video duration"
                )
        for clip in self.audio_clips:
            source = media_by_id.get(clip.media_id)
            if source is None or source.audio_duration is None:
                raise ProjectValidationError(
                    f"Audio clip {clip.id} references media without audio: {clip.media_id}"
                )
            if clip.source_out > source.audio_duration:
                raise ProjectValidationError(
                    f"Audio clip {clip.id} exceeds source audio duration"
                )

        for index, clip in enumerate(self.video_clips):
            incoming = self.video_clips[index - 1].transition_out if index else None
            outgoing = clip.transition_out
            if outgoing is not None and index == len(self.video_clips) - 1:
                raise ProjectValidationError("Last video clip cannot have a transition")
            beginning = incoming.duration if incoming else 0
            ending = outgoing.duration if outgoing else 0
            if (beginning or ending) and (
                clip.playback_duration - (beginning + ending) <= _EPSILON
            ):
                raise ProjectValidationError(
                    f"Incoming/outgoing dissolves exhaust or overlap video clip {clip.id}"
                )

        total = self.duration
        _number(self.fade_in, "Composition fade in", minimum=0)
        _number(self.fade_out, "Composition fade out", minimum=0)
        if self.fade_in + self.fade_out > total + _EPSILON:
            raise ProjectValidationError("Composition fades overlap or exceed the video")
        for index, placement in enumerate(self.video_placements[:-1]):
            outgoing = self.video_clips[index].transition_out
            if outgoing is None:
                continue
            transition_start = placement.end - outgoing.duration
            if self.fade_in > transition_start + _EPSILON or (
                total - self.fade_out < placement.end - _EPSILON
            ):
                raise ProjectValidationError(
                    f"Composition fade overlaps dissolve {outgoing.id}"
                )
        for clip in self.audio_clips:
            if clip.end > total + _EPSILON:
                raise ProjectValidationError(f"Audio clip {clip.id} ends after video")
        for overlay in self.text_overlays:
            if overlay.end > total + _EPSILON:
                raise ProjectValidationError(
                    f"Text overlay {overlay.id} ends after video"
                )
        if require_media and self.missing_media:
            raise MissingMediaError(self.missing_media)

    @property
    def missing_media(self) -> dict[str, Path]:
        """Unresolved/disappeared media IDs and paths; relink before export/save."""
        return {
            item.id: item.path for item in self.media
            if item.id in self._unresolved_media_ids or not item.path.is_file()
        }

    @property
    def video_placements(self) -> tuple[VideoPlacement, ...]:
        """Sequential output positions; each dissolve subtracts its duration."""
        placements: list[VideoPlacement] = []
        end = 0.0
        for index, clip in enumerate(self.video_clips):
            incoming = (
                self.video_clips[index - 1].transition_out.duration
                if index and self.video_clips[index - 1].transition_out else 0.0
            )
            start = end - incoming
            end = start + clip.playback_duration
            placements.append(VideoPlacement(
                clip_id=clip.id, start=start, end=end,
                incoming_overlap=incoming,
                outgoing_overlap=clip.transition_out.duration if clip.transition_out else 0.0,
            ))
        return tuple(placements)

    @property
    def duration(self) -> float:
        """Final video end in seconds (zero for a blank project)."""
        placements = self.video_placements
        return placements[-1].end if placements else 0.0

    @property
    def export_settings(self) -> ExportSettings:
        """MP4 canvas from the saved preset and first clip's display orientation.

        Square sources count as landscape. Mixed source dimensions/frame rates
        do not change the canvas or output frame rate when orientation is auto.
        """
        if not self.video_clips:
            raise ProjectValidationError("An export canvas requires a video clip")
        source = self.get_media(self.video_clips[0].media_id)
        if source.width is None or source.height is None:
            raise ProjectValidationError("The first clip has no video dimensions")
        orientation = self.export_preset.orientation
        if orientation == "auto":
            orientation = "portrait" if source.width < source.height else "landscape"
        size = _RESOLUTION_SIZE[self.export_preset.resolution]
        width, height = reversed(size) if orientation == "portrait" else size
        return ExportSettings(
            width=width, height=height, fps=self.export_preset.fps,
            format=self.export_preset.format,
        )

    def get_media(self, media_id: str) -> MediaInfo:
        for source in self.media:
            if source.id == media_id:
                return source
        raise ProjectValidationError(f"Unknown media ID: {media_id}")

    def get_video_clip(self, clip_id: str) -> VideoClip:
        for clip in self.video_clips:
            if clip.id == clip_id:
                return clip
        raise ProjectValidationError(f"Unknown video clip ID: {clip_id}")

    def import_media(self, path: str | Path, ffprobe: str) -> tuple[EditorProject, MediaInfo]:
        source = probe_media(path, ffprobe)
        return replace(self, media=(*self.media, source)), source

    def add_video(
        self, media_id: str, *, source_in: float = 0.0,
        source_out: float | None = None, speed: float = 1.0,
        volume: float = 1.0, index: int | None = None,
    ) -> tuple[EditorProject, VideoClip]:
        source = self.get_media(media_id)
        if source.video_duration is None:
            raise ProjectValidationError(f"Media {media_id} has no video stream")
        clip = VideoClip(
            media_id=media_id, source_in=source_in,
            source_out=source.video_duration if source_out is None else source_out,
            speed=speed, volume=volume,
        )
        if index is None:
            index = len(self.video_clips)
        _integer(index, "Video insertion index")
        if index > len(self.video_clips):
            raise ProjectValidationError("Video insertion index is out of range")
        if index and index < len(self.video_clips) and (
            self.video_clips[index - 1].transition_out is not None
        ):
            raise ProjectValidationError(
                "Remove the preceding dissolve before inserting between its clips"
            )
        return replace(
            self, video_clips=(*self.video_clips[:index], clip, *self.video_clips[index:])
        ), clip

    def add_audio(
        self, media_id: str, *, start: float, source_in: float = 0.0,
        source_out: float | None = None, volume: float = 1.0,
    ) -> tuple[EditorProject, AudioClip]:
        source = self.get_media(media_id)
        if source.audio_duration is None:
            raise ProjectValidationError(f"Media {media_id} has no audio stream")
        clip = AudioClip(
            media_id=media_id, source_in=source_in,
            source_out=source.audio_duration if source_out is None else source_out,
            start=start, volume=volume,
        )
        return replace(self, audio_clips=(*self.audio_clips, clip)), clip

    def add_text(
        self, text: str, *, start: float, end: float, x: float = 0.5,
        y: float = 0.9, font_size: int = 48, color: str = "#FFFFFF",
    ) -> tuple[EditorProject, TextOverlay]:
        overlay = TextOverlay(
            text=text, start=start, end=end, x=x, y=y,
            font_size=font_size, color=color,
        )
        return replace(self, text_overlays=(*self.text_overlays, overlay)), overlay

    def replace_video_clip(self, clip: VideoClip) -> EditorProject:
        if not isinstance(clip, VideoClip):
            raise ProjectValidationError("Expected a video clip")
        index = next(
            (i for i, current in enumerate(self.video_clips) if current.id == clip.id), None
        )
        if index is None:
            raise ProjectValidationError(f"Unknown video clip ID: {clip.id}")
        return replace(self, video_clips=(
            *self.video_clips[:index], clip, *self.video_clips[index + 1:],
        ))

    def replace_audio_clip(self, clip: AudioClip) -> EditorProject:
        if not isinstance(clip, AudioClip):
            raise ProjectValidationError("Expected an audio clip")
        index = next(
            (i for i, current in enumerate(self.audio_clips) if current.id == clip.id), None
        )
        if index is None:
            raise ProjectValidationError(f"Unknown audio clip ID: {clip.id}")
        return replace(self, audio_clips=(
            *self.audio_clips[:index], clip, *self.audio_clips[index + 1:],
        ))

    def replace_text_overlay(self, overlay: TextOverlay) -> EditorProject:
        if not isinstance(overlay, TextOverlay):
            raise ProjectValidationError("Expected a text overlay")
        index = next(
            (i for i, current in enumerate(self.text_overlays)
             if current.id == overlay.id), None
        )
        if index is None:
            raise ProjectValidationError(f"Unknown text overlay ID: {overlay.id}")
        return replace(self, text_overlays=(
            *self.text_overlays[:index], overlay, *self.text_overlays[index + 1:],
        ))

    def remove_video_clip(self, clip_id: str) -> EditorProject:
        self.get_video_clip(clip_id)
        index = next(i for i, clip in enumerate(self.video_clips) if clip.id == clip_id)
        if index and self.video_clips[index - 1].transition_out:
            raise ProjectValidationError(
                "Remove the incoming dissolve before removing its destination clip"
            )
        return replace(
            self, video_clips=self.video_clips[:index] + self.video_clips[index + 1:],
        )

    def remove_audio_clip(self, clip_id: str) -> EditorProject:
        if not any(clip.id == clip_id for clip in self.audio_clips):
            raise ProjectValidationError(f"Unknown audio clip ID: {clip_id}")
        return replace(
            self, audio_clips=tuple(clip for clip in self.audio_clips if clip.id != clip_id),
        )

    def remove_text_overlay(self, overlay_id: str) -> EditorProject:
        if not any(item.id == overlay_id for item in self.text_overlays):
            raise ProjectValidationError(f"Unknown text overlay ID: {overlay_id}")
        return replace(
            self, text_overlays=tuple(
                item for item in self.text_overlays if item.id != overlay_id
            ),
        )

    def remove_media(self, media_id: str) -> EditorProject:
        self.get_media(media_id)
        if any(clip.media_id == media_id for clip in (*self.video_clips, *self.audio_clips)):
            raise ProjectValidationError(f"Media {media_id} is still used by a clip")
        return replace(
            self, media=tuple(item for item in self.media if item.id != media_id),
            _unresolved_media_ids=self._unresolved_media_ids - {media_id},
        )

    def set_dissolve(self, clip_id: str, duration: float | None) -> EditorProject:
        """Set/remove the dissolve to the next clip; updates preserve its ID."""
        clip = self.get_video_clip(clip_id)
        if duration is not None and self.video_clips[-1].id == clip_id:
            raise ProjectValidationError("Last video clip cannot have a transition")
        transition = (
            DissolveTransition(
                duration=duration,
                id=clip.transition_out.id if clip.transition_out else _new_id(),
            ) if duration is not None else None
        )
        return self.replace_video_clip(replace(clip, transition_out=transition))

    def set_fades(self, *, fade_in: float, fade_out: float) -> EditorProject:
        """Set the whole-composition fade lengths (not per-clip effects)."""
        return replace(self, fade_in=fade_in, fade_out=fade_out)

    def set_export_preset(self, preset: ExportPreset) -> EditorProject:
        """Select MP4 resolution, frame rate and orientation for future exports."""
        if not isinstance(preset, ExportPreset):
            raise ProjectValidationError("Expected an export preset")
        return replace(self, export_preset=preset)

    def split_clip(
        self, clip_id: str, playhead: float,
    ) -> tuple[EditorProject, VideoClip]:
        """Split at an absolute output second; the left clip retains its ID.

        The new right clip keeps the original outgoing dissolve and the left
        keeps the incoming dissolve. A split that would overlap a dissolve is
        rejected instead of silently shortening it; composition fades do not
        move because the overall timeline duration does not change.
        """
        _number(playhead, "Split playhead", minimum=0)
        clip = self.get_video_clip(clip_id)
        index = next(i for i, current in enumerate(self.video_clips) if current.id == clip_id)
        placement = self.video_placements[index]
        if not placement.start + _EPSILON < playhead < placement.end - _EPSILON:
            raise ProjectValidationError("Split playhead must be inside the selected clip")
        source_cut = clip.source_in + (playhead - placement.start) * clip.speed
        left = replace(clip, source_out=source_cut, transition_out=None)
        right = replace(clip, id=_new_id(), source_in=source_cut)
        return replace(self, video_clips=(
            *self.video_clips[:index], left, right, *self.video_clips[index + 1:],
        )), right

    def relink_media(
        self, media_id: str, path: str | Path, ffprobe: str,
    ) -> EditorProject:
        """Re-probe a replacement file atomically, retaining its original ID."""
        try:
            self.get_media(media_id)
            source = probe_media(path, ffprobe, media_id=media_id)
            return replace(
                self,
                media=tuple(
                    source if item.id == media_id else item for item in self.media
                ),
                _unresolved_media_ids=self._unresolved_media_ids - {media_id},
            )
        except (MissingMediaError, MediaProbeError, ProjectValidationError) as exc:
            raise MediaRelinkError(
                f"Cannot relink media {media_id} to {path}: {exc}"
            ) from exc

    def save(self, path: str | Path) -> None:
        """Atomically save JSON; media paths are relative to the project if possible."""
        self.validate()
        destination = _path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        media_records = []
        for item in self.media:
            record = asdict(item)
            try:
                record["path"] = Path(
                    os.path.relpath(item.path, destination.parent)
                ).as_posix()
            except ValueError:  # Paths on separate Windows drives cannot be relative.
                record["path"] = str(item.path)
            media_records.append(record)
        payload = {
            "version": SCHEMA_VERSION,
            "media": media_records,
            "video_clips": [asdict(item) for item in self.video_clips],
            "audio_clips": [asdict(item) for item in self.audio_clips],
            "text_overlays": [asdict(item) for item in self.text_overlays],
            "fade_in": self.fade_in,
            "fade_out": self.fade_out,
            "export_preset": asdict(self.export_preset),
        }
        temporary = destination.with_name(f".{destination.name}.{_new_id()}.tmp")
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    @classmethod
    def load(
        cls, path: str | Path, ffprobe: str, *,
        allow_missing_media: bool = False,
    ) -> EditorProject:
        """Load relative to the JSON file, not the current working directory.

        By default, missing sources raise ``MissingMediaError``. With
        ``allow_missing_media=True``, persisted metadata remains available for
        timeline display, but ``validate()`` and ``save()`` reject the project
        until every missing ID is explicitly re-probed via ``relink_media``.
        """
        if not isinstance(allow_missing_media, bool):
            raise ProjectValidationError("allow_missing_media must be a boolean")
        location = _path(path)
        try:
            data = json.loads(location.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise ProjectValidationError(f"Invalid project JSON {location}: {exc}") from exc
        if not isinstance(data, dict) or data.keys() != {
            "version", "media", "video_clips", "audio_clips", "text_overlays",
            "fade_in", "fade_out", "export_preset",
        }:
            raise ProjectValidationError("Invalid editor project fields")
        if type(data["version"]) is not int or data["version"] != SCHEMA_VERSION:
            raise ProjectValidationError(
                f"Unsupported editor project version: {data['version']!r}"
            )
        for name in ("media", "video_clips", "audio_clips", "text_overlays"):
            if not isinstance(data[name], list):
                raise ProjectValidationError(f"Project {name} must be an array")

        media: list[MediaInfo] = []
        missing: dict[str, Path] = {}
        for raw in data["media"]:
            if not isinstance(raw, dict) or not isinstance(raw.get("path"), str) or (
                not raw["path"].strip()
            ):
                raise ProjectValidationError("Media record requires a path")
            saved_path = Path(raw["path"]).expanduser()
            source_path = _path(
                saved_path if saved_path.is_absolute() else location.parent / saved_path
            )
            stored = _record({**raw, "path": source_path}, MediaInfo, "media")
            if source_path.is_file():
                media.append(probe_media(source_path, ffprobe, media_id=stored.id))
            else:
                media.append(stored)
                missing[stored.id] = source_path
        if missing and not allow_missing_media:
            raise MissingMediaError(missing)

        videos: list[VideoClip] = []
        for raw in data["video_clips"]:
            if not isinstance(raw, dict):
                raise ProjectValidationError("Video clip must be a JSON object")
            if "transition_out" not in raw:
                raise ProjectValidationError("Video clip is missing transition_out")
            transition = raw.get("transition_out")
            if transition is not None:
                transition = _record(
                    transition, DissolveTransition, "dissolve transition"
                )
            videos.append(_record(
                {**raw, "transition_out": transition}, VideoClip, "video clip"
            ))
        return cls(
            media=tuple(media), video_clips=tuple(videos),
            audio_clips=tuple(
                _record(raw, AudioClip, "audio clip") for raw in data["audio_clips"]
            ),
            text_overlays=tuple(
                _record(raw, TextOverlay, "text overlay")
                for raw in data["text_overlays"]
            ),
            fade_in=data["fade_in"],
            fade_out=data["fade_out"],
            export_preset=_record(data["export_preset"], ExportPreset, "export preset"),
            _unresolved_media_ids=frozenset(missing),
        )


__all__ = [
    "AudioClip", "DissolveTransition", "EditorProject", "ExportPreset", "ExportSettings",
    "EXPORT_FRAME_RATES", "EXPORT_ORIENTATIONS", "EXPORT_RESOLUTIONS", "MediaInfo",
    "MediaProbeError", "MediaRelinkError", "MissingMediaError", "ProjectValidationError",
    "TextOverlay", "VideoClip", "VideoPlacement", "probe_media",
]
