"""Library tab: browse, search, reopen, re-export, or delete saved transcripts.

Shows every JSON sidecar in the transcript library (see core.library).
This tab has no worker threads: all handlers are plain bound methods
running on the GUI thread, and it never calls QThread.wait() or
QObject.disconnect().
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.library import delete_library_entry, list_library_entries, segments_from_entry
from exporters import export_docx, export_srt, export_txt

COLUMNS = ("Title", "Source", "Date")


def _slugify(name: str) -> str:
    """Filename-safe stem, matching the app's other _slugify helpers."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return slug[:80] or "transcript"


def _format_created(created: str) -> str:
    """Show an ISO-8601 ``created`` value as a local date/time.

    Falls back to the raw string when it can't be parsed.
    """
    try:
        parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return created
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return parsed.strftime("%Y-%m-%d %H:%M")


class LibraryTab(QWidget):
    """Table of saved transcripts with search, open, export, and delete."""

    open_transcript_requested = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._entries: list[dict] = []

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Search library...")
        self.search_box.textChanged.connect(self._on_search_text_changed)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._update_buttons)

        self.open_button = QPushButton("Open")
        self.open_button.clicked.connect(self._on_open_clicked)
        self.export_txt_button = QPushButton("Export .txt")
        self.export_txt_button.clicked.connect(self._on_export_txt_clicked)
        self.export_srt_button = QPushButton("Export .srt")
        self.export_srt_button.clicked.connect(self._on_export_srt_clicked)
        self.export_docx_button = QPushButton("Export .docx")
        self.export_docx_button.clicked.connect(self._on_export_docx_clicked)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self._on_delete_clicked)

        buttons = QHBoxLayout()
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.export_txt_button)
        buttons.addWidget(self.export_srt_button)
        buttons.addWidget(self.export_docx_button)
        buttons.addWidget(self.delete_button)
        buttons.addStretch(1)

        layout = QVBoxLayout(self)
        layout.addWidget(self.search_box)
        layout.addWidget(self.table)
        layout.addLayout(buttons)

        self.refresh()  # also sets initial button state

    # ------------------------------------------------------------------
    # Data
    # ------------------------------------------------------------------
    def refresh(self) -> None:
        """Re-read the library and rebuild the table."""
        self._entries = list_library_entries()
        self.table.setRowCount(len(self._entries))
        for row, entry in enumerate(self._entries):
            self.table.setItem(row, 0, QTableWidgetItem(entry["title"]))
            self.table.setItem(row, 1, QTableWidgetItem(entry["source"]))
            self.table.setItem(row, 2, QTableWidgetItem(_format_created(entry["created"])))
        self._apply_filter()
        self._update_buttons()

    def _selected_entry(self) -> Optional[dict]:
        """The entry for the selected row, or None if no row is selected."""
        row = self.table.currentRow()
        if row < 0 or row >= len(self._entries):
            return None
        return self._entries[row]

    def _update_buttons(self) -> None:
        # Open/Export/Delete used to stay clickable with nothing selected
        # and silently do nothing -- no feedback that there was nothing to
        # act on.
        enabled = self._selected_entry() is not None
        self.open_button.setEnabled(enabled)
        self.export_txt_button.setEnabled(enabled)
        self.export_srt_button.setEnabled(enabled)
        self.export_docx_button.setEnabled(enabled)
        self.delete_button.setEnabled(enabled)

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------
    def _on_search_text_changed(self, _text: str) -> None:
        self._apply_filter()

    def _apply_filter(self) -> None:
        """Hide rows whose title or source doesn't match the search text."""
        query = self.search_box.text().strip().lower()
        for row, entry in enumerate(self._entries):
            if not query:
                self.table.setRowHidden(row, False)
            else:
                match = query in entry["title"].lower() or query in entry["source"].lower()
                self.table.setRowHidden(row, not match)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _on_open_clicked(self) -> None:
        entry = self._selected_entry()
        if entry is None:
            return
        self.open_transcript_requested.emit(entry)

    def _on_export_txt_clicked(self) -> None:
        self._export(export_txt, "Text files (*.txt)", ".txt")

    def _on_export_srt_clicked(self) -> None:
        self._export(export_srt, "Subtitle files (*.srt)", ".srt")

    def _on_export_docx_clicked(self) -> None:
        self._export(export_docx, "Word documents (*.docx)", ".docx")

    def _export(self, export_fn, file_filter: str, suffix: str) -> None:
        entry = self._selected_entry()
        if entry is None:
            return
        default_path = str(
            Path.home() / "Documents" / f"{_slugify(entry['title'])}{suffix}"
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "Export transcript", default_path, file_filter
        )
        if not path:
            return
        try:
            export_fn(segments_from_entry(entry), path)
        except Exception as exc:  # noqa: BLE001 - show any export failure to the user
            QMessageBox.critical(self, "Export failed", str(exc))

    def _on_delete_clicked(self) -> None:
        entry = self._selected_entry()
        if entry is None:
            return
        answer = QMessageBox.question(
            self,
            "Delete transcript",
            f"Delete \"{entry['title']}\" from the library?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        delete_library_entry(entry["path"])
        self.refresh()
