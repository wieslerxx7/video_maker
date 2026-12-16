"""Editable, undoable Qt timeline for an immutable :class:`EditorProject`."""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace

from PySide6.QtCore import QPoint, QPointF, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
    QWidget,
)

from app.core.editor_project import EditorProject, ProjectValidationError

_GUTTER = 100
_RULER_HEIGHT = 36
_ROW_HEIGHT = 46
_ROW_GAP = 9
_HANDLE_WIDTH = 8
_MIN_ZOOM = 12.0
_MAX_ZOOM = 400.0
_SCROLL_MARGIN = 32
_SCROLL_STEP = 28


@dataclass
class _Drag:
    kind: str
    item_id: str | None
    part: str
    press_time: float
    current_time: float
    viewport_pos: QPoint


class _ProjectEdit(QUndoCommand):
    def __init__(
        self, timeline: EditorTimeline, updated: EditorProject, description: str,
    ) -> None:
        super().__init__(description)
        self.timeline = timeline
        self.before = timeline.project
        self.after = updated
        self.before_selection = timeline.selected_item
        self.after_selection = (
            self.before_selection
            if timeline._contains(updated, self.before_selection) else None
        )

    def redo(self) -> None:
        self.timeline._restore(self.after, self.after_selection)

    def undo(self) -> None:
        self.timeline._restore(self.before, self.before_selection)


class EditorTimeline(QGraphicsView):
    """Video, imported-audio and text lanes; all edits share ``undo_stack``.

    ``project_changed(project)`` fires on edits, undo, redo and project loads.
    ``selection_changed(kind, id)`` uses ``"", ""`` for no selection; kinds
    are ``video``, ``audio``, ``text`` and ``transition`` (dissolve ID).
    ``seek_requested(seconds)`` is emitted for user seeks, not playback updates
    supplied through ``set_playhead``. Failed edits emit ``error(message)``;
    successful edits that remove dissolves emit ``edit_warning(message)``.
    """

    project_changed = Signal(object)
    selection_changed = Signal(str, str)
    seek_requested = Signal(float)
    error = Signal(str)
    edit_error = Signal(str)
    edit_warning = Signal(str)

    def __init__(
        self, project: EditorProject | None = None, parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._project = project if project is not None else EditorProject()
        if not isinstance(self._project, EditorProject):
            raise TypeError("Expected an EditorProject")
        self._project.validate(require_media=False)
        self._selected: tuple[str, str] | None = None
        self._playhead = 0.0
        self._pixels_per_second = 60.0
        self._drag: _Drag | None = None
        self._row_y: dict[tuple[str, str], float] = {}
        self._audio_rows: dict[str, int] = {}
        self._text_rows: dict[str, int] = {}
        self._height = 0.0

        self.setScene(QGraphicsScene(self))
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumHeight(175)
        self.undo_stack = QUndoStack(self)
        self.edit_error.connect(self.error.emit)
        self._drag_scroll_timer = QTimer(self)
        self._drag_scroll_timer.setInterval(30)
        self._drag_scroll_timer.timeout.connect(self._auto_scroll_drag)
        self._render()

    @property
    def project(self) -> EditorProject:
        return self._project

    @property
    def selected_item(self) -> tuple[str, str] | None:
        return self._selected

    @property
    def playhead(self) -> float:
        return self._playhead

    @property
    def pixels_per_second(self) -> float:
        return self._pixels_per_second

    def set_project(
        self, project: EditorProject, *, clear_history: bool = True,
    ) -> bool:
        """Load a document, or record a replacement when retaining history."""
        if not clear_history:
            return self.apply_project(project, "Replace project")
        if not self._validate_project(project):
            return False
        self.undo_stack.clear()
        self._playhead = 0.0
        self._restore(project, None)
        self.undo_stack.setClean()
        return True

    def apply_project(self, updated: EditorProject, description: str) -> bool:
        """Record one complete model edit, including edits made by the parent UI."""
        if not isinstance(description, str) or not description.strip():
            self.edit_error.emit("An edit description is required")
            return False
        if not self._validate_project(updated):
            return False
        if updated == self._project:
            return False
        self.undo_stack.push(_ProjectEdit(self, updated, description))
        return True

    def mark_clean(self) -> None:
        """Call after a successful save; ``undo_stack.isClean()`` tracks changes."""
        self.undo_stack.setClean()

    def select_item(self, kind: str | None, item_id: str | None = None) -> bool:
        """Select an item by model ID, or pass ``None`` to clear the selection."""
        selection = None if kind is None and item_id is None else (kind, item_id)
        if selection is not None and not self._contains(self._project, selection):
            self.edit_error.emit(f"Unknown timeline item: {kind} {item_id}")
            return False
        if selection != self._selected:
            self._selected = selection
            self._render()
            self._emit_selection()
        return True

    def set_playhead(self, seconds: float) -> bool:
        """Update the playhead from playback without requesting a second seek."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or (
            not math.isfinite(seconds)
        ):
            self.edit_error.emit("Playhead must be a finite number of seconds")
            return False
        self._playhead = max(0.0, min(float(seconds), self._project.duration))
        self.scene().update()
        return True

    def set_zoom(self, pixels_per_second: float) -> bool:
        """Set horizontal zoom, keeping the time at the viewport center fixed."""
        if isinstance(pixels_per_second, bool) or not isinstance(
            pixels_per_second, (int, float)
        ) or not math.isfinite(pixels_per_second) or pixels_per_second <= 0:
            self.edit_error.emit("Timeline zoom must be a positive finite number")
            return False
        self._zoom(float(pixels_per_second), self.viewport().rect().center())
        return True

    def set_dissolve(self, clip_id: str, duration: float | None) -> bool:
        """Create, change or remove the dissolve after a non-last video clip."""
        return self._attempt(
            "Edit dissolve", lambda: self._project.set_dissolve(clip_id, duration),
        )

    def split_selected(self) -> bool:
        """Split the selected video clip, reporting an invalid cut via edit_error."""
        if self._selected is None or self._selected[0] != "video":
            self.edit_error.emit("Select a video clip before splitting")
            return False
        clip_id = self._selected[1]
        return self._attempt(
            "Split video clip",
            lambda: self._project.split_clip(clip_id, self._playhead)[0],
        )

    def split_at_playhead(self) -> bool:
        """Alias for ``split_selected``."""
        return self.split_selected()

    def delete_selected(self) -> bool:
        """Delete the selection; detach affected dissolves before removing video."""
        if self._selected is None:
            self.edit_error.emit("Select a timeline item before deleting")
            return False
        kind, item_id = self._selected
        if kind == "transition":
            return self.set_dissolve(self._transition_owner(item_id).id, None)
        if kind == "audio":
            return self._attempt(
                "Delete audio clip", lambda: self._project.remove_audio_clip(item_id),
            )
        if kind == "text":
            return self._attempt(
                "Delete text overlay",
                lambda: self._project.remove_text_overlay(item_id),
            )
        index = next(
            i for i, clip in enumerate(self._project.video_clips) if clip.id == item_id
        )
        clips = self._project.video_clips
        incoming = index > 0 and clips[index - 1].transition_out is not None
        removed = int(incoming) + int(clips[index].transition_out is not None)

        def delete_video() -> EditorProject:
            project = self._project
            if incoming:
                project = project.set_dissolve(clips[index - 1].id, None)
            return project.remove_video_clip(item_id)

        changed = self._attempt("Delete video clip", delete_video)
        if changed and removed:
            self._warn_removed_dissolves(removed)
        return changed

    def _validate_project(self, project: EditorProject) -> bool:
        if not isinstance(project, EditorProject):
            self.edit_error.emit("Expected an EditorProject")
            return False
        try:
            project.validate(require_media=False)
        except ProjectValidationError as exc:
            self.edit_error.emit(str(exc))
            return False
        return True

    def _attempt(
        self, description: str, operation: Callable[[], EditorProject],
    ) -> bool:
        try:
            updated = operation()
        except ProjectValidationError as exc:
            self.edit_error.emit(f"{description}: {exc}")
            return False
        return self.apply_project(updated, description)

    @staticmethod
    def _contains(
        project: EditorProject, selection: tuple[str, str] | None,
    ) -> bool:
        if selection is None:
            return False
        kind, item_id = selection
        if kind == "video":
            return any(clip.id == item_id for clip in project.video_clips)
        if kind == "transition":
            return any(
                clip.transition_out is not None
                and clip.transition_out.id == item_id
                for clip in project.video_clips
            )
        if kind == "audio":
            return any(clip.id == item_id for clip in project.audio_clips)
        if kind == "text":
            return any(item.id == item_id for item in project.text_overlays)
        return False

    def _transition_owner(self, transition_id: str):
        return next(
            clip for clip in self._project.video_clips
            if clip.transition_out is not None
            and clip.transition_out.id == transition_id
        )

    def _restore(
        self, project: EditorProject, selection: tuple[str, str] | None,
    ) -> None:
        old_selection = self._selected
        self._project = project
        self._selected = selection if self._contains(project, selection) else None
        self._playhead = min(self._playhead, project.duration)
        self._drag_scroll_timer.stop()
        self._drag = None
        self._render()
        self.project_changed.emit(project)
        if old_selection != self._selected:
            self._emit_selection()

    def _emit_selection(self) -> None:
        self.selection_changed.emit(*(self._selected or ("", "")))

    def _warn_removed_dissolves(self, count: int) -> None:
        self.edit_warning.emit(
            f"Removed {count} dissolve(s) whose video boundary changed"
        )

    def _x(self, seconds: float) -> float:
        return _GUTTER + seconds * self._pixels_per_second

    def _time_at(self, scene_x: float) -> float:
        return (scene_x - _GUTTER) / self._pixels_per_second

    @staticmethod
    def _stack_rows(items: tuple) -> tuple[dict[str, int], int]:
        ends: list[float] = []
        positions: dict[str, int] = {}
        for item in sorted(items, key=lambda value: (value.start, value.id)):
            end = item.end
            row = next(
                (i for i, occupied_until in enumerate(ends)
                 if item.start >= occupied_until), len(ends),
            )
            if row == len(ends):
                ends.append(end)
            else:
                ends[row] = end
            positions[item.id] = row
        return positions, max(1, len(ends))

    def _render(self) -> None:
        scene = self.scene()
        scene.clear()
        self._row_y.clear()
        self._audio_rows, audio_count = self._stack_rows(self._project.audio_clips)
        self._text_rows, text_count = self._stack_rows(self._project.text_overlays)
        self._video_y = _RULER_HEIGHT + 10
        self._audio_y = self._video_y + _ROW_HEIGHT + 17
        self._text_y = self._audio_y + audio_count * (
            _ROW_HEIGHT + _ROW_GAP
        ) + 8
        self._height = self._text_y + text_count * (
            _ROW_HEIGHT + _ROW_GAP
        ) + 12
        self._update_scene_rect()

        for index, (clip, placement) in enumerate(
            zip(self._project.video_clips, self._project.video_placements)
        ):
            name = self._project.get_media(clip.media_id).path.name
            tooltip = (
                f"Video {index + 1}: {name}\n"
                f"Timeline: {placement.start:.2f}–{placement.end:.2f} s\n"
                f"Source: {clip.source_in:.2f}–{clip.source_out:.2f} s\n"
                f"Speed: {clip.speed:g}×  Volume: {clip.volume:g}\n"
                "拖动片段主体到另一视频上调整顺序；拖动两端裁切"
            )
            self._add_clip(
                "video", clip.id, placement.start, placement.end,
                self._video_y, f"{index + 1}  {name}", tooltip, "#345977",
                z=10 + index,
            )
        for clip in self._project.audio_clips:
            y = self._audio_y + self._audio_rows[clip.id] * (
                _ROW_HEIGHT + _ROW_GAP
            )
            name = self._project.get_media(clip.media_id).path.name
            self._add_clip(
                "audio", clip.id, clip.start, clip.end, y, f"♪  {name}",
                f"Imported audio: {name}\n"
                f"Timeline: {clip.start:.2f}–{clip.end:.2f} s\n"
                f"Source: {clip.source_in:.2f}–{clip.source_out:.2f} s\n"
                f"Volume: {clip.volume:g}\nDrag body to move; drag edges to trim",
                "#446c55",
            )
        for overlay in self._project.text_overlays:
            y = self._text_y + self._text_rows[overlay.id] * (
                _ROW_HEIGHT + _ROW_GAP
            )
            preview = overlay.text.replace("\n", " ")[:32]
            self._add_clip(
                "text", overlay.id, overlay.start, overlay.end, y,
                f"T  {preview}",
                f"Text: {overlay.text}\n"
                f"Timeline: {overlay.start:.2f}–{overlay.end:.2f} s\n"
                f"Font: {overlay.font_size}  Color: {overlay.color}\n"
                f"Position: ({overlay.x:g}, {overlay.y:g})\n"
                "Drag body to move; drag edges to trim",
                "#76577b",
            )
        for clip, placement in zip(
            self._project.video_clips, self._project.video_placements
        ):
            if clip.transition_out is None:
                continue
            duration = clip.transition_out.duration
            width = max(6.0, duration * self._pixels_per_second)
            marker = QGraphicsRectItem(0, 0, width, 16)
            marker.setPos(
                self._x(placement.end - duration), self._video_y + _ROW_HEIGHT - 16,
            )
            marker.setBrush(QColor("#c79548"))
            marker.setPen(QPen(
                QColor("#ffe4a3") if self._selected == (
                    "transition", clip.transition_out.id,
                )
                else QColor("#66441e"),
                2 if self._selected == (
                    "transition", clip.transition_out.id,
                ) else 1,
            ))
            marker.setZValue(100)
            marker.setCursor(Qt.CursorShape.SizeHorCursor)
            marker.setData(
                0, ("transition", clip.transition_out.id, "transition"),
            )
            marker.setToolTip(
                f"Dissolve: {duration:.2f} s\n"
                "Drag to adjust length; Delete to remove"
            )
            scene.addItem(marker)
            if width > 65:
                label = QGraphicsSimpleTextItem(f"叠化 {duration:g}s", marker)
                label.setBrush(QColor("#1c222b"))
                label.setPos(3, -2)
                label.setData(
                    0, ("transition", clip.transition_out.id, "transition"),
                )
        scene.update()

    def _add_clip(
        self, kind: str, item_id: str, start: float, end: float,
        y: float, label: str, tooltip: str, color: str, *, z: int = 10,
    ) -> None:
        width = max(2.0, (end - start) * self._pixels_per_second)
        item = QGraphicsRectItem(0, 0, width, _ROW_HEIGHT)
        item.setPos(self._x(start), y)
        item.setBrush(QColor(color))
        item.setPen(QPen(
            QColor("#ffcf76") if self._selected == (kind, item_id)
            else QColor("#243242"),
            2 if self._selected == (kind, item_id) else 1,
        ))
        item.setZValue(z)
        item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemClipsChildrenToShape)
        item.setCursor(Qt.CursorShape.OpenHandCursor)
        item.setData(0, (kind, item_id, "body"))
        item.setToolTip(tooltip)
        self.scene().addItem(item)
        self._row_y[kind, item_id] = y

        if width > 25:
            text = QGraphicsSimpleTextItem(label, item)
            font = QFont()
            font.setPointSize(9)
            text.setFont(font)
            text.setBrush(QColor("#f4f4f4"))
            text.setPos(11, 11)
            text.setData(0, (kind, item_id, "body"))
            text.setToolTip(tooltip)

        handle_width = min(_HANDLE_WIDTH, width / 3)
        for part, x in (("left", 0), ("right", width - handle_width)):
            handle = QGraphicsRectItem(
                0, 0, handle_width, _ROW_HEIGHT, item,
            )
            handle.setPos(x, 0)
            handle.setPen(QPen(Qt.PenStyle.NoPen))
            handle.setBrush(QColor("#dce8f3"))
            handle.setZValue(2)
            handle.setCursor(Qt.CursorShape.SizeHorCursor)
            handle.setData(0, (kind, item_id, part))
            handle.setToolTip(f"{tooltip}\nDrag {part} edge to trim")

    def _update_scene_rect(self) -> None:
        if self.scene() is not None:
            self.scene().setSceneRect(QRectF(
                0, 0, max(
                    float(self.viewport().width() + 2),
                    self._x(self._project.duration) +
                    max(120.0, self.viewport().width() / 3),
                ), self._height,
            ))

    @staticmethod
    def _tick_label(seconds: float, step: float) -> str:
        minutes, remaining = divmod(seconds, 60)
        if step < 1:
            return f"{int(minutes):02d}:{remaining:04.1f}"
        if minutes >= 60:
            hours, minutes = divmod(int(minutes), 60)
            return f"{hours:02d}:{minutes:02d}:{int(remaining):02d}"
        return f"{int(minutes):02d}:{int(remaining):02d}"

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:  # noqa: N802
        painter.fillRect(rect, QColor("#151b24"))
        painter.fillRect(
            QRectF(rect.left(), 0, rect.width(), _RULER_HEIGHT),
            QColor("#252d39"),
        )
        lanes = (
            ("视频", self._video_y, 1, "#1c2a38"),
            ("音频", self._audio_y, max(1, len(set(self._audio_rows.values()))),
             "#1c302c"),
            ("文字", self._text_y, max(1, len(set(self._text_rows.values()))),
             "#302738"),
        )
        for name, first_y, count, color in lanes:
            for row in range(count):
                y = first_y + row * (_ROW_HEIGHT + _ROW_GAP)
                painter.fillRect(
                    QRectF(rect.left(), y, rect.width(), _ROW_HEIGHT),
                    QColor(color),
                )
                painter.fillRect(
                    QRectF(0, y, _GUTTER - 3, _ROW_HEIGHT),
                    QColor("#28313d"),
                )
                painter.setPen(QColor("#d3d9e3"))
                painter.drawText(
                    QRectF(9, y, _GUTTER - 15, _ROW_HEIGHT),
                    Qt.AlignmentFlag.AlignVCenter,
                    f"{name} {row + 1}" if row else name,
                )

        raw_step = 80 / self._pixels_per_second
        magnitude = 10 ** math.floor(math.log10(raw_step))
        step = next(
            value * magnitude for value in (1, 2, 5, 10)
            if value * magnitude >= raw_step
        )
        first = max(0, math.floor(self._time_at(rect.left()) / step))
        last = min(
            math.ceil(self._project.duration / step) + 1,
            math.ceil(self._time_at(rect.right()) / step),
        )
        painter.setPen(QPen(QColor("#8f9dad"), 1))
        for number in range(first, last + 1):
            x = self._x(number * step)
            painter.drawLine(
                QPointF(x, _RULER_HEIGHT - 11),
                QPointF(x, _RULER_HEIGHT),
            )
            painter.drawText(
                QRectF(x + 4, 3, 88, 20),
                self._tick_label(number * step, step),
            )
        painter.setPen(QPen(QColor("#677584"), 1))
        painter.drawLine(
            QPointF(_GUTTER, 0), QPointF(_GUTTER, self._height),
        )

    def drawForeground(self, painter: QPainter, rect: QRectF) -> None:  # noqa: N802
        if self._drag is not None and self._drag.part != "playhead":
            drag = self._drag
            delta = drag.current_time - drag.press_time
            if abs(delta * self._pixels_per_second) >= 3:
                y = self._row_y.get((drag.kind, drag.item_id), self._video_y)
                if drag.kind == "transition":
                    y = self._video_y
                painter.setPen(QPen(QColor("#f6d184"), 2, Qt.PenStyle.DashLine))
                if drag.part == "body" and drag.kind == "video":
                    index = self._video_insert_index(drag)
                    original = self._project.video_clips
                    if index != next(
                        i for i, clip in enumerate(original) if clip.id == drag.item_id
                    ):
                        remaining = [
                            clip for clip in original if clip.id != drag.item_id
                        ]
                        placements = {
                            place.clip_id: place
                            for place in self._project.video_placements
                        }
                        boundary = (
                            placements[remaining[index].id].start
                            if index < len(remaining)
                            else placements[remaining[-1].id].end
                        )
                        x = self._x(boundary)
                        painter.setPen(QPen(QColor("#f6d184"), 3))
                        painter.drawLine(
                            QPointF(x, y - 5), QPointF(x, y + _ROW_HEIGHT + 5),
                        )
                        painter.setBrush(QColor("#f6d184"))
                        painter.drawPolygon(QPolygonF([
                            QPointF(x - 6, y - 6), QPointF(x + 6, y - 6),
                            QPointF(x, y),
                        ]))
                elif drag.part == "body" and drag.kind in ("audio", "text"):
                    clips = (
                        self._project.audio_clips if drag.kind == "audio"
                        else self._project.text_overlays
                    )
                    clip = next(c for c in clips if c.id == drag.item_id)
                    painter.setBrush(QColor(246, 209, 132, 45))
                    painter.drawRect(QRectF(
                        self._x(clip.start + delta), y,
                        (clip.end - clip.start) * self._pixels_per_second,
                        _ROW_HEIGHT,
                    ))
                else:
                    x = self._x(drag.current_time)
                    painter.drawLine(QPointF(x, y - 3),
                                     QPointF(x, y + _ROW_HEIGHT + 3))

        x = self._x(self._playhead)
        painter.setPen(QPen(QColor("#f06964"), 2))
        painter.drawLine(QPointF(x, 0), QPointF(x, self._height))
        painter.setPen(QPen(Qt.PenStyle.NoPen))
        painter.setBrush(QColor("#f06964"))
        painter.drawPolygon(QPolygonF([
            QPointF(x - 7, 0), QPointF(x + 7, 0), QPointF(x, 10),
        ]))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_scene_rect()

    def _zoom(self, zoom: float, anchor: QPoint) -> None:
        zoom = max(_MIN_ZOOM, min(_MAX_ZOOM, zoom))
        if zoom == self._pixels_per_second:
            return
        anchored_time = self._time_at(self.mapToScene(anchor).x())
        self._pixels_per_second = zoom
        self._render()
        self.horizontalScrollBar().setValue(
            round(self._x(anchored_time) - anchor.x()),
        )

    def wheelEvent(self, event) -> None:  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._zoom(
                self._pixels_per_second * 1.2 ** (event.angleDelta().y() / 120),
                event.position().toPoint(),
            )
            event.accept()
        elif event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - event.angleDelta().y())
            event.accept()
        else:
            super().wheelEvent(event)

    def _hit(self, pos: QPoint) -> tuple[str, str, str] | None:
        item = self.itemAt(pos)
        while item is not None:
            data = item.data(0)
            if isinstance(data, tuple) and len(data) == 3:
                return data
            item = item.parentItem()
        return None

    def _video_insert_index(self, drag: _Drag) -> int:
        original = self._project.video_clips
        hit = self._hit(drag.viewport_pos)
        if hit is not None and hit[0] == "video":
            return next(
                i for i, clip in enumerate(original) if clip.id == hit[1]
            )
        placements = self._project.video_placements
        for index, (clip, place) in enumerate(zip(original, placements)):
            if clip.id != drag.item_id and place.start <= drag.current_time < place.end:
                return index
        remaining = [
            place for clip, place in zip(original, placements)
            if clip.id != drag.item_id
        ]
        return next(
            (i for i, place in enumerate(remaining)
             if drag.current_time < place.start),
            len(remaining),
        )

    def _scroll_direction(self, pos: QPoint) -> int:
        margin = min(_SCROLL_MARGIN, max(1, self.viewport().width() // 4))
        if pos.x() < margin:
            return -1
        if pos.x() >= self.viewport().width() - margin:
            return 1
        return 0

    def _update_drag_scroll(self) -> None:
        drag = self._drag
        if drag is None or drag.kind != "video" or drag.part != "body" or (
            not self.isEnabled() or not self.isVisible()
        ):
            self._drag_scroll_timer.stop()
            return
        if abs(drag.current_time - drag.press_time) * self._pixels_per_second < 3:
            self._drag_scroll_timer.stop()
            return
        direction = self._scroll_direction(drag.viewport_pos)
        bar = self.horizontalScrollBar()
        if direction < 0 and bar.value() > bar.minimum() or (
            direction > 0 and bar.value() < bar.maximum()
        ):
            self._drag_scroll_timer.start()
        else:
            self._drag_scroll_timer.stop()

    def _auto_scroll_drag(self) -> None:
        drag = self._drag
        if drag is None or not self.isEnabled() or not self.isVisible():
            self._drag_scroll_timer.stop()
            return
        direction = self._scroll_direction(drag.viewport_pos)
        bar = self.horizontalScrollBar()
        previous = bar.value()
        bar.setValue(previous + direction * _SCROLL_STEP)
        if bar.value() == previous:
            self._drag_scroll_timer.stop()
            return
        drag.current_time = self._time_at(self.mapToScene(drag.viewport_pos).x())
        self.scene().update()

    def _seek(self, seconds: float) -> None:
        self.set_playhead(seconds)
        self.seek_requested.emit(self._playhead)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self.setFocus()
        self._drag_scroll_timer.stop()
        pos = event.position().toPoint()
        point = self.mapToScene(pos)
        seconds = self._time_at(point.x())
        if point.y() < _RULER_HEIGHT:
            self._drag = _Drag("ruler", None, "playhead", seconds, seconds, pos)
            self._seek(seconds)
        else:
            hit = self._hit(pos)
            if hit is None:
                self.select_item(None)
                self._seek(seconds)
            else:
                kind, item_id, part = hit
                self.select_item(kind, item_id)
                self._drag = _Drag(kind, item_id, part, seconds, seconds, pos)
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag is None:
            hit = self._hit(event.position().toPoint())
            self.viewport().setCursor(
                Qt.CursorShape.SizeHorCursor if hit and hit[2] != "body"
                else Qt.CursorShape.OpenHandCursor if hit
                else Qt.CursorShape.ArrowCursor
            )
            super().mouseMoveEvent(event)
            return
        self._drag.viewport_pos = event.position().toPoint()
        seconds = self._time_at(self.mapToScene(self._drag.viewport_pos).x())
        self._drag.current_time = seconds
        if self._drag.part == "playhead":
            if max(0.0, min(seconds, self._project.duration)) != self._playhead:
                self._seek(seconds)
        else:
            if self._drag.kind == "video" and self._drag.part == "body":
                self._update_drag_scroll()
            self.scene().update()
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton or self._drag is None:
            super().mouseReleaseEvent(event)
            return
        drag = self._drag
        self._drag_scroll_timer.stop()
        drag.viewport_pos = event.position().toPoint()
        drag.current_time = self._time_at(
            self.mapToScene(drag.viewport_pos).x()
        )
        self._drag = None
        if drag.part == "playhead":
            if max(0.0, min(drag.current_time, self._project.duration)) != self._playhead:
                self._seek(drag.current_time)
        elif abs(drag.current_time - drag.press_time) * self._pixels_per_second >= 3 or (
            drag.kind == "video" and drag.part == "body"
            and self._video_insert_index(drag) != next(
                i for i, clip in enumerate(self._project.video_clips)
                if clip.id == drag.item_id
            )
        ):
            self._commit_drag(drag)
        self.scene().update()
        event.accept()

    def _reordered_video(
        self, item_id: str, new_index: int,
    ) -> tuple[EditorProject, int]:
        original = self._project.video_clips
        dragged = next(clip for clip in original if clip.id == item_id)
        remaining = [clip for clip in original if clip.id != item_id]
        if original.index(dragged) == new_index:
            return self._project, 0
        order = remaining[:new_index] + [dragged] + remaining[new_index:]
        old_next = {
            clip.id: original[i + 1].id if i + 1 < len(original) else None
            for i, clip in enumerate(original)
        }
        removed = 0
        for i, clip in enumerate(order):
            next_id = order[i + 1].id if i + 1 < len(order) else None
            if clip.transition_out is not None and old_next[clip.id] != next_id:
                order[i] = replace(clip, transition_out=None)
                removed += 1
        return replace(self._project, video_clips=tuple(order)), removed

    def _commit_drag(self, drag: _Drag) -> None:
        delta = drag.current_time - drag.press_time
        item_id = drag.item_id
        if drag.kind == "transition":
            clip = self._transition_owner(item_id)
            self.set_dissolve(
                clip.id, clip.transition_out.duration - delta,
            )
        elif drag.kind == "video":
            if drag.part == "body":
                try:
                    updated, removed = self._reordered_video(
                        item_id, self._video_insert_index(drag),
                    )
                except ProjectValidationError as exc:
                    self.edit_error.emit(f"Reorder video clips: {exc}")
                    return
                if self.apply_project(updated, "Reorder video clips") and removed:
                    self._warn_removed_dissolves(removed)
            else:
                clip = self._project.get_video_clip(item_id)
                field = "source_in" if drag.part == "left" else "source_out"
                self._attempt(
                    "Trim video clip",
                    lambda: self._project.replace_video_clip(replace(
                        clip, **{field: getattr(clip, field) + delta * clip.speed},
                    )),
                )
        elif drag.kind == "audio":
            clip = next(c for c in self._project.audio_clips if c.id == item_id)
            if drag.part == "body":
                values = {"start": clip.start + delta}
            elif drag.part == "left":
                values = {
                    "start": clip.start + delta,
                    "source_in": clip.source_in + delta,
                }
            else:
                values = {"source_out": clip.source_out + delta}
            self._attempt(
                "Move audio clip" if drag.part == "body" else "Trim audio clip",
                lambda: self._project.replace_audio_clip(replace(clip, **values)),
            )
        elif drag.kind == "text":
            overlay = next(
                item for item in self._project.text_overlays if item.id == item_id
            )
            if drag.part == "body":
                values = {
                    "start": overlay.start + delta, "end": overlay.end + delta,
                }
            else:
                field = "start" if drag.part == "left" else "end"
                values = {field: getattr(overlay, field) + delta}
            self._attempt(
                "Move text overlay" if drag.part == "body"
                else "Trim text overlay",
                lambda: self._project.replace_text_overlay(
                    replace(overlay, **values),
                ),
            )

    def keyPressEvent(self, event) -> None:  # noqa: N802
        control = event.modifiers() & Qt.KeyboardModifier.ControlModifier
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_selected()
        elif control and event.key() == Qt.Key.Key_Z:
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.undo_stack.redo()
            else:
                self.undo_stack.undo()
        elif control and event.key() == Qt.Key.Key_Y:
            self.undo_stack.redo()
        else:
            super().keyPressEvent(event)
            return
        event.accept()
