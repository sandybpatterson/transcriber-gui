"""This Week tab: get every podcast episode you missed, as text.

The owner's main screen (added December 2026, mockup v2 approved
2026-12-14). One list of recent episodes from every subscribed feed:
- pick which ones with a checkbox (filters: date range, show, done or
  not, search; quick picks All / None / YouTube matches only),
- each row shows the YouTube video it was matched to and a tag:
  Good, Check (looks off -- e.g. the video is much shorter, maybe a
  clip) or Audio (no video, so the podcast audio gets transcribed),
- "Get N selected episodes" runs them one after another,
- click a row to fix its match (top 3 videos with reasons, paste a
  link, use audio, always use audio for this show) or read the text.

Matching lives in core/weekly.py; the run reuses core/queue_worker.
QueueWorker unchanged in behavior for other callers (a matched item
carries "youtube_url" and pulls that transcript first).

Threading follows the repo rules: worker signal handlers are real
bound methods guarded by `self.sender() is self._worker`; force-stop
is terminate() + non-blocking poll; never QThread.wait()/disconnect().
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, QSettings, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core import weekly
from core.library import AUTOSAVE_BASE
from core.queue_worker import QueueWorker

logger = logging.getLogger(__name__)

STATE_FILE = AUTOSAVE_BASE / "this_week_state.json"
DEFAULT_OUTPUT_DIR = AUTOSAVE_BASE / "This Week"
_FEEDS_KEY = "podcast_feeds"  # same QSettings key the Shows tab uses

# The global dark stylesheet styles widgets but not check/radio
# indicators, which then render nearly invisible on the dark canvas --
# confirmed in an offscreen screenshot. Scoped here, not global, so no
# other tab's look changes.
_LOCAL_STYLE = """
QTableWidget::indicator, QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #64748B;
    border-radius: 4px; background: #0B0F17; }
QTableWidget::indicator:checked, QCheckBox::indicator:checked { background: #2563EB; border-color: #2563EB;
    image: none; }
QRadioButton::indicator { width: 14px; height: 14px; border: 1px solid #64748B; border-radius: 8px; background: #0B0F17; }
QRadioButton::indicator:checked { border: 4px solid #2563EB; background: #F1F5F9; }
QComboBox { padding: 4px 8px; min-width: 110px; }
QTableWidget { background: #111827; border: 1px solid #1E293B; }
QTableWidget::item { padding: 2px 6px; border-bottom: 1px solid #1E293B; }
QTableWidget::item:selected { background: #172036; }
"""

RANGES = [("Last 7 days", 7), ("Last 14 days", 14), ("Last 30 days", 30)]
COL_CHECK, COL_EPISODE, COL_TAG, COL_VIDEO, COL_LENGTH, COL_RESULT = range(6)

TAG_STYLE = {
    # confidence -> (label, background, text)
    "good": ("Good", "#12301F", "#86EFAC"),
    "check": ("Check", "#3A2A0A", "#FCD34D"),
    "none": ("Audio", "#2E1A47", "#D8B4FE"),
}


def fmt_len(seconds) -> str:
    try:
        s = int(float(seconds or 0))
    except (TypeError, ValueError):
        return ""
    if s <= 0:
        return ""
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def fmt_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%a %b %d")
    except (TypeError, ValueError):
        return ""


def subscribed_feeds() -> list[str]:
    value = QSettings("TranscriberGUI", "TranscriberGUI").value(_FEEDS_KEY, [])
    if isinstance(value, str):
        return [value] if value else []
    return [str(v) for v in (value or []) if v]


# ----------------------------------------------------------------------
# Background workers
# ----------------------------------------------------------------------


class FuncWorker(QObject):
    """Runs one blocking call off the GUI thread (feed checks, channel
    search). Emits done(result) or failed(message)."""

    progress = Signal(str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, func: Callable, *args, **kwargs):
        super().__init__()
        self._func, self._args, self._kwargs = func, args, kwargs

    def run(self) -> None:
        try:
            result = self._func(*self._args, **self._kwargs)
        except Exception as exc:  # noqa: BLE001 - reported, never crashes the thread
            logger.exception("Background task failed")
            self.failed.emit(str(exc))
            return
        self.done.emit(result)


def start_func_thread(owner: QObject, worker: FuncWorker, on_done, on_failed, on_progress=None) -> QThread:
    """Starts `worker` on its own QThread. Handlers must be bound methods
    that check self.sender() against the worker they kept."""
    thread = QThread(owner)
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    worker.done.connect(on_done)
    worker.failed.connect(on_failed)
    if on_progress is not None:
        worker.progress.connect(on_progress)
    worker.done.connect(thread.quit)
    worker.failed.connect(thread.quit)
    thread.finished.connect(worker.deleteLater)
    thread.finished.connect(thread.deleteLater)
    thread.start()
    return thread


# ----------------------------------------------------------------------
# Episode dialog: fix the match / read the text
# ----------------------------------------------------------------------


class EpisodeDialog(QDialog):
    """Result after exec(): self.choice is None (no change),
    {"youtube_url": url}, or {"audio": True}; self.always_audio is the
    show's always-audio checkbox (None if untouched)."""

    def __init__(self, item: dict, always_audio: bool, transcript_text: str, start_on_text: bool, parent=None):
        super().__init__(parent)
        self.item = item
        self.choice: Optional[dict] = None
        self.always_audio: Optional[bool] = None
        self._initial_always = always_audio
        self.setWindowTitle(item.get("title") or "Episode")
        self.setStyleSheet(_LOCAL_STYLE)
        self.resize(820, 600)

        layout = QVBoxLayout(self)
        title = QLabel(item.get("title") or "")
        font = title.font()
        font.setPointSize(font.pointSize() + 4)
        font.setBold(True)
        title.setFont(font)
        title.setWordWrap(True)
        layout.addWidget(title)
        meta = " · ".join(
            x for x in (item.get("show"), fmt_date(item.get("pub_date", "")),
                        f"{fmt_len(item.get('duration_seconds'))} (podcast)" if item.get("duration_seconds") else "") if x
        )
        meta_label = QLabel(meta)
        meta_label.setStyleSheet("color:#94A3B8")
        layout.addWidget(meta_label)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_match_tab(), "YouTube match")
        self.tabs.addTab(self._build_text_tab(transcript_text), "Transcript")
        if start_on_text:
            self.tabs.setCurrentIndex(1)
        layout.addWidget(self.tabs, stretch=1)

    # --- match tab ---
    def _build_match_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        item = self.item
        conf = item.get("match_confidence") or "none"
        current = item.get("youtube_url") or ""
        cands = list(item.get("candidates") or [])
        if current and not any(c["url"] == current for c in cands):
            cands.insert(0, {"url": current, "title": item.get("youtube_title") or current,
                             "date": "", "duration": item.get("youtube_duration"), "reason": item.get("match_reason", "")})

        note = None
        if conf == "check":
            note = f"Check this one: {item.get('match_reason') or 'something looks off'}."
        elif not current and cands:
            note = "No sure match, so this will use the audio. If one of these is right, pick it."
        elif not current:
            note = ("No YouTube video found, so this will use the audio. "
                    "Link the show to its YouTube channel (Link shows...) or paste a video link below.")
        if item.get("match_reason") == "you chose audio":
            note = "You chose the audio for this episode."
        if note:
            banner = QLabel(note)
            banner.setWordWrap(True)
            banner.setStyleSheet("background:#3A2A0A;color:#FCD34D;padding:8px;border-radius:6px")
            layout.addWidget(banner)

        layout.addWidget(QLabel("<b>Pick the right video</b>"))
        self._group = QButtonGroup(self)
        self._cand_urls: list[str] = []
        box = QVBoxLayout()
        for i, c in enumerate(cands[:4]):
            row = QHBoxLayout()
            radio = QRadioButton(c.get("title") or c["url"])
            radio.setChecked(c["url"] == current)
            self._group.addButton(radio, i)
            self._cand_urls.append(c["url"])
            col = QVBoxLayout()
            col.addWidget(radio)
            details = " · ".join(x for x in (c.get("date"), fmt_len(c.get("duration")), c.get("reason")) if x)
            d = QLabel(details)
            d.setStyleSheet("color:#94A3B8;margin-left:22px")
            col.addWidget(d)
            row.addLayout(col, stretch=1)
            open_btn = QPushButton("Open")
            open_btn.setToolTip("Watch it in your browser")
            open_btn.clicked.connect(lambda _=False, u=c["url"]: QDesktopServices.openUrl(QUrl(u)))
            row.addWidget(open_btn)
            box.addLayout(row)
        if not cands:
            none = QLabel("No candidate videos.")
            none.setStyleSheet("color:#94A3B8")
            box.addWidget(none)
        layout.addLayout(box)

        paste_row = QHBoxLayout()
        paste_row.addWidget(QLabel("Not listed?"))
        self.paste_input = QLineEdit()
        self.paste_input.setPlaceholderText("Paste a YouTube link...")
        self.paste_input.textChanged.connect(self._on_paste_changed)
        paste_row.addWidget(self.paste_input, stretch=1)
        layout.addLayout(paste_row)
        layout.addStretch(1)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        layout.addWidget(line)
        buttons = QHBoxLayout()
        audio_btn = QPushButton("Use audio instead")
        audio_btn.clicked.connect(self._on_use_audio)
        buttons.addWidget(audio_btn)
        self.always_check = QCheckBox("Always use audio for this show")
        self.always_check.setChecked(self._initial_always)
        buttons.addWidget(self.always_check)
        buttons.addStretch(1)
        use_btn = QPushButton("Use this video")
        use_btn.setStyleSheet("background:#2563EB;border-color:#2563EB;font-weight:600")
        use_btn.clicked.connect(self._on_use_video)
        buttons.addWidget(use_btn)
        layout.addLayout(buttons)
        return page

    def _on_paste_changed(self, text: str) -> None:
        if text.strip():
            checked = self._group.checkedButton()
            if checked is not None:
                self._group.setExclusive(False)
                checked.setChecked(False)
                self._group.setExclusive(True)

    def _finish_always(self) -> None:
        if self.always_check.isChecked() != self._initial_always:
            self.always_audio = self.always_check.isChecked()

    def _on_use_audio(self) -> None:
        self.choice = {"audio": True}
        self._finish_always()
        self.accept()

    def _on_use_video(self) -> None:
        pasted = self.paste_input.text().strip()
        if pasted:
            if "youtube.com/" not in pasted and "youtu.be/" not in pasted:
                self.paste_input.setStyleSheet("border:1px solid #F87171")
                self.paste_input.setPlaceholderText("That isn't a YouTube link")
                return
            self.choice = {"youtube_url": pasted}
        else:
            idx = self._group.checkedId()
            if idx >= 0:
                self.choice = {"youtube_url": self._cand_urls[idx]}
        self._finish_always()
        self.accept()

    # --- transcript tab ---
    def _build_text_tab(self, text: str) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.text_view = QPlainTextEdit()
        self.text_view.setReadOnly(True)
        self.text_view.setPlainText(text or "Not transcribed yet. Tick it and press Get.")
        font = self.text_view.font()
        font.setPointSize(font.pointSize() + 1)
        self.text_view.setFont(font)
        layout.addWidget(self.text_view, stretch=1)
        row = QHBoxLayout()
        row.addStretch(1)
        copy_btn = QPushButton("Copy")
        copy_btn.setEnabled(bool(text))
        copy_btn.clicked.connect(lambda: QGuiApplication.clipboard().setText(text))
        row.addWidget(copy_btn)
        save_btn = QPushButton("Save .txt...")
        save_btn.setEnabled(bool(text))
        save_btn.clicked.connect(lambda: self._save_text(text))
        row.addWidget(save_btn)
        layout.addLayout(row)
        return page

    def _save_text(self, text: str) -> None:
        name = "".join(ch if ch.isalnum() or ch in " -_." else "_" for ch in (self.item.get("title") or "episode"))
        path, _ = QFileDialog.getSaveFileName(self, "Save transcript", f"{name.strip()}.txt", "Text (*.txt)")
        if path:
            Path(path).write_text(text, encoding="utf-8")


# ----------------------------------------------------------------------
# Link shows to YouTube channels
# ----------------------------------------------------------------------


class ShowLinksDialog(QDialog):
    """One row per subscribed show: its YouTube channel link. "Find"
    searches YouTube for the show's name and offers the channels found;
    the user can also paste a channel link. Saved to show_links.json."""

    def __init__(self, shows: list[tuple[str, str]], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Link shows to YouTube")
        self.setStyleSheet(_LOCAL_STYLE)
        self.resize(860, 520)
        self._links = weekly.load_links()
        self._rows: list[dict] = []
        self._threads: dict[int, tuple[QThread, FuncWorker]] = {}
        self.changed = False

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Link each show to its YouTube channel once. Scribe then finds each episode's video "
            "and pulls its transcript instead of transcribing the audio. Leave blank if the show isn't on YouTube."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#94A3B8")
        layout.addWidget(intro)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        grid = QVBoxLayout(body)
        for feed_url, title in shows:
            link = self._links.get(feed_url) or {}
            row_w = QWidget()
            row = QHBoxLayout(row_w)
            row.setContentsMargins(0, 2, 0, 2)
            name = QLabel(title or feed_url)
            name.setMinimumWidth(220)
            name.setMaximumWidth(260)
            name.setWordWrap(True)
            row.addWidget(name)
            combo = QComboBox()
            combo.setEditable(True)
            combo.setMinimumWidth(380)
            combo.lineEdit().setPlaceholderText("Paste the channel link, or press Find")
            if link.get("channel_url"):
                combo.addItem(link.get("channel_name") or link["channel_url"], link["channel_url"])
            combo.setCurrentIndex(0 if link.get("channel_url") else -1)
            if not link.get("channel_url"):
                combo.setEditText("")
            row.addWidget(combo, stretch=1)
            find = QPushButton("Find")
            idx = len(self._rows)
            find.clicked.connect(lambda _=False, i=idx: self._on_find(i))
            row.addWidget(find)
            status = QLabel("")
            status.setStyleSheet("color:#94A3B8")
            status.setMinimumWidth(90)
            row.addWidget(status)
            grid.addWidget(row_w)
            self._rows.append({"feed_url": feed_url, "title": title, "combo": combo, "find": find, "status": status,
                               "initial": link.get("channel_url", "")})
        if not shows:
            grid.addWidget(QLabel("No shows yet. Add podcasts on the Shows tab first."))
        grid.addStretch(1)
        scroll.setWidget(body)
        layout.addWidget(scroll, stretch=1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        save = QPushButton("Save")
        save.setStyleSheet("background:#2563EB;border-color:#2563EB;font-weight:600")
        save.clicked.connect(self._on_save)
        buttons.addWidget(save)
        layout.addLayout(buttons)

    def _on_find(self, i: int) -> None:
        row = self._rows[i]
        if i in self._threads:
            return
        row["find"].setEnabled(False)
        row["status"].setText("Searching...")
        worker = FuncWorker(weekly.suggest_channels, row["title"] or row["feed_url"])
        worker.setProperty("row", i)
        thread = start_func_thread(self, worker, self._on_find_done, self._on_find_failed)
        self._threads[i] = (thread, worker)

    def _row_for_sender(self) -> Optional[int]:
        sender = self.sender()
        for i, (_t, w) in self._threads.items():
            if w is sender:
                return i
        return None

    def _on_find_done(self, result) -> None:
        i = self._row_for_sender()
        if i is None:
            return
        self._threads.pop(i, None)
        row = self._rows[i]
        row["find"].setEnabled(True)
        combo: QComboBox = row["combo"]
        if not result:
            row["status"].setText("None found")
            return
        combo.clear()
        for ch in result:
            combo.addItem(ch["channel_name"], ch["channel_url"])
        combo.setCurrentIndex(0)
        row["status"].setText(f"{len(result)} found")

    def _on_find_failed(self, message: str) -> None:
        i = self._row_for_sender()
        if i is None:
            return
        self._threads.pop(i, None)
        self._rows[i]["find"].setEnabled(True)
        self._rows[i]["status"].setText("Search failed")
        self._rows[i]["status"].setToolTip(message)

    def _on_save(self) -> None:
        for row in self._rows:
            combo: QComboBox = row["combo"]
            text = combo.currentText().strip()
            idx = combo.currentIndex()
            if idx >= 0 and combo.itemText(idx) == text and combo.itemData(idx):
                url, name = combo.itemData(idx), text
            else:
                url, name = text, ""
            if url and "youtube.com" not in url and "youtu.be" not in url:
                row["status"].setText("Not a YouTube link")
                return
            if url != row["initial"]:
                weekly.set_link(row["feed_url"], url, name or url)
                self.changed = True
        self.accept()

    def reject(self) -> None:
        super().reject()


# ----------------------------------------------------------------------
# The tab
# ----------------------------------------------------------------------


class ThisWeekTab(QWidget):
    open_library_requested = Signal()

    def __init__(self, parent=None, *, get_model_size: Callable, get_language: Callable,
                 get_feed_titles: Optional[Callable[[], dict]] = None):
        super().__init__(parent)
        self._get_model_size = get_model_size
        self._get_language = get_language
        self._get_feed_titles = get_feed_titles or (lambda: {})
        self._items: list[dict] = []
        self._errors: list[str] = []
        self._state: dict = self._load_state()
        self._checked: dict[str, bool] = {}
        self._collect_worker: Optional[FuncWorker] = None
        self._worker: Optional[QueueWorker] = None
        self._thread: Optional[QThread] = None
        self._paused = False
        self._run_ids: list[str] = []
        self._run_pos = 0
        self._filling = False
        self._build_ui()
        # Check feeds shortly after launch so the window paints first.
        QTimer.singleShot(300, self.refresh)

    # --- state (done/failed per episode, survives restarts) ---
    def _load_state(self) -> dict:
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self) -> None:
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=1), encoding="utf-8")
            os.replace(tmp, STATE_FILE)
        except OSError:
            logger.exception("Could not save This Week state")

    def output_dir(self) -> Path:
        value = QSettings("TranscriberGUI", "TranscriberGUI").value("weekly_output_dir", "", type=str)
        return Path(value) if value else DEFAULT_OUTPUT_DIR

    # --- UI ---
    def _build_ui(self) -> None:
        self.setStyleSheet(_LOCAL_STYLE)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        top = QHBoxLayout()
        self.range_combo = QComboBox()
        for label, days in RANGES:
            self.range_combo.addItem(label, days)
        self.range_combo.currentIndexChanged.connect(lambda _i: self.refresh())
        top.addWidget(self.range_combo)
        self.show_combo = QComboBox()
        self.show_combo.addItem("All shows", "")
        self.show_combo.currentIndexChanged.connect(self._fill_table)
        top.addWidget(self.show_combo)
        self.status_combo = QComboBox()
        for label in ("All", "Not done yet", "Done"):
            self.status_combo.addItem(label)
        self.status_combo.currentIndexChanged.connect(self._fill_table)
        top.addWidget(self.status_combo)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search episodes...")
        self.search_input.textChanged.connect(self._fill_table)
        top.addWidget(self.search_input, stretch=1)
        self.refresh_button = QPushButton("Check feeds")
        self.refresh_button.setToolTip("Look for new episodes in all your shows")
        self.refresh_button.clicked.connect(lambda: self.refresh(force=True))
        top.addWidget(self.refresh_button)
        self.links_button = QPushButton("Link shows...")
        self.links_button.setToolTip("Link each show to its YouTube channel")
        self.links_button.clicked.connect(self.open_links_dialog)
        top.addWidget(self.links_button)
        self.get_button = QPushButton("Get selected episodes")
        self.get_button.setMinimumHeight(38)
        self.get_button.setStyleSheet(
            "QPushButton{background:#2563EB;border-color:#2563EB;font-size:15px;font-weight:600;padding:6px 18px}"
            "QPushButton:disabled{background:#1E293B;border-color:#1E293B;color:#94A3B8}"
        )
        self.get_button.clicked.connect(self._on_get_clicked)
        top.addWidget(self.get_button)
        layout.addLayout(top)

        summary_row = QHBoxLayout()
        self.summary_label = QLabel("")
        self.summary_label.setStyleSheet("color:#94A3B8")
        self.summary_label.setTextFormat(Qt.RichText)
        self.summary_label.linkActivated.connect(lambda _: self.open_links_dialog())
        summary_row.addWidget(self.summary_label, stretch=1)
        self.select_label = QLabel(
            'Select: <a href="all" style="color:#93C5FD">All</a> · '
            '<a href="none" style="color:#93C5FD">None</a> · '
            '<a href="yt" style="color:#93C5FD">YouTube matches only</a>'
        )
        self.select_label.linkActivated.connect(self._on_quick_select)
        summary_row.addWidget(self.select_label)
        layout.addLayout(summary_row)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["", "Episode", "Match", "YouTube video", "Length", "Result"])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setWordWrap(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COL_CHECK, QHeaderView.Fixed)
        header.setSectionResizeMode(COL_EPISODE, QHeaderView.Stretch)
        header.setSectionResizeMode(COL_TAG, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(COL_VIDEO, QHeaderView.Stretch)
        header.setSectionResizeMode(COL_LENGTH, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(COL_RESULT, QHeaderView.ResizeToContents)
        self.table.setColumnWidth(COL_CHECK, 34)
        self.table.verticalHeader().setDefaultSectionSize(52)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellClicked.connect(self._on_cell_clicked)
        layout.addWidget(self.table, stretch=1)

        self.empty_label = QLabel("")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setStyleSheet("color:#94A3B8;padding:30px")
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label)

        bottom = QHBoxLayout()
        col = QVBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color:#94A3B8")
        col.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setMaximumHeight(6)
        self.progress.setVisible(False)
        col.addWidget(self.progress)
        bottom.addLayout(col, stretch=1)
        self.pause_button = QPushButton("Pause")
        self.pause_button.setToolTip("Pauses after the episode now running finishes")
        self.pause_button.clicked.connect(self._on_pause_clicked)
        self.pause_button.setVisible(False)
        bottom.addWidget(self.pause_button)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self.stop)
        self.stop_button.setVisible(False)
        bottom.addWidget(self.stop_button)
        layout.addLayout(bottom)
        self._update_buttons()

    # --- feed check ---
    def refresh(self, force: bool = False) -> None:
        """force=True (Check feeds button): ask every server again
        instead of reusing a copy fetched in the last few minutes."""
        if self._collect_worker is not None:
            return
        feeds = subscribed_feeds()
        if not feeds:
            self._items = []
            self._fill_table()
            return
        days = self.range_combo.currentData() or weekly.WEEK_DAYS
        self.refresh_button.setEnabled(False)
        self.status_label.setText(f"Checking {len(feeds)} show(s) for episodes...")
        worker = FuncWorker(weekly.collect_week, feeds, days=days, force=bool(force))
        self._collect_worker = worker
        start_func_thread(self, worker, self._on_collect_done, self._on_collect_failed)

    def _on_collect_done(self, result) -> None:
        if self.sender() is not self._collect_worker:
            return
        self._collect_worker = None
        self.refresh_button.setEnabled(True)
        items, errors = result
        self._errors = errors
        running = {it["id"]: it for it in self._items if it.get("status") == "running"}
        for it in items:
            st = self._state.get(it["id"]) or {}
            if it["id"] in running:
                it.update(status="running", method=running[it["id"]].get("method", ""))
            elif st.get("status") in ("done", "skipped"):
                it.update(status="done", method=st.get("method", ""), transcript_path=st.get("transcript_path", ""))
            elif st.get("status") == "failed":
                it.update(status="failed", error=st.get("error", ""), method=st.get("method", ""))
            else:
                it["status"] = "new"
        self._items = items
        shows = sorted({it["show"] for it in items})
        current = self.show_combo.currentData()
        self.show_combo.blockSignals(True)
        self.show_combo.clear()
        self.show_combo.addItem(f"All shows ({len(shows)})", "")
        for s in shows:
            self.show_combo.addItem(s, s)
        idx = self.show_combo.findData(current)
        self.show_combo.setCurrentIndex(max(0, idx))
        self.show_combo.blockSignals(False)
        msg = f"Found {len(items)} episode(s)."
        if errors:
            msg += f" {len(errors)} problem(s): " + "; ".join(errors[:2])
        self.status_label.setText(msg)
        self._fill_table()

    def _on_collect_failed(self, message: str) -> None:
        if self.sender() is not self._collect_worker:
            return
        self._collect_worker = None
        self.refresh_button.setEnabled(True)
        self.status_label.setText(f"Couldn't check feeds: {message}")

    # --- table ---
    def _visible_items(self) -> list[dict]:
        show = self.show_combo.currentData() or ""
        status = self.status_combo.currentText()
        q = self.search_input.text().strip().lower()
        out = []
        for it in self._items:
            if show and it["show"] != show:
                continue
            done = it.get("status") == "done"
            if status == "Not done yet" and done:
                continue
            if status == "Done" and not done:
                continue
            if q and q not in it["title"].lower() and q not in it["show"].lower():
                continue
            out.append(it)
        return out

    def _is_checked(self, it: dict) -> bool:
        if it["id"] in self._checked:
            return self._checked[it["id"]]
        return it.get("status") != "done"

    def _fill_table(self) -> None:
        self._filling = True
        rows = self._visible_items()
        self.table.setRowCount(len(rows))
        for r, it in enumerate(rows):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Checked if self._is_checked(it) else Qt.Unchecked)
            chk.setData(Qt.UserRole, it["id"])
            self.table.setItem(r, COL_CHECK, chk)

            ep = QTableWidgetItem(f"{it['title']}\n{it['show']} · {fmt_date(it.get('pub_date', ''))}")
            ep.setToolTip(it["title"])
            self.table.setItem(r, COL_EPISODE, ep)

            conf = it.get("match_confidence") or "none"
            label, bg, fg = TAG_STYLE.get(conf, TAG_STYLE["none"])
            tag = QTableWidgetItem(f"  {label}  ")
            tag.setTextAlignment(Qt.AlignCenter)
            tag.setBackground(QColor(bg))
            tag.setForeground(QColor(fg))
            self.table.setItem(r, COL_TAG, tag)

            if it.get("youtube_url"):
                vtxt = f"{it.get('youtube_title') or it['youtube_url']}\nvideo {fmt_len(it.get('youtube_duration'))}  ·  click to check"
                if conf == "check":
                    vtxt = f"{it.get('youtube_title')}\n{it.get('match_reason')}"
            elif it.get("candidates"):
                vtxt = f"No sure match, will use the audio\n{len(it['candidates'])} possible video(s), click to pick"
            else:
                vtxt = "No video found\nwill transcribe the audio"
            video = QTableWidgetItem(vtxt)
            video.setToolTip(it.get("match_reason") or "")
            if conf == "check":
                video.setForeground(QColor("#FCD34D"))
            elif not it.get("youtube_url"):
                video.setForeground(QColor("#94A3B8"))
            self.table.setItem(r, COL_VIDEO, video)

            self.table.setItem(r, COL_LENGTH, QTableWidgetItem(fmt_len(it.get("duration_seconds"))))
            self.table.setItem(r, COL_RESULT, self._result_item(it))
        self._filling = False
        self.table.setVisible(bool(rows))
        self.empty_label.setVisible(not rows)
        if not rows:
            if not subscribed_feeds():
                self.empty_label.setText("No shows yet. Add your podcasts on the Shows tab (Import File takes a Pocket Casts OPML).")
            elif self._collect_worker is not None:
                self.empty_label.setText("Checking your shows...")
            elif self._items:
                self.empty_label.setText("Nothing here with these filters.")
            else:
                self.empty_label.setText("No episodes in this date range.")
        self._update_summary()
        self._update_buttons()

    def _result_item(self, it: dict) -> QTableWidgetItem:
        st = it.get("status")
        method = it.get("method") or ""
        if st == "done":
            text = f"{'YouTube' if method == 'youtube' else 'Audio' if method == 'audio' else 'Done'} ✓"
            color = "#FCA5A5" if method == "youtube" else "#D8B4FE" if method == "audio" else "#86EFAC"
        elif st == "running":
            text, color = it.get("progress_text") or "working...", "#93C5FD"
        elif st == "waiting":
            text, color = "waiting", "#64748B"
        elif st == "failed":
            text, color = "failed", "#F87171"
        else:
            text, color = "—", "#64748B"
        item = QTableWidgetItem(text)
        item.setForeground(QColor(color))
        if st == "failed":
            item.setToolTip(it.get("error") or "")
        return item

    def _row_of(self, item_id: str) -> int:
        for r in range(self.table.rowCount()):
            cell = self.table.item(r, COL_CHECK)
            if cell is not None and cell.data(Qt.UserRole) == item_id:
                return r
        return -1

    def _refresh_row(self, item_id: str) -> None:
        r = self._row_of(item_id)
        it = self._find(item_id)
        if r >= 0 and it is not None:
            self._filling = True
            self.table.setItem(r, COL_RESULT, self._result_item(it))
            self._filling = False

    def _update_summary(self) -> None:
        n = len(self._items)
        counts = {"good": 0, "check": 0, "none": 0}
        for it in self._items:
            counts[it.get("match_confidence") or "none"] = counts.get(it.get("match_confidence") or "none", 0) + 1
        done = sum(1 for it in self._items if it.get("status") == "done")
        parts = [f"{n} episode(s)", f"{done} done", f"{counts['good']} YouTube match",
                 f"{counts['check']} to check", f"{counts['none']} audio only"]
        links = weekly.load_links()
        feeds = subscribed_feeds()
        unlinked = [f for f in feeds if not (links.get(f) or {}).get("channel_url") and not (links.get(f) or {}).get("always_audio")]
        text = "  ·  ".join(parts)
        if unlinked:
            text += (f'  ·  <a href="links" style="color:#93C5FD">{len(unlinked)} show(s) not linked to YouTube</a>')
        self.summary_label.setText(text)

    def _selected_items(self) -> list[dict]:
        return [it for it in self._visible_items() if self._is_checked(it) and it.get("status") != "running"]

    def _update_buttons(self) -> None:
        busy = self.is_busy()
        n = len(self._selected_items())
        self.get_button.setText(f"Get {n} selected episode{'s' if n != 1 else ''}" if not busy else "Working...")
        self.get_button.setEnabled(n > 0 and not busy)
        self.range_combo.setEnabled(not busy)
        self.stop_button.setVisible(busy)
        self.pause_button.setVisible(busy)
        self.progress.setVisible(busy)

    def _on_item_changed(self, cell: QTableWidgetItem) -> None:
        if self._filling or cell.column() != COL_CHECK:
            return
        self._checked[cell.data(Qt.UserRole)] = cell.checkState() == Qt.Checked
        self._update_buttons()

    def _on_quick_select(self, which: str) -> None:
        for it in self._visible_items():
            if which == "all":
                self._checked[it["id"]] = True
            elif which == "none":
                self._checked[it["id"]] = False
            else:
                self._checked[it["id"]] = bool(it.get("youtube_url")) and it.get("match_confidence") == "good"
        self._fill_table()

    def _find(self, item_id: str) -> Optional[dict]:
        return next((it for it in self._items if it["id"] == item_id), None)

    # --- episode dialog ---
    def _on_cell_clicked(self, row: int, col: int) -> None:
        if col == COL_CHECK:
            return
        cell = self.table.item(row, COL_CHECK)
        it = self._find(cell.data(Qt.UserRole)) if cell else None
        if it is None:
            return
        text = ""
        path = it.get("transcript_path") or ""
        if path:
            try:
                text = Path(path).read_text(encoding="utf-8")
            except OSError:
                text = ""
        link = weekly.load_links().get(it["feed_url"]) or {}
        dlg = EpisodeDialog(it, bool(link.get("always_audio")), text, start_on_text=bool(text), parent=self)
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.always_audio is not None:
            weekly.set_always_audio(it["feed_url"], dlg.always_audio)
        if dlg.choice is not None:
            if dlg.choice.get("audio"):
                weekly.set_override(it["id"], audio=True)
            else:
                weekly.set_override(it["id"], youtube_url=dlg.choice["youtube_url"])
            weekly.apply_override(it, dlg.choice)
            if dlg.choice.get("youtube_url") and not it.get("youtube_duration"):
                for c in it.get("candidates", []):
                    if c["url"] == it["youtube_url"]:
                        it["youtube_duration"] = c.get("duration")
            self._fill_table()
        if dlg.always_audio is not None:
            self.refresh()

    def open_links_dialog(self) -> None:
        titles = dict(self._get_feed_titles() or {})
        for it in self._items:
            titles.setdefault(it["feed_url"], it["show"])
        shows = [(f, titles.get(f, f)) for f in subscribed_feeds()]
        shows.sort(key=lambda s: s[1].lower())
        dlg = ShowLinksDialog(shows, self)
        dlg.exec()
        if dlg.changed:
            self.refresh()

    # --- run ---
    def is_busy(self) -> bool:
        return self._thread is not None and self._thread.isRunning()

    def _on_get_clicked(self) -> None:
        if self.is_busy():
            return
        picked = self._selected_items()
        if not picked:
            return
        run_items = []
        for it in picked:
            q = dict(it)
            q["status"] = "queued"
            q.pop("candidates", None)
            run_items.append(q)
            it["status"] = "waiting"
            it["progress_text"] = ""
        self._run_ids = [it["id"] for it in run_items]
        self._run_pos = 0
        self.progress.setRange(0, len(run_items))
        self.progress.setValue(0)
        self._worker = QueueWorker(
            run_items,
            output_dir=str(self.output_dir()),
            model_size=self._get_model_size(),
            language=self._get_language(),
            diarize=False,
            formats=[".txt"],
        )
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        worker, thread = self._worker, self._thread
        thread.started.connect(worker.run)
        worker.item_started.connect(self._on_item_started)
        worker.item_progress.connect(self._on_item_progress)
        worker.item_method.connect(self._on_item_method)
        worker.item_finished.connect(self._on_item_finished)
        worker.item_failed.connect(self._on_item_failed)
        worker.item_skipped.connect(self._on_item_skipped)
        worker.finished.connect(self._on_run_finished)
        worker.cancelled.connect(self._on_run_cancelled)
        worker.paused.connect(self._on_worker_paused)
        worker.finished.connect(thread.quit)
        worker.cancelled.connect(thread.quit)
        thread.finished.connect(self._cleanup_thread)
        logger.info("This Week: getting %d episode(s)", len(run_items))
        thread.start()
        self._fill_table()

    def _current_title(self, item_id: str) -> str:
        it = self._find(item_id)
        return it["title"] if it else ""

    def _on_item_started(self, item_id: str) -> None:
        if self.sender() is not self._worker:
            return
        self._run_pos += 1
        it = self._find(item_id)
        if it is not None:
            it["status"] = "running"
            it["progress_text"] = "working..."
        self.status_label.setText(f"Working: {self._run_pos} of {len(self._run_ids)}  ·  {self._current_title(item_id)}")
        self._refresh_row(item_id)

    def _on_item_progress(self, item_id: str, message: str) -> None:
        if self.sender() is not self._worker:
            return
        it = self._find(item_id)
        if it is not None:
            short = message.strip()
            it["progress_text"] = short if len(short) <= 28 else short[:27] + "…"
        self.status_label.setText(
            f"Working: {self._run_pos} of {len(self._run_ids)}  ·  {self._current_title(item_id)}  ·  {message}"
        )
        self._refresh_row(item_id)

    def _on_item_method(self, item_id: str, method: str) -> None:
        if self.sender() is not self._worker:
            return
        it = self._find(item_id)
        if it is not None:
            it["method"] = method

    def _mark(self, item_id: str, **fields) -> None:
        it = self._find(item_id)
        if it is not None:
            it.update(fields)
        st = self._state.setdefault(item_id, {})
        st.update({k: v for k, v in fields.items() if k in ("status", "method", "transcript_path", "error")})
        if it is not None:
            st["title"] = it["title"]
            st["method"] = it.get("method", st.get("method", ""))
        self._save_state()

    def _on_item_finished(self, item_id: str, transcript_path: str, segments) -> None:
        if self.sender() is not self._worker:
            return
        self._mark(item_id, status="done", transcript_path=transcript_path, error="")
        self._checked.pop(item_id, None)
        it = self._find(item_id)
        try:
            from core.library import save_to_library

            source = (it or {}).get("youtube_url") if (it or {}).get("method") == "youtube" else (it or {}).get("audio_url_or_path")
            save_to_library((it or {}).get("title") or "", segments, source=source or "")
        except Exception:  # noqa: BLE001 - the Library copy is non-essential
            logger.exception("Library save failed")
        self.progress.setValue(self.progress.value() + 1)
        self._refresh_row(item_id)

    def _on_item_skipped(self, item_id: str) -> None:
        if self.sender() is not self._worker:
            return
        path = ""
        try:
            path = str(next(p for p in self.output_dir().glob("*.txt") if p.stem == _stem_for(self._current_title(item_id))))
        except StopIteration:
            pass
        self._mark(item_id, status="done", transcript_path=path)
        self._checked.pop(item_id, None)
        self.progress.setValue(self.progress.value() + 1)
        self._refresh_row(item_id)

    def _on_item_failed(self, item_id: str, error: str) -> None:
        if self.sender() is not self._worker:
            return
        self._mark(item_id, status="failed", error=error)
        self.progress.setValue(self.progress.value() + 1)
        self._refresh_row(item_id)

    def _end_run(self, message: str) -> None:
        for it in self._items:
            if it.get("status") in ("running", "waiting"):
                it["status"] = "new"
        self.status_label.setText(message)
        self._fill_table()

    def _on_run_finished(self) -> None:
        if self.sender() is not self._worker:
            return
        ids = set(self._run_ids)
        done = sum(1 for it in self._items if it["id"] in ids and it.get("status") == "done")
        failed = sum(1 for it in self._items if it["id"] in ids and it.get("status") == "failed")
        yt = sum(1 for it in self._items if it["id"] in ids and it.get("status") == "done" and it.get("method") == "youtube")
        msg = f"Finished: {done} done ({yt} from YouTube, {done - yt} from audio)"
        if failed:
            msg += f", {failed} failed (hover the row for why)"
        self._end_run(msg + ". Click an episode to read it.")

    def _on_run_cancelled(self) -> None:
        if self.sender() is not self._worker:
            return
        self._end_run("Stopped.")

    def _on_worker_paused(self) -> None:
        if self.sender() is not self._worker or not self._paused:
            return
        self.status_label.setText("Paused. Press Resume to continue.")

    def _on_pause_clicked(self) -> None:
        if self._worker is None:
            return
        self._paused = not self._paused
        self.pause_button.setText("Resume" if self._paused else "Pause")
        if self._paused:
            self._worker.request_pause()
        else:
            self._worker.request_resume()

    def stop(self) -> None:
        if self._worker is None or self._thread is None:
            return
        self.stop_button.setEnabled(False)
        self.status_label.setText("Stopping...")
        self._worker.request_cancel()
        watched_thread, watched_worker = self._thread, self._worker
        QTimer.singleShot(2500, lambda: self._force_stop_if_still_running(watched_thread, watched_worker))

    def _cleanup_thread(self) -> None:
        if self.sender() is not self._thread:
            return
        self._detach_thread(delete=True)

    def _detach_thread(self, delete: bool) -> None:
        if delete:
            if self._worker is not None:
                self._worker.deleteLater()
            if self._thread is not None:
                self._thread.deleteLater()
        self._worker = None
        self._thread = None
        self._paused = False
        self.pause_button.setText("Pause")
        self.stop_button.setEnabled(True)
        self._update_buttons()

    def _force_stop_if_still_running(self, watched_thread: QThread, watched_worker: QueueWorker) -> None:
        if self._thread is not watched_thread or not watched_thread.isRunning():
            return
        watched_thread.terminate()
        self._detach_thread(delete=False)
        self._end_run("Stopped. The background task may still be finishing quietly.")
        self._poll_stale(watched_thread, watched_worker, 30)

    def _poll_stale(self, thread: QThread, worker: QueueWorker, attempts: int) -> None:
        if not thread.isRunning():
            thread.deleteLater()
            worker.deleteLater()
            return
        if attempts > 0:
            QTimer.singleShot(1000, lambda: self._poll_stale(thread, worker, attempts - 1))


def _stem_for(title: str) -> str:
    from core.queue_worker import _slugify

    return _slugify(title or "transcript")
