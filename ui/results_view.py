"""Scrollable, searchable, editable panel showing timestamped transcript segments."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.engine import Segment


def _format_hms(seconds: float) -> str:
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class _SpeakerButton(QPushButton):
    """Checkable speaker filter button; double-click requests a rename."""

    double_clicked = Signal(str)

    def __init__(self, name: str, parent=None):
        super().__init__(name, parent)
        self._speaker_name = name
        self.setCheckable(True)

    def mouseDoubleClickEvent(self, event) -> None:
        self.double_clicked.emit(self._speaker_name)
        super().mouseDoubleClickEvent(event)


class ResultsView(QWidget):
    """Timestamped transcript table with search, inline text editing, a
    speaker filter strip, and clickable timestamps (seek the player)."""

    COLUMNS = ("Start", "Speaker", "Text")

    timestamp_clicked = Signal(float)  # start seconds of the clicked row
    segments_changed = Signal()  # a segment's text or speaker was edited

    def __init__(self, parent=None):
        super().__init__(parent)
        self._segments: list[Segment] = []
        self._search_query = ""
        self._speaker_filter: Optional[str] = None
        self._strip_speakers: list[str] = []  # speakers in first-seen order
        self._strip_buttons: list[_SpeakerButton] = []

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Search transcript...")
        self.search_box.textChanged.connect(self._filter_rows)

        # Speaker strip: "All" + one button per speaker. Single-click
        # filters the table to that speaker; double-click renames them
        # (replaces the old post-transcription SpeakerRenameDialog).
        self._speaker_strip = QHBoxLayout()
        self._speaker_strip.setContentsMargins(0, 0, 0, 0)
        self._speaker_strip.addStretch(1)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellClicked.connect(self._on_cell_clicked)

        layout = QVBoxLayout(self)
        layout.addWidget(self.search_box)
        layout.addLayout(self._speaker_strip)
        layout.addWidget(self.table)

    def clear(self) -> None:
        self._segments = []
        self._speaker_filter = None
        self._strip_speakers = []
        self._rebuild_speaker_strip()
        self.table.setRowCount(0)

    def add_segment(self, segment: Segment) -> None:
        self._segments.append(segment)
        self._append_row(segment)
        # A new speaker mid-transcription gets a strip button right away;
        # rebuilding only on a new name keeps live updates cheap.
        if segment.speaker and segment.speaker not in self._strip_speakers:
            self._strip_speakers.append(segment.speaker)
            self._rebuild_speaker_strip()

    def set_segments(self, segments: list[Segment]) -> None:
        self.clear()
        for segment in segments:
            self.add_segment(segment)

    def segments(self) -> list[Segment]:
        return list(self._segments)

    def rename_speaker(self, old_name: str, new_name: str) -> None:
        """Rename a speaker everywhere: the stored segments and column 1
        of the table. No-op on a blank name or when nothing matches."""
        new_name = (new_name or "").strip()
        if not old_name or not new_name or old_name == new_name:
            return
        changed = False
        for segment in self._segments:
            if segment.speaker == old_name:
                segment.speaker = new_name
                changed = True
        if not changed:
            return
        if self._speaker_filter == old_name:
            self._speaker_filter = new_name
        try:
            self._strip_speakers[self._strip_speakers.index(old_name)] = new_name
        except ValueError:
            pass
        self._refresh_column_speakers()
        self._rebuild_speaker_strip()
        self._filter_rows()
        self.segments_changed.emit()

    def _refresh_column_speakers(self) -> None:
        self.table.blockSignals(True)
        for row, segment in enumerate(self._segments):
            item = self.table.item(row, 1)
            if item is not None:
                item.setText(segment.speaker or "")
        self.table.blockSignals(False)

    def _rebuild_speaker_strip(self) -> None:
        # Drop the old buttons (the stretch at the end stays).
        for button in self._strip_buttons:
            self._speaker_strip.removeWidget(button)
            button.deleteLater()
        self._strip_buttons = []
        if not self._strip_speakers:
            return
        for name in ["All"] + self._strip_speakers:
            button = _SpeakerButton(name, self)
            button.clicked.connect(self._on_speaker_filter_clicked)
            button.double_clicked.connect(self._on_speaker_rename_requested)
            button.setChecked(name == (self._speaker_filter or "All"))
            # Insert before the trailing stretch.
            self._speaker_strip.insertWidget(self._speaker_strip.count() - 1, button)
            self._strip_buttons.append(button)

    def _on_speaker_filter_clicked(self) -> None:
        button = self.sender()
        if button is None:
            return
        name = button.text()
        self._speaker_filter = None if name == "All" else name
        for other in self._strip_buttons:
            other.setChecked(other is button)
        self._filter_rows()

    def _on_speaker_rename_requested(self, name: str) -> None:
        if name == "All":
            return
        new_name, ok = QInputDialog.getText(self, "Rename speaker", f"Rename {name} to:")
        if ok:
            self.rename_speaker(name, new_name)

    def _append_row(self, segment: Segment) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)

        start_item = QTableWidgetItem(_format_hms(segment.start))
        start_item.setFlags(start_item.flags() & ~Qt.ItemIsEditable)

        self.table.blockSignals(True)
        self.table.setItem(row, 0, start_item)
        self.table.setItem(row, 1, QTableWidgetItem(segment.speaker or ""))
        self.table.setItem(row, 2, QTableWidgetItem(segment.text))
        self.table.blockSignals(False)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        row = item.row()
        if row >= len(self._segments):
            return
        segment = self._segments[row]
        if item.column() == 1:
            segment.speaker = item.text() or None
        elif item.column() == 2:
            segment.text = item.text()
        else:
            return
        self.segments_changed.emit()

    def _on_cell_clicked(self, row: int, _column: int) -> None:
        if 0 <= row < len(self._segments):
            self.timestamp_clicked.emit(self._segments[row].start)

    def _filter_rows(self, query: str | None = None) -> None:
        if query is not None:
            self._search_query = query.lower()
        for row in range(self.table.rowCount()):
            text_item = self.table.item(row, 2)
            speaker_item = self.table.item(row, 1)
            speaker = speaker_item.text() if speaker_item else ""
            if self._speaker_filter is not None and speaker != self._speaker_filter:
                self.table.setRowHidden(row, True)
                continue
            haystack = f"{text_item.text() if text_item else ''} {speaker}".lower()
            self.table.setRowHidden(row, self._search_query not in haystack)
