"""Queue section embedded in the Transcribe tab's Intake page: a
persistent list of videos/episodes/files to transcribe, run one at a
time through QueueWorker on a background thread.

This was originally its own top-level "Up Next" tab; merged into the
Transcribe tab on 2026-11-30 at the owner's request ("upnext is just the
queue on the transcribe tab"), so it no longer carries its own
model/language/diarize row -- it reads the same controls the single-video
Intake flow uses, passed in as getter callables from MainWindow. The
class/module name stayed as-is to limit the size of that change (see
CLAUDE.md); only the UI role changed.

Threading follows the repo's rules (see CLAUDE.md and MainWindow):
signal handlers are real bound methods with a `self.sender() is
self._worker` identity guard, and a stuck thread is never waited on or
disconnected -- force-stop is terminate() plus a non-blocking poll.
"""
from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.queue_worker import QueueWorker

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_DIR = Path.home() / "Documents" / "Batch Transcripts"
QUEUE_FILE = Path.home() / "Documents" / "TranscriberGUI Autosaves" / "up_next_queue.json"

_TERMINAL_STATUSES = ("done", "skipped", "failed", "cancelled")


def _format_duration(seconds) -> str:
    """Seconds -> "1:23:45" / "12:34", or an em dash when unknown."""
    if seconds is None or seconds < 0:
        return "—"
    total = int(seconds)
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:d}:{secs:02d}"


class UpNextTab(QWidget):
    queue_changed = Signal()  # emitted after any add/remove/move/status change

    def __init__(
        self,
        parent=None,
        *,
        get_model_size: Callable[[], str],
        get_language: Callable[[], Optional[str]],
        get_diarize: Callable[[], bool],
    ):
        super().__init__(parent)
        # Read live from the Intake page's own model/language/diarize
        # controls at Start-Queue time, rather than keeping a second,
        # separate set of the same three controls -- the owner's explicit
        # "one shared settings row" direction for this merge.
        self._get_model_size = get_model_size
        self._get_language = get_language
        self._get_diarize = get_diarize
        self._settings = QSettings("TranscriberGUI", "TranscriberGUI")
        self._items: list[dict] = []
        # ids queued into the worker on the current/most recent Convert
        # press, so the finish summary can report just this run instead of
        # every "done"/"failed" item ever left sitting in the list.
        self._last_run_ids: set[str] = set()
        # "item N of M" context for the status line -- previously just one
        # overwriting message ("Transcribing...") with no sense of overall
        # progress through the queue.
        self._current_run_total = 0
        self._current_run_position = 0
        self._worker: Optional[QueueWorker] = None
        self._thread: Optional[QThread] = None
        self._paused = False  # user pressed Pause; cleared on Resume or queue end
        self._output_dir = Path(self._settings.value("batch_output_dir", str(DEFAULT_OUTPUT_DIR), type=str))
        self._formats: list[str] = [".txt"]

        self._build_ui()
        self._load_queue()
        self._refresh_table()
        self._update_buttons()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # No model/language/diarize row here -- this section shares the
        # Intake page's own controls (see __init__'s get_model_size /
        # get_language / get_diarize), read live at Start Queue time.

        formats_row = QHBoxLayout()
        formats_row.addWidget(QLabel("Save each transcript as:"))
        self.format_txt = QCheckBox(".txt")
        self.format_txt.setChecked(True)
        self.format_srt = QCheckBox(".srt")
        self.format_docx = QCheckBox(".docx")
        for box in (self.format_txt, self.format_srt, self.format_docx):
            formats_row.addWidget(box)
        formats_row.addStretch(1)
        layout.addLayout(formats_row)

        output_row = QHBoxLayout()
        output_row.addWidget(QLabel("Save transcripts to:"))
        self.output_dir_label = QLabel(str(self._output_dir))
        self.output_dir_label.setWordWrap(True)
        output_row.addWidget(self.output_dir_label, stretch=1)
        browse_button = QPushButton("Browse...")
        browse_button.clicked.connect(self._browse_output_dir)
        output_row.addWidget(browse_button)
        layout.addLayout(output_row)

        self.table = QTableWidget(0, 4)
        # Without this, the table competed for space against everything
        # else stacked on the Intake page and got squeezed down to about
        # one visible row at the app's default window size -- confirmed
        # directly (owner report: "the up next list is hard to see").
        self.table.setMinimumHeight(220)
        self.table.setHorizontalHeaderLabels(["Title", "Source", "Length", "Status"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.table, stretch=1)

        # Empty state (added November 2026): the big empty table used to
        # take up half the Transcribe tab when nothing was queued. One
        # line instead, until the first item lands -- then the table and
        # its buttons appear. Toggled in _refresh_table().
        self._empty_label = QLabel(
            "Queue is empty — add a video above, or queue episodes from Podcasts."
        )
        self._empty_label.setWordWrap(True)
        layout.addWidget(self._empty_label)

        buttons_row = QHBoxLayout()
        self.move_up_button = QPushButton("Move Up")
        self.move_up_button.clicked.connect(self._on_move_up)
        buttons_row.addWidget(self.move_up_button)
        self.move_down_button = QPushButton("Move Down")
        self.move_down_button.clicked.connect(self._on_move_down)
        buttons_row.addWidget(self.move_down_button)
        self.remove_button = QPushButton("Remove")
        self.remove_button.setToolTip("Remove the selected item from the queue.")
        self.remove_button.clicked.connect(self._on_remove_selected)
        buttons_row.addWidget(self.remove_button)
        self.convert_button = QPushButton("Start Queue")
        self.convert_button.clicked.connect(self._on_convert_clicked)
        buttons_row.addWidget(self.convert_button)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self.stop)
        self.stop_button.setVisible(False)
        buttons_row.addWidget(self.stop_button)
        self.pause_button = QPushButton("Pause")
        self.pause_button.setToolTip(
            "Pause the queue between items. The item now transcribing "
            "finishes first -- pause takes effect before the next item "
            "starts, never mid-item."
        )
        self.pause_button.clicked.connect(self._on_pause_clicked)
        self.pause_button.setVisible(False)
        buttons_row.addWidget(self.pause_button)
        self.retry_button = QPushButton("Retry")
        self.retry_button.clicked.connect(self._on_retry)
        buttons_row.addWidget(self.retry_button)
        self.clear_button = QPushButton("Clear Completed")
        self.clear_button.clicked.connect(self._on_clear_completed)
        buttons_row.addWidget(self.clear_button)
        # No "Open Transcript" button here anymore -- reopening a saved
        # transcript happens only from the Library tab now (owner
        # direction, 2026-11-30: "Just Library -- one place"). A
        # finished queue item's transcript still gets a Library sidecar
        # (see _on_item_finished), so it's reachable there.
        buttons_row.addStretch(1)
        # Wrapped so the empty state can hide the whole row with the
        # table (see _refresh_table) instead of a row of greyed-out
        # buttons sitting under "Queue is empty".
        self._buttons_widget = QWidget()
        self._buttons_widget.setLayout(buttons_row)
        layout.addWidget(self._buttons_widget)

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def add_items(self, items, output_dir=None, formats=None) -> None:
        """Adds items to the queue, skipping any whose audio source is
        already queued (regardless of status). Previously "+ Queue" /
        "Queue Latest 3" from the same feed (or two Transcribe-multiple-
        URLs runs with an overlapping URL) could pile up the same episode
        several times with no warning -- audio_url_or_path is the real
        identity of an episode/file, so that's what's compared."""
        if output_dir is not None:
            self.set_output_dir(output_dir)
        if formats is not None:
            self._formats = list(formats)
            self._apply_formats_to_checkboxes()
        existing_sources = {
            item.get("audio_url_or_path")
            for item in self._items
            if item.get("audio_url_or_path")
        }
        added = 0
        duplicates = 0
        for item in items:
            source = (item.get("audio_url_or_path") or "").strip()
            if source and source in existing_sources:
                duplicates += 1
                continue
            copy = dict(item)
            if not copy.get("id"):
                copy["id"] = uuid.uuid4().hex
            if copy.get("status") not in _TERMINAL_STATUSES:
                copy["status"] = "queued"
            copy.setdefault("transcript_path", None)
            copy.setdefault("error", "")
            copy.setdefault("title", "")
            copy.setdefault("subtitle", "")
            copy.setdefault("audio_url_or_path", "")
            copy.setdefault("duration_seconds", None)
            copy.setdefault("language", None)
            copy.setdefault("diarize", False)
            self._items.append(copy)
            if source:
                existing_sources.add(source)
            added += 1
        if added:
            self._persist_queue()
            self._refresh_table()
            self._update_buttons()
            self.queue_changed.emit()
        if duplicates:
            logger.info("Up Next: skipped %d duplicate item(s) already in the queue", duplicates)
            note = f"{duplicates} episode(s) were already queued and skipped."
            self.status_label.setText(f"Added {added}. {note}" if added else note)

    def is_busy(self) -> bool:
        return self._thread is not None and self._thread.isRunning()

    def stop(self) -> None:
        if self._worker is None or self._thread is None:
            return
        self.stop_button.setEnabled(False)
        self.status_label.setText("Cancelling...")
        self._worker.request_cancel()

        # The worker checks for cancellation between pipeline steps, but
        # it can also be stuck in a single blocking call that never
        # reaches a checkpoint. Give it a couple of seconds to stop
        # cleanly, then force it -- but only this specific run, in case
        # a new one has since been started. (Mirrors
        # MainWindow._cancel_transcription.)
        watched_thread = self._thread
        watched_worker = self._worker
        QTimer.singleShot(
            2500, lambda: self._force_stop_if_still_running(watched_thread, watched_worker)
        )

    def _on_pause_clicked(self) -> None:
        if self._worker is None:
            return
        if self._paused:
            # Resume: the worker's wait loop sees the cleared flag and
            # carries on with the next item. The button swaps back
            # immediately so a second press can't double-resume; the
            # status line is overwritten by the next item's progress.
            self._paused = False
            self.pause_button.setText("Pause")
            self._worker.request_resume()
            logger.info("Up Next: queue resumed by user")
        else:
            # Pause: takes effect at the next item boundary -- the item
            # now transcribing finishes first. The worker's paused
            # signal sets the status line once it actually stops; the
            # button swaps now so the user can change their mind before
            # the boundary is reached.
            self._paused = True
            self.pause_button.setText("Resume")
            self._worker.request_pause()
            logger.info("Up Next: queue pause requested by user")

    def _on_worker_paused(self) -> None:
        if self.sender() is not self._worker:
            return
        if not self._paused:
            # User hit Resume before the worker reached the boundary --
            # the wait never happened, so there is nothing to report.
            return
        self.status_label.setText("Paused — press Resume to continue.")

    def output_dir(self) -> Path:
        return self._output_dir

    def set_output_dir(self, path) -> None:
        self._output_dir = Path(path)
        self._settings.setValue("batch_output_dir", str(self._output_dir))
        self.output_dir_label.setText(str(self._output_dir))

    # ------------------------------------------------------------------
    # Output folder / formats
    # ------------------------------------------------------------------
    def _browse_output_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose output folder", str(self._output_dir))
        if chosen:
            self.set_output_dir(chosen)

    def _selected_formats(self) -> list[str]:
        formats = []
        for box, ext in (
            (self.format_txt, ".txt"),
            (self.format_srt, ".srt"),
            (self.format_docx, ".docx"),
        ):
            if box.isChecked():
                formats.append(ext)
        return formats or [".txt"]

    def _apply_formats_to_checkboxes(self) -> None:
        for box, ext in (
            (self.format_txt, ".txt"),
            (self.format_srt, ".srt"),
            (self.format_docx, ".docx"),
        ):
            box.setChecked(ext in self._formats)

    def _current_model_size(self) -> str:
        return self._get_model_size() or "base"

    def _current_language(self):
        return self._get_language()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _persist_queue(self) -> None:
        try:
            QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
            QUEUE_FILE.write_text(json.dumps(self._items, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _load_queue(self) -> None:
        try:
            data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # corrupt/missing file -> start empty
        if isinstance(data, list):
            self._items = [item for item in data if isinstance(item, dict) and item.get("id")]

    # ------------------------------------------------------------------
    # Table
    # ------------------------------------------------------------------
    def _refresh_table(self) -> None:
        self.table.setRowCount(len(self._items))
        # Empty state: hide the table and its buttons, show the one-line
        # placeholder instead (and back again when the first item lands).
        empty = not self._items
        self.table.setVisible(not empty)
        self._buttons_widget.setVisible(not empty)
        self._empty_label.setVisible(empty)
        for row, item in enumerate(self._items):
            source = item.get("subtitle") or item.get("source_type") or ""
            status = item.get("status") or "queued"
            if status == "failed" and item.get("error"):
                status = f"failed: {item['error']}"
            for col, text in (
                (0, item.get("title") or ""),
                (1, source),
                (2, _format_duration(item.get("duration_seconds"))),
                (3, status),
            ):
                cell = QTableWidgetItem(text)
                cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, col, cell)

    def _find_item(self, item_id: str) -> Optional[dict]:
        for item in self._items:
            if item.get("id") == item_id:
                return item
        return None

    def _update_buttons(self) -> None:
        busy = self.is_busy()
        has_queued = any(item.get("status") == "queued" for item in self._items)
        has_failed = any(item.get("status") in ("failed", "cancelled") for item in self._items)
        has_completed = any(item.get("status") in ("done", "skipped") for item in self._items)
        row = self.table.currentRow()
        has_selection = 0 <= row < len(self._items)
        self.convert_button.setEnabled(not busy and has_queued)
        self.move_up_button.setEnabled(not busy and has_selection and row > 0)
        self.move_down_button.setEnabled(not busy and has_selection and row < len(self._items) - 1)
        # Disabled while busy, same as Move Up/Down and Retry -- the
        # worker already took its own snapshot of the queued items at
        # Start Queue time, so removing one here mid-run wouldn't
        # actually stop it from being processed, just desync the table
        # from what's really happening.
        self.remove_button.setEnabled(not busy and has_selection)
        self.stop_button.setVisible(busy)
        self.stop_button.setEnabled(busy)
        self.pause_button.setVisible(busy)
        self.pause_button.setEnabled(busy)
        self.retry_button.setEnabled(not busy and has_failed)
        self.clear_button.setEnabled(not busy and has_completed)

    # ------------------------------------------------------------------
    # Queue controls
    # ------------------------------------------------------------------
    def _on_move_up(self) -> None:
        row = self.table.currentRow()
        if row <= 0 or row >= len(self._items):
            return
        self._items[row - 1], self._items[row] = self._items[row], self._items[row - 1]
        self._persist_queue()
        self._refresh_table()
        self.table.setCurrentCell(row - 1, 0)
        self._update_buttons()
        self.queue_changed.emit()

    def _on_move_down(self) -> None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._items) - 1:
            return
        self._items[row + 1], self._items[row] = self._items[row], self._items[row + 1]
        self._persist_queue()
        self._refresh_table()
        self.table.setCurrentCell(row + 1, 0)
        self._update_buttons()
        self.queue_changed.emit()

    def _on_remove_selected(self) -> None:
        row = self.table.currentRow()
        if not (0 <= row < len(self._items)):
            return
        removed = self._items.pop(row)
        logger.info("Up Next: removed %s (status was %s)", removed.get("title") or removed.get("id"), removed.get("status"))
        self._persist_queue()
        self._refresh_table()
        self._update_buttons()
        self.queue_changed.emit()

    def _on_retry(self) -> None:
        changed = False
        for item in self._items:
            if item.get("status") in ("failed", "cancelled"):
                item["status"] = "queued"
                item["error"] = ""
                changed = True
        if changed:
            self._persist_queue()
            self._refresh_table()
            self._update_buttons()
            self.queue_changed.emit()

    def _on_clear_completed(self) -> None:
        before = len(self._items)
        self._items = [item for item in self._items if item.get("status") not in ("done", "skipped")]
        if len(self._items) != before:
            self._persist_queue()
            self._refresh_table()
            self._update_buttons()
            self.queue_changed.emit()

    # ------------------------------------------------------------------
    # Running the queue
    # ------------------------------------------------------------------
    def _on_convert_clicked(self) -> None:
        if self.is_busy():
            return
        queued = [item for item in self._items if item.get("status") == "queued"]
        if not queued:
            self.status_label.setText("Nothing queued to convert.")
            return
        logger.info("Up Next: converting %d item(s)", len(queued))
        self._last_run_ids = {item["id"] for item in queued}
        self._current_run_total = len(queued)
        self._current_run_position = 0

        self._worker = QueueWorker(
            queued,
            output_dir=str(self._output_dir),
            model_size=self._current_model_size(),
            language=self._current_language(),
            diarize=self._get_diarize(),
            formats=self._selected_formats(),
        )
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        worker = self._worker
        thread = self._thread

        # Real bound methods, not closures -- a bare closure has no
        # attached QObject for Qt to inspect, so Qt can't queue it to the
        # GUI thread and the handler would run on the worker thread
        # instead (a real, previously-shipped crash). Every handler also
        # checks self.sender() against the current worker, so a late
        # signal from an abandoned worker is inert.
        thread.started.connect(worker.run)
        worker.log.connect(self._on_worker_log)
        worker.item_started.connect(self._on_item_started)
        worker.item_progress.connect(self._on_item_progress)
        worker.item_finished.connect(self._on_item_finished)
        worker.item_failed.connect(self._on_item_failed)
        worker.item_skipped.connect(self._on_item_skipped)
        worker.finished.connect(self._on_queue_finished)
        worker.cancelled.connect(self._on_queue_cancelled)
        worker.paused.connect(self._on_worker_paused)
        # These only tell the worker's own thread to quit -- harmless
        # even if stale, and bound to this specific thread regardless.
        worker.finished.connect(thread.quit)
        worker.cancelled.connect(thread.quit)
        thread.finished.connect(self._cleanup_thread)

        self.status_label.setText(f"Converting {len(queued)} item(s)...")
        self._update_buttons()
        thread.start()

    # ------------------------------------------------------------------
    # Worker signal handlers (all run on the GUI thread; each guards
    # against a late signal from an abandoned worker first)
    # ------------------------------------------------------------------
    def _on_worker_log(self, message: str) -> None:
        if self.sender() is not self._worker:
            return
        self.status_label.setText(message)

    def _on_item_started(self, item_id: str) -> None:
        if self.sender() is not self._worker:
            return
        item = self._find_item(item_id)
        if item is None:
            return
        item["status"] = "running"
        if item_id in self._last_run_ids:
            self._current_run_position += 1
        self._refresh_table()
        self._update_buttons()
        self._persist_queue()
        self.queue_changed.emit()

    def _on_item_progress(self, item_id: str, message: str) -> None:
        if self.sender() is not self._worker:
            return
        if self._current_run_total:
            message = f"Item {self._current_run_position}/{self._current_run_total}: {message}"
        self.status_label.setText(message)

    def _on_item_finished(self, item_id: str, transcript_path: str, segments) -> None:
        if self.sender() is not self._worker:
            return
        item = self._find_item(item_id)
        if item is None:
            return
        item["status"] = "done"
        item["transcript_path"] = transcript_path
        item["error"] = ""
        # Library sidecar: best-effort -- a missing/failed library module
        # must never take down the queue update.
        try:
            from core.library import save_to_library

            save_to_library(
                item.get("title") or "",
                segments,
                source=item.get("audio_url_or_path") or "",
            )
        except Exception:  # noqa: BLE001 - sidecar is non-essential
            pass
        self._persist_queue()
        self._refresh_table()
        self._update_buttons()
        self.queue_changed.emit()

    def _on_item_failed(self, item_id: str, error: str) -> None:
        if self.sender() is not self._worker:
            return
        item = self._find_item(item_id)
        if item is None:
            return
        item["status"] = "failed"
        item["error"] = error
        self._persist_queue()
        self._refresh_table()
        self._update_buttons()
        self.queue_changed.emit()

    def _on_item_skipped(self, item_id: str) -> None:
        if self.sender() is not self._worker:
            return
        item = self._find_item(item_id)
        if item is None:
            return
        item["status"] = "skipped"
        self._persist_queue()
        self._refresh_table()
        self._update_buttons()
        self.queue_changed.emit()

    def _on_queue_finished(self) -> None:
        if self.sender() is not self._worker:
            return
        self._show_summary()

    def _on_queue_cancelled(self) -> None:
        if self.sender() is not self._worker:
            return
        # The worker's own cancel path re-raises TranscriptionCancelled
        # straight out of run()'s loop without ever setting the in-flight
        # item back from "running" -- it just stops. Left alone, that item
        # shows as running forever, even across a restart (Convert only
        # picks up "queued", Retry only "failed"/"cancelled"), with no way
        # to move or remove it.
        reset_count = sum(1 for item in self._items if item.get("status") == "running")
        for item in self._items:
            if item.get("status") == "running":
                item["status"] = "cancelled"
        logger.info("Up Next: queue cancelled (%d item(s) reset from running)", reset_count)
        self.status_label.setText("Cancelled.")
        self._persist_queue()
        self._refresh_table()
        self._update_buttons()
        self.queue_changed.emit()

    def _show_summary(self) -> None:
        # Scoped to the items this Convert press actually queued -- not
        # every "done"/"failed" item ever left sitting in the list, which
        # is what both the status line and the dialog below used to count.
        this_run = [item for item in self._items if item.get("id") in self._last_run_ids]
        done = sum(1 for item in this_run if item.get("status") == "done")
        skipped = sum(1 for item in this_run if item.get("status") == "skipped")
        failed = sum(1 for item in this_run if item.get("status") == "failed")
        logger.info("Up Next: run finished (%d done, %d skipped, %d failed)", done, skipped, failed)
        self.status_label.setText(f"Up Next complete: {done} done, {skipped} skipped, {failed} failed.")
        self._current_run_total = 0  # no run in progress -- a later message shouldn't carry an "item N/M" prefix
        self._persist_queue()
        self._refresh_table()
        self._update_buttons()
        self.queue_changed.emit()
        # The status line above was, until now, the only sign a batch had
        # finished -- no popup, no Open-output-folder button, nothing
        # beyond a raw error visible only by scrolling the Status column.
        # BatchSummaryDialog already does all of that; it just needed
        # Up Next's own item shape instead of the old in-window batch
        # path's {"url", "filename", "title"} dicts.
        from ui.batch_summary_dialog import BatchSummaryDialog

        results = [
            {
                "title": item.get("title") or item.get("id") or "",
                "status": item.get("status") or "",
                "detail": item.get("error") or "",
            }
            for item in this_run
        ]
        if not results:
            return
        dialog = BatchSummaryDialog(results, self._output_dir, self)
        if dialog.exec() and dialog.retry_requested:
            logger.info("Up Next: retry requested from the summary dialog")
            self._on_retry()
            # The worker that just finished is still winding down at this
            # exact moment (its finished signal reaches thread.quit() only
            # after this handler, not before) -- is_busy() can still read
            # True for a beat. A real modal dialog.exec() pumps events
            # while it's up, so in practice that's long since settled by
            # the time anyone clicks Retry, but don't depend on that:
            # wait for it to actually clear rather than silently no-op.
            self._retry_when_idle()

    def _retry_when_idle(self) -> None:
        if self.is_busy():
            QTimer.singleShot(50, self._retry_when_idle)
            return
        self._on_convert_clicked()

    # ------------------------------------------------------------------
    # Thread cleanup (mirrors MainWindow: never wait() or disconnect())
    # ------------------------------------------------------------------
    def _cleanup_thread(self) -> None:
        if self.sender() is not self._thread:
            return
        self._detach_thread(delete=True)
        self._update_buttons()

    def _detach_thread(self, delete: bool) -> None:
        self.stop_button.setVisible(False)
        self.stop_button.setEnabled(True)
        self.pause_button.setVisible(False)
        self.pause_button.setEnabled(True)
        self.pause_button.setText("Pause")
        self._paused = False
        # Only delete the Qt objects once we know the thread actually
        # stopped -- deleting a QThread that is still executing is
        # undefined behavior. If it never stopped, drop the Python
        # references and let it leak rather than risk a crash or a hang.
        if delete:
            if self._worker is not None:
                self._worker.deleteLater()
            if self._thread is not None:
                self._thread.deleteLater()
        self._worker = None
        self._thread = None

    def _force_stop_if_still_running(self, watched_thread: QThread, watched_worker: QueueWorker) -> None:
        if self._thread is not watched_thread or not watched_thread.isRunning():
            return

        # terminate() asks the OS to kill the thread, but a thread with
        # no cancellation point may never actually respond to it, and
        # QThread.wait() is not reliably bounded by its own timeout
        # either -- measured directly, wait(1000) can simply never
        # return. So this never blocks the GUI thread waiting for
        # confirmation: terminate(), detach right away, and let a
        # non-blocking poll finish the cleanup later if the OS thread
        # ever actually dies. No disconnect() here either: it carries
        # the exact same blocking risk as wait().
        watched_thread.terminate()
        self.status_label.setText(
            "Cancelled — the background task could not be confirmed stopped "
            "and may still be finishing silently. Safe to start another one."
        )
        self._detach_thread(delete=False)
        self._update_buttons()
        self._poll_for_stale_thread_cleanup(watched_thread, watched_worker, attempts_left=30)

    def _poll_for_stale_thread_cleanup(self, thread: QThread, worker: QueueWorker, attempts_left: int) -> None:
        """Best-effort deferred cleanup for a thread abandoned by force-stop.

        Never blocks: only ever polls isRunning(), which is safe, unlike wait().
        """
        if not thread.isRunning():
            thread.deleteLater()
            worker.deleteLater()
            return
        if attempts_left <= 0:
            return  # Never died. Leaked for the life of the process; nothing more we can safely do.
        QTimer.singleShot(
            1000, lambda: self._poll_for_stale_thread_cleanup(thread, worker, attempts_left - 1)
        )
