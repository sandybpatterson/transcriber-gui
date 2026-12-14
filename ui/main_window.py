"""Main application window: Scribe Studio tab shell (Transcribe / Podcasts /
Library), file picker, model/language options, transcription, export.

The Transcribe tab is a two-state view: an Intake page (drop zone, URL,
options, the queue section) and a Studio page (audio playback, transcript
table with the speaker strip, export) -- switched automatically when a
transcription starts or a saved transcript opens. Up Next was a separate
top-level tab until 2026-11-30, when it was merged in as the Intake
page's queue section (see _build_intake_page). Reopening a saved
transcript happens only from the Library tab -- there is no second,
duplicate way to do it from here.
"""
from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QSettings, QThread, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QIcon
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

    _MULTIMEDIA = True
except ImportError:  # QtMultimedia not installed: no audio playback/preview.
    QAudioOutput = QMediaPlayer = None  # type: ignore[assignment]
    _MULTIMEDIA = False

from core import log_sender, updater
from core.diarization import verification_key
from core.engine import (
    COOKIES_FILE,
    COOKIES_FIREFOX,
    COOKIES_NONE,
    LANGUAGES,
    MODEL_SIZE_LABELS,
    MODEL_SIZES,
    TranscriptionWorker,
    is_url,
    url_fallback_name,
)
from core.library import (
    overwrite_library_entry,
    save_to_library,
    segments_from_entry,
)
from exporters import export_docx, export_srt, export_txt
from ui.channel_manager_dialog import ChannelManagerDialog
from ui.diarization_setup_wizard import DiarizationSetupWizard
from ui.library_tab import LibraryTab
from ui.podcasts_tab import PodcastsTab
from ui.results_view import ResultsView
from ui.settings_dialog import SettingsDialog
from ui.this_week_tab import ThisWeekTab
from ui.up_next_tab import UpNextTab

_logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".avi")
AUTOSAVE_DIR = Path.home() / "Documents" / "TranscriberGUI Autosaves"
ICON_PATH = Path(__file__).resolve().parent.parent / "assets" / "icon.ico"


def _slugify(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return slug[:80] or "transcript"


def _fallback_name(video_path: str) -> str:
    return url_fallback_name(video_path) if is_url(video_path) else Path(video_path).stem


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    """`stem.suffix`, or `stem (2).suffix` etc. if that name is already taken."""
    candidate = directory / f"{stem}{suffix}"
    n = 2
    while candidate.exists():
        candidate = directory / f"{stem} ({n}){suffix}"
        n += 1
    return candidate


def _format_hms(seconds: float) -> str:
    total = int(seconds)
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


class DropZone(QLabel):
    """A label that accepts a dragged-and-dropped video file."""

    def __init__(self, on_file_dropped, parent=None):
        super().__init__(parent)
        self._on_file_dropped = on_file_dropped
        self.setAcceptDrops(True)
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumHeight(120)
        self.setStyleSheet(
            "QLabel { border: 1px solid #334155; border-radius: 8px; padding: 20px; }"
        )
        self.show_empty()

    def show_empty(self) -> None:
        self.setText("Drag and drop a video file here\n(or use Browse below)")

    def set_selected(self, path: str) -> None:
        # The chosen file (or URL) lives here now, instead of a second
        # "No file selected" label row underneath -- one place for it.
        name = path if is_url(path) else Path(path).name
        self.setText(f"{name}\n(Drop another file or Browse to change)")

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path.lower().endswith(VIDEO_EXTENSIONS):
                self._on_file_dropped(path)
                return
        QMessageBox.warning(
            self, "Unsupported file",
            f"Please drop a video file ({', '.join(VIDEO_EXTENSIONS)}).",
        )


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        version = updater.current_version()
        self.setWindowTitle(f"Scribe ({version})" if version else "Scribe")
        if ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(ICON_PATH)))
        self.resize(1100, 760)

        self.video_path: Optional[str] = None
        self._worker: Optional[TranscriptionWorker] = None
        self._thread: Optional[QThread] = None
        self._autosave_path: Optional[Path] = None
        # The video's real resolved title (from title_resolved), used for
        # the manual Export buttons' suggested filename -- without this,
        # a URL source fell back to Path(url).stem, producing garbage
        # like "watch?v=xyz" instead of the actual episode title.
        self._current_title: Optional[str] = None
        # Set only while the Studio shows a transcript opened from the
        # Library -- lets edits save back to that same sidecar instead of
        # just vanishing when the user navigates away (there was no Save
        # button and no unsaved-changes warning; save_to_library was only
        # ever called when a fresh transcription finished).
        self._open_library_path: Optional[Path] = None
        self._open_library_created: str = ""
        self._settings = QSettings("TranscriberGUI", "TranscriberGUI")
        self._channel_dialog: Optional[ChannelManagerDialog] = None

        # Studio audio playback (local files only -- a URL source's audio
        # lives in a temp dir that the worker cleans up). Created lazily.
        self._player = None
        self._player_audio = None

        # Batch state: set by _start_batch(), consumed as each item's
        # worker finishes/fails/cancels. None means "not running a batch"
        # -- every batch-aware handler below checks this first so the
        # normal single-video flow (the common case) stays completely
        # unaffected when it's None. (The queue section on the Transcribe
        # tab's Intake page is the queue UI now; _start_batch is kept for
        # the old path but no longer invoked by the batch button -- see
        # _open_batch_setup.)
        self._batch_queue: Optional[list[dict]] = None
        self._batch_index: int = 0
        self._batch_output_dir: Optional[Path] = None
        self._batch_formats: list[str] = [".txt"]
        # One entry per video in the batch, in queue order:
        # {"url", "title", "filename", "status", "detail"} with status
        # "done" / "skipped" / "failed" / "cancelled". This is what the
        # end-of-batch summary dialog shows, and what a retry re-runs
        # from. Each to-run queue item also carries its entry under
        # "_result" so the finish/fail handlers can update it in place.
        self._batch_results: list[dict] = []

        # Self-update (check / pull+restart) runs on its own thread so a
        # slow fetch never freezes the window.
        self._update_worker: Optional[updater.UpdateWorker] = None
        self._update_thread: Optional[QThread] = None
        self._apply_after_check = False
        # Frozen-exe update state: a release waiting to be downloaded
        # after the check thread winds down.
        self._download_after_check = False
        self._pending_release = None

        self._build_ui()

        # The channel watcher window starts and finishes jobs on its own,
        # with no signal back to this window -- polling once a second is
        # the simplest way to keep the Update button's greyed-out state
        # honest for both kinds of work.
        self._update_state_timer = QTimer(self)
        self._update_state_timer.timeout.connect(self._refresh_update_button)
        self._update_state_timer.start(1000)
        self._last_seen_staged_tag: Optional[str] = None  # for logging, not spamming every tick
        self._refresh_update_button()

    def closeEvent(self, event) -> None:
        # Confirmed: with no override here, closing the window while a
        # transcription was running left the background thread executing
        # invisibly -- the process doesn't stop just because its window
        # did. terminate() immediately rather than the graceful
        # "cooperative cancel, then force-stop after a delay" dance used
        # for the visible Cancel button: the user closing the window
        # wants everything stopped now, and a delayed QTimer might not
        # even get a chance to fire once the last window (and, by Qt's
        # default quitOnLastWindowClose, the whole app) is gone.
        if self._thread is not None and self._thread.isRunning():
            if self._worker is not None:
                self._worker.request_cancel()
            self._thread.terminate()
        # The channel watcher window is independent and may have its own
        # job running -- closing it here triggers its own closeEvent,
        # which stops that the same way.
        if self._channel_dialog is not None:
            self._channel_dialog.close()
        # Same for the queue section's conversion run and any podcast
        # feed hydration in flight -- both own their threads the same way.
        if self.up_next_tab.is_busy():
            self.up_next_tab.stop()
        if self.this_week_tab.is_busy():
            self.this_week_tab.stop()
        self.podcasts_tab.stop_background_work()
        self._stop_player()
        # Send the log back, AFSD-style, when a GitHub token is saved in
        # Settings -- best effort, never blocks closing for long (10 s
        # timeout inside the sender) and never raises.
        try:
            ok, message = log_sender.send_logs_if_configured(self._settings)
            if ok:
                _logger.info("Log send on close: %s", message)
        except Exception:  # noqa: BLE001 - closing must never fail on a send
            pass
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # UI construction: Scribe Studio tab shell
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget()
        central_layout = QVBoxLayout(central)
        self._tabs = QTabWidget()
        central_layout.addWidget(self._tabs)

        # Kept as an attribute (not just a local) so _show_queue() can
        # switch back to it regardless of which other tab is active --
        # the Up Next tab was merged into this one on 2026-11-30, see
        # _build_intake_page.
        self._transcribe_tab = self._build_transcribe_tab()
        self._tabs.addTab(self._transcribe_tab, "Transcribe")

        self.podcasts_tab = PodcastsTab(self)
        self.podcasts_tab.queue_requested.connect(self._on_podcast_queue_requested)
        # Renamed "Podcasts" -> "Shows" with the This Week tab (2026-12-14):
        # it is where shows are added/imported; This Week is where
        # episodes are picked and read.
        self._tabs.addTab(self.podcasts_tab, "Shows")

        self.library_tab = LibraryTab(self)
        self.library_tab.open_transcript_requested.connect(self._open_library_entry)
        self._tabs.addTab(self.library_tab, "Library")

        # This Week (added 2026-12-14): the main screen -- this week's
        # episodes from every show, YouTube transcript first, audio as
        # the fallback. First tab and the one shown at launch. Model and
        # language come from the Transcribe tab's settings row, the same
        # single place the queue reads them from.
        self.this_week_tab = ThisWeekTab(
            self,
            get_model_size=lambda: self.model_combo.currentData(),
            get_language=lambda: LANGUAGES.get(self.language_combo.currentText()),
            get_feed_titles=lambda: {u: f.title for u, f in getattr(self.podcasts_tab, "_feeds", {}).items()},
        )
        self._tabs.insertTab(0, self.this_week_tab, "This Week")
        self._tabs.setCurrentIndex(0)

        self.setCentralWidget(central)

    def _build_transcribe_tab(self) -> QWidget:
        """The Transcribe tab: a QStackedWidget (Intake / Studio) above the
        shared Start / Cancel / progress / status row."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(8)

        self._stack = QStackedWidget()
        self._intake_page = self._build_intake_page()
        self._studio_page = self._build_studio_page()
        self._stack.addWidget(self._intake_page)
        self._stack.addWidget(self._studio_page)
        layout.addWidget(self._stack, stretch=1)

        start_row = QHBoxLayout()
        self.start_button = QPushButton("Start transcription")
        self.start_button.setEnabled(False)
        self.start_button.clicked.connect(self._start_transcription)
        start_row.addWidget(self.start_button, stretch=1)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setVisible(False)
        self.cancel_button.clicked.connect(self._cancel_transcription)
        start_row.addWidget(self.cancel_button)
        layout.addLayout(start_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        # "Check for updates" used to sit in the Intake page's row of
        # transcription actions, where it didn't belong -- it lives down
        # here now, beside the status line and out of the working flow.
        status_row = QHBoxLayout()
        self.status_label = QLabel("")
        status_row.addWidget(self.status_label, stretch=1)
        self.update_button = QPushButton("Check for updates")
        self.update_button.clicked.connect(self._on_update_button_clicked)
        status_row.addWidget(self.update_button)
        layout.addLayout(status_row)

        return tab

    def _set_start_enabled(self, enabled: bool) -> None:
        # The Intake page has its own Start button next to the file
        # choice; both start the same transcription, so they share one
        # enabled state.
        self.start_button.setEnabled(enabled)
        if hasattr(self, "intake_start_button"):
            self.intake_start_button.setEnabled(enabled)

    def _build_intake_page(self) -> QWidget:
        """Page 0: drop zone, file/URL pickers, options, the queue
        section. Wrapped in a QScrollArea (added 2026-11-30) -- without
        one, this page's content (drop zone, several option rows, the
        logs row, and now the whole queue section) was squeezed to fit
        the window, which starved the queue table down to about one
        visible row at the app's default size. Owner report: "the up
        next list is hard to see" -- confirmed directly, measured at
        72px tall (~1 row) before this fix. Scrolling lets every section
        keep its natural size instead."""
        page = QWidget()
        layout = QVBoxLayout(page)
        # Even 10px gaps between sections -- the old default spacing left
        # the page lopsided, wide gaps in some places and none in others.
        layout.setSpacing(10)

        self.drop_zone = DropZone(self._set_video_path)
        layout.addWidget(self.drop_zone)

        # Start sits here now, next to the file choice, instead of only
        # at the very bottom under the queue -- after picking a file at
        # the top, the action is right beside it.
        browse_row = QHBoxLayout()
        self.intake_start_button = QPushButton("Start transcription")
        self.intake_start_button.setEnabled(False)
        self.intake_start_button.clicked.connect(self._start_transcription)
        browse_row.addWidget(self.intake_start_button)
        browse_row.addStretch(1)
        browse_button = QPushButton("Browse...")
        browse_button.clicked.connect(self._browse_file)
        browse_row.addWidget(browse_button)
        layout.addLayout(browse_row)

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel("Or paste a video URL (YouTube, Facebook, etc.):"))
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("https://www.youtube.com/watch?v=...")
        self.url_input.returnPressed.connect(self._use_url)
        self.url_input.textChanged.connect(self._on_url_text_changed)
        url_row.addWidget(self.url_input, stretch=1)
        use_url_button = QPushButton("Use URL")
        use_url_button.clicked.connect(self._use_url)
        url_row.addWidget(use_url_button)
        layout.addLayout(url_row)

        channels_row = QHBoxLayout()
        settings_button = QPushButton("Settings...")
        settings_button.setToolTip("Log sending and other app settings.")
        settings_button.clicked.connect(self._open_settings)
        channels_row.addWidget(settings_button)
        channels_row.addStretch(1)
        batch_button = QPushButton("Transcribe multiple URLs...")
        batch_button.clicked.connect(self._open_batch_setup)
        channels_row.addWidget(batch_button)
        watch_channels_button = QPushButton("Check YouTube Channels...")
        watch_channels_button.setToolTip(
            "Manual only -- checks run when you press the button inside, never on a schedule."
        )
        watch_channels_button.clicked.connect(self._open_channel_manager)
        channels_row.addWidget(watch_channels_button)
        layout.addLayout(channels_row)

        options_row = QHBoxLayout()

        model_col = QVBoxLayout()
        model_col.addWidget(QLabel("Transcription quality"))
        self.model_combo = QComboBox()
        for size in MODEL_SIZES:
            self.model_combo.addItem(MODEL_SIZE_LABELS.get(size, size), size)
        self.model_combo.setCurrentIndex(MODEL_SIZES.index("base"))
        model_col.addWidget(self.model_combo)
        options_row.addLayout(model_col)

        language_col = QVBoxLayout()
        language_col.addWidget(QLabel("Language"))
        self.language_combo = QComboBox()
        self.language_combo.addItems(LANGUAGES.keys())
        language_col.addWidget(self.language_combo)
        options_row.addLayout(language_col)

        signin_col = QVBoxLayout()
        signin_col.addWidget(QLabel("Sign in for private videos"))
        self.cookies_combo = QComboBox()
        self.cookies_combo.addItem("Don't sign in", COOKIES_NONE)
        self.cookies_combo.addItem("Use my Firefox login", COOKIES_FIREFOX)
        self.cookies_combo.addItem("Use a cookies.txt file...", COOKIES_FILE)
        self.cookies_combo.setToolTip(
            "Most Facebook videos outside public Pages (friends-only posts, groups,\n"
            "many reels) can only be fetched while signed in. Firefox's login is read\n"
            "directly; Chrome and Edge lock theirs, so export a cookies.txt instead."
        )
        self._select_cookies_source(self._settings.value("cookies_source", COOKIES_NONE, type=str))
        self.cookies_combo.activated.connect(self._on_cookies_source_chosen)
        signin_col.addWidget(self.cookies_combo)
        options_row.addLayout(signin_col)

        layout.addLayout(options_row)

        self.diarize_checkbox = QCheckBox("Identify speakers (diarization)")
        layout.addWidget(self.diarize_checkbox)

        self.diarize_panel = QWidget()
        diarize_layout = QHBoxLayout(self.diarize_panel)
        diarize_layout.setContentsMargins(20, 0, 0, 8)

        # --- setup state: shown until the token is verified against every
        # required repo -- opens the step-by-step wizard rather than an
        # inline wall of instructions ---
        self.diarize_setup_widget = QWidget()
        setup_layout = QHBoxLayout(self.diarize_setup_widget)
        setup_layout.setContentsMargins(0, 0, 0, 0)
        setup_button = QPushButton("Set up speaker identification...")
        setup_button.clicked.connect(self._open_diarization_setup)
        setup_layout.addWidget(setup_button)
        setup_layout.addStretch(1)
        diarize_layout.addWidget(self.diarize_setup_widget)

        # --- verified state: shown once every required repo is confirmed ---
        self.diarize_verified_widget = QWidget()
        verified_layout = QHBoxLayout(self.diarize_verified_widget)
        verified_layout.setContentsMargins(0, 0, 0, 0)
        verified_layout.addWidget(QLabel("Speaker identification ready."))
        change_token_button = QPushButton("Change...")
        change_token_button.clicked.connect(self._open_diarization_setup)
        verified_layout.addWidget(change_token_button)
        verified_layout.addStretch(1)
        diarize_layout.addWidget(self.diarize_verified_widget)

        layout.addWidget(self.diarize_panel)
        self.diarize_panel.setVisible(False)
        self.diarize_checkbox.toggled.connect(self._on_diarize_toggled)

        # (The log-sending token row used to sit here, between the
        # options and the queue -- it moved to the Settings dialog.)

        # Up Next merged in here as this tab's queue section on
        # 2026-11-30 (owner's direction: "upnext is just the que on the
        # transcribe tab") -- it reads model/language/diarize from the
        # three controls above instead of carrying its own second copy
        # of them, which is the "one shared settings row" part of that
        # direction. Queuing from Podcasts or "Transcribe multiple URLs"
        # switches here via _show_queue().
        queue_label = QLabel("Queue")
        font = queue_label.font()
        font.setBold(True)
        font.setPointSize(font.pointSize() + 2)
        queue_label.setFont(font)
        layout.addWidget(queue_label)
        self.up_next_tab = UpNextTab(
            self,
            get_model_size=lambda: self.model_combo.currentData(),
            get_language=lambda: LANGUAGES.get(self.language_combo.currentText()),
            get_diarize=lambda: self.diarize_checkbox.isChecked(),
        )
        self.up_next_tab.queue_changed.connect(self._on_up_next_changed)
        layout.addWidget(self.up_next_tab, stretch=1)

        scroll = QScrollArea()
        scroll.setWidget(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        return scroll

    def _build_studio_page(self) -> QWidget:
        """Page 1: title bar, audio playback, transcript table, export."""
        page = QWidget()
        layout = QVBoxLayout(page)

        title_row = QHBoxLayout()
        self._studio_title_label = QLabel("Transcript")
        title_row.addWidget(self._studio_title_label, stretch=1)
        new_button = QPushButton("New")
        new_button.setToolTip("Back to the intake page to transcribe something else.")
        new_button.clicked.connect(self._show_intake)
        title_row.addWidget(new_button)
        layout.addLayout(title_row)

        playback_row = QHBoxLayout()
        self._play_button = QPushButton("Play")
        self._play_button.clicked.connect(self._on_play_pause_clicked)
        playback_row.addWidget(self._play_button)
        self._seek_slider = QSlider(Qt.Orientation.Horizontal)
        self._seek_slider.setRange(0, 0)
        self._seek_slider.sliderMoved.connect(self._on_seek_slider_moved)
        playback_row.addWidget(self._seek_slider, stretch=1)
        self._time_label = QLabel("0:00 / 0:00")
        playback_row.addWidget(self._time_label)
        layout.addLayout(playback_row)
        if not _MULTIMEDIA:
            self._play_button.setEnabled(False)
            self._play_button.setToolTip("Audio playback needs QtMultimedia.")

        self.results_view = ResultsView()
        self.results_view.timestamp_clicked.connect(self._on_results_timestamp_clicked)
        self.results_view.segments_changed.connect(self._on_studio_edit)
        layout.addWidget(self.results_view, stretch=1)

        export_row = QHBoxLayout()
        self.export_txt_button = QPushButton("Export .txt")
        self.export_srt_button = QPushButton("Export .srt")
        self.export_docx_button = QPushButton("Export .docx")
        for button, handler in (
            (self.export_txt_button, self._export_txt),
            (self.export_srt_button, self._export_srt),
            (self.export_docx_button, self._export_docx),
        ):
            button.setEnabled(False)
            button.clicked.connect(handler)
            export_row.addWidget(button)
        layout.addLayout(export_row)

        return page

    # ------------------------------------------------------------------
    # Transcribe tab: Intake / Studio switching, Library, cross-tab wiring
    # ------------------------------------------------------------------
    def _show_studio(self) -> None:
        self._stack.setCurrentWidget(self._studio_page)
        self._refresh_play_button()

    def _show_intake(self) -> None:
        self._stop_player()
        self._open_library_path = None
        self._stack.setCurrentWidget(self._intake_page)

    def _open_library_entry(self, entry: dict) -> None:
        """Load a saved transcript from the Library into the Studio."""
        segments = segments_from_entry(entry)
        self.results_view.set_segments(segments)
        self._current_title = entry.get("title") or None
        self._open_library_path = entry.get("path")
        self._open_library_created = entry.get("created") or ""
        source = entry.get("source") or ""
        # Playback only works for a local file that still exists.
        self.video_path = source if source and not is_url(source) and Path(source).exists() else None
        self._studio_title_label.setText(self._current_title or "Transcript")
        self._refresh_play_button()
        self._set_export_enabled(bool(segments))
        self._show_studio()
        self.status_label.setText(f"Opened {self._current_title or 'transcript'} from the Library.")

    def _on_studio_edit(self) -> None:
        """A speaker rename or text edit just happened in the Studio.

        Only reopened Library transcripts have anywhere to save back to --
        a transcription in progress or just finished isn't done until
        _on_transcription_finished writes its own sidecar, which still
        happens exactly as before.
        """
        if self._open_library_path is None:
            return
        try:
            overwrite_library_entry(
                self._open_library_path,
                self._current_title or "Transcript",
                self.results_view.segments(),
                source=self.video_path or "",
                created=self._open_library_created,
            )
        except OSError:
            _logger.exception("Could not save Studio edit back to %s", self._open_library_path)
        self.library_tab.refresh()

    def _show_queue(self) -> None:
        """Switch to the Transcribe tab's Intake page, where the queue
        section lives. Doesn't disturb the Studio page's own state if
        it's showing a transcript -- the user can still get back to it
        without losing it, just not while looking at the queue."""
        self._tabs.setCurrentWidget(self._transcribe_tab)
        self._stack.setCurrentWidget(self._intake_page)

    def _on_podcast_queue_requested(self, items) -> None:
        # Episodes without an audio file (a feed entry with no enclosure)
        # cannot be transcribed -- skip them instead of queueing a
        # failure, and say so on the queue section.
        usable = [it for it in items if (it.get("audio_url_or_path") or "").strip()]
        dropped = len(items) - len(usable)
        if usable:
            self.up_next_tab.add_items(usable)
            self._show_queue()
        if dropped:
            # Appended rather than set outright -- add_items() may have
            # already put its own "N duplicate(s) skipped" note on this
            # same label, and the two reasons aren't mutually exclusive.
            note = f"{dropped} episode(s) have no audio file to transcribe and were skipped."
            existing = self.up_next_tab.status_label.text()
            self.up_next_tab.status_label.setText(f"{existing} {note}" if existing else note)

    def _on_up_next_changed(self) -> None:
        # A queue item finished (or was added/removed): the Library may
        # have a new sidecar to show.
        self.library_tab.refresh()

    # ------------------------------------------------------------------
    # Studio audio playback (local files only)
    # ------------------------------------------------------------------
    def _ensure_player(self):
        if not _MULTIMEDIA:
            return None
        if self._player is None:
            self._player = QMediaPlayer(self)
            self._player_audio = QAudioOutput(self)
            self._player.setAudioOutput(self._player_audio)
            self._player.positionChanged.connect(self._on_player_position_changed)
            self._player.durationChanged.connect(self._on_player_duration_changed)
            self._player.playbackStateChanged.connect(self._on_player_state_changed)
            self._player.errorOccurred.connect(self._on_player_error)
        return self._player

    def _refresh_play_button(self) -> None:
        if not _MULTIMEDIA:
            self._play_button.setEnabled(False)
            self._play_button.setToolTip("Audio playback needs QtMultimedia.")
            return
        playable = bool(
            self.video_path and not is_url(self.video_path) and Path(self.video_path).exists()
        )
        has_source = self._player is not None and not self._player.source().isEmpty()
        self._play_button.setEnabled(playable or has_source)
        self._play_button.setToolTip(
            "" if (playable or has_source) else "Audio playback is only available for local video files."
        )

    def _stop_player(self) -> None:
        if self._player is not None:
            self._player.stop()

    def _on_play_pause_clicked(self) -> None:
        player = self._ensure_player()
        if player is None:
            return
        if player.source().isEmpty():
            if self.video_path and not is_url(self.video_path) and Path(self.video_path).exists():
                player.setSource(QUrl.fromLocalFile(self.video_path))
            else:
                return
        if player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            player.pause()
        else:
            player.play()

    def _on_player_position_changed(self, position_ms: int) -> None:
        self._seek_slider.blockSignals(True)
        self._seek_slider.setValue(position_ms)
        self._seek_slider.blockSignals(False)
        duration = self._player.duration() if self._player is not None else 0
        self._time_label.setText(f"{_format_hms(position_ms / 1000)} / {_format_hms(duration / 1000)}")

    def _on_player_duration_changed(self, duration_ms: int) -> None:
        self._seek_slider.setRange(0, duration_ms)
        self._time_label.setText(f"0:00 / {_format_hms(duration_ms / 1000)}")

    def _on_player_state_changed(self, _state) -> None:
        if self._player is None:
            return
        playing = self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        self._play_button.setText("Pause" if playing else "Play")

    def _on_seek_slider_moved(self, value: int) -> None:
        if self._player is not None:
            self._player.setPosition(value)

    def _on_results_timestamp_clicked(self, start_seconds: float) -> None:
        """Clicking a transcript row seeks the player to that moment."""
        player = self._ensure_player()
        if player is None:
            return
        if player.source().isEmpty():
            if self.video_path and not is_url(self.video_path) and Path(self.video_path).exists():
                player.setSource(QUrl.fromLocalFile(self.video_path))
            else:
                return
        player.setPosition(int(start_seconds * 1000))
        if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            player.play()

    def _on_player_error(self, _error, error_string: str) -> None:
        self.status_label.setText(f"Audio playback failed: {error_string}")

    # ------------------------------------------------------------------
    # File selection
    # ------------------------------------------------------------------
    def _browse_file(self) -> None:
        pattern = " ".join(f"*{ext}" for ext in VIDEO_EXTENSIONS)
        path, _ = QFileDialog.getOpenFileName(
            self, "Select a video file", "", f"Video files ({pattern})"
        )
        if path:
            self._set_video_path(path)

    def _use_url(self) -> None:
        url = self.url_input.text().strip()
        if not url:
            return
        if not is_url(url):
            QMessageBox.warning(self, "Not a URL", "That doesn't look like a valid http(s) URL.")
            return
        self._set_video_path(url)

    def _on_url_text_changed(self, text: str) -> None:
        # Pasting a URL (or typing one out) used to leave Start greyed out
        # until Enter or "Use URL" was pressed -- nothing else enables
        # Start. Accept it the moment it looks valid instead.
        if is_url(text.strip()):
            self._set_video_path(text.strip())

    def _set_video_path(self, path: str) -> None:
        self.video_path = path
        self.drop_zone.set_selected(path)
        self._set_start_enabled(True)
        self._refresh_play_button()

    def _select_cookies_source(self, source: str) -> None:
        index = self.cookies_combo.findData(source)
        self.cookies_combo.setCurrentIndex(index if index >= 0 else 0)

    def _on_cookies_source_chosen(self, _index: int) -> None:
        source = self.cookies_combo.currentData()
        if source == COOKIES_FILE:
            path, _ = QFileDialog.getOpenFileName(
                self, "Select an exported cookies.txt file", "", "Cookie files (*.txt);;All files (*)"
            )
            if not path:
                # Backing out of the picker means "never mind" -- keep
                # whatever was in effect before rather than a file option
                # with no file behind it.
                self._select_cookies_source(self._settings.value("cookies_source", COOKIES_NONE, type=str))
                return
            self._settings.setValue("cookies_file", path)
        self._settings.setValue("cookies_source", source)

    def _get_hf_token(self) -> str:
        return self._settings.value("hf_token", "", type=str)

    def _on_diarize_toggled(self, checked: bool) -> None:
        self.diarize_panel.setVisible(checked)
        if checked:
            self._refresh_diarize_setup_state()

    def _open_settings(self) -> None:
        # Log sending (and future app settings) live here now, not in
        # the middle of the Transcribe tab.
        dialog = SettingsDialog(self._settings, self)
        dialog.exec()

    def _refresh_diarize_setup_state(self) -> None:
        # "Verified" means this exact token already passed a real access
        # check against the current required-repos list -- the app adding
        # a newly-discovered repo falls back to setup state automatically,
        # since that hasn't been (re)tested yet.
        token = self._get_hf_token()
        verified_key = self._settings.value("hf_token_verified_key", "", type=str)
        is_verified = bool(token) and verification_key(token) == verified_key
        self.diarize_setup_widget.setVisible(not is_verified)
        self.diarize_verified_widget.setVisible(is_verified)

    def _open_diarization_setup(self) -> None:
        wizard = DiarizationSetupWizard(self, existing_token=self._get_hf_token())
        wizard.setup_completed.connect(lambda _token: self._refresh_diarize_setup_state())
        wizard.exec()

    def _open_channel_manager(self) -> None:
        language = LANGUAGES.get(self.language_combo.currentText())
        diarize = self.diarize_checkbox.isChecked()
        hf_token = self._get_hf_token() or None
        if self._channel_dialog is None:
            self._channel_dialog = ChannelManagerDialog(
                self, self.model_combo.currentData(), language, diarize, hf_token
            )
            self._channel_dialog.video_rerun_requested.connect(self._rerun_video_from_channel)
        else:
            self._channel_dialog.update_transcription_settings(
                self.model_combo.currentData(), language, diarize, hf_token
            )
        self._channel_dialog.show()
        self._channel_dialog.raise_()
        self._channel_dialog.activateWindow()

    # ------------------------------------------------------------------
    # Batch (multiple pasted URLs) -- now queued on the queue section
    # ------------------------------------------------------------------
    def _open_batch_setup(self) -> None:
        from ui.batch_setup_dialog import BatchSetupDialog

        dialog = BatchSetupDialog(self)
        if dialog.exec() and dialog.queue:
            # The Transcribe tab's queue section is the queue UI now:
            # hand the confirmed queue there (same playlist expansion,
            # title lookup, formats and output folder the dialog already
            # collected) instead of running it through the old
            # one-at-a-time main-window path.
            queue_items = [
                {
                    "id": uuid.uuid4().hex,
                    "source_type": "url",
                    "title": item.get("title") or item["filename"],
                    "subtitle": "",
                    "audio_url_or_path": item["url"],
                    "duration_seconds": None,
                    "language": None,
                    "diarize": False,
                    "status": "queued",
                    "transcript_path": None,
                    "error": "",
                }
                for item in dialog.queue
            ]
            self.up_next_tab.add_items(queue_items, output_dir=dialog.output_dir, formats=dialog.formats)
            self._show_queue()

    def _start_batch(self, queue: list[dict], output_dir: Path, formats: Optional[list[str]] = None) -> None:
        if self._worker is not None:
            QMessageBox.warning(
                self, "Already running",
                "A transcription is already in progress. Wait for it to finish, or cancel it, first.",
            )
            return
        self._batch_formats = formats or [".txt"]
        self._batch_output_dir = output_dir
        # A re-run (after a cancel, or a retry) skips videos whose
        # transcripts are already saved in the output folder, so it
        # resumes where the last run stopped instead of redoing finished
        # work and piling up "name (2).txt" copies.
        self._batch_results = []
        self._batch_queue = []
        for item in queue:
            stem = Path(item["filename"]).stem
            entry = {
                "url": item["url"],
                "title": item.get("title") or item["filename"],
                "filename": item["filename"],
                "status": "cancelled",
                "detail": "",
            }
            self._batch_results.append(entry)
            if all((output_dir / f"{stem}{ext}").exists() for ext in self._batch_formats):
                entry["status"] = "skipped"
                entry["detail"] = ", ".join(self._batch_formats)
            else:
                item["_result"] = entry
                self._batch_queue.append(item)
        if not self._batch_queue:
            self._finish_batch()
            return
        self._batch_index = 0
        self._run_current_batch_item()

    def _run_current_batch_item(self) -> None:
        item = self._batch_queue[self._batch_index]
        self.url_input.setText(item["url"])
        self._use_url()
        self._start_transcription()

    def _batch_progress_text(self) -> str:
        item = self._batch_queue[self._batch_index]
        name = item.get("title") or item["filename"]
        return f"({self._batch_index + 1}/{len(self._batch_queue)}) {name}"

    def _export_current_batch_item(self, segments) -> None:
        item = self._batch_queue[self._batch_index]
        result = item.get("_result")
        exporters = {".txt": export_txt, ".srt": export_srt, ".docx": export_docx}
        saved: list[str] = []
        try:
            self._batch_output_dir.mkdir(parents=True, exist_ok=True)
            for ext in self._batch_formats:
                out_path = _unique_path(self._batch_output_dir, Path(item["filename"]).stem, ext)
                exporters[ext](segments, str(out_path))
                saved.append(out_path.name)
        except OSError as exc:
            if result is not None:
                result["status"] = "failed"
                result["detail"] = f"save failed: {exc}"
            return
        if result is not None:
            result["status"] = "done"
            result["detail"] = ", ".join(saved)

    def _advance_or_finish_batch(self) -> None:
        self._batch_index += 1
        if self._batch_index >= len(self._batch_queue):
            self._finish_batch()
            return
        self._run_current_batch_item()

    def _finish_batch(self) -> None:
        results = self._batch_results
        output_dir = self._batch_output_dir
        done = sum(1 for r in results if r["status"] == "done")
        skipped = sum(1 for r in results if r["status"] == "skipped")
        failed = sum(1 for r in results if r["status"] == "failed")
        summary = f"Batch complete: {done}/{len(results)} saved to {output_dir}"
        if skipped:
            summary += f" ({skipped} already saved)"
        if failed:
            summary += f" ({failed} failed)"
        self.status_label.setText(summary)
        self._batch_queue = None
        self._batch_index = 0
        self._batch_output_dir = None
        self._batch_results = []
        self._show_batch_summary(results, output_dir)

    def _show_batch_summary(self, results: list[dict], output_dir: Path) -> None:
        from ui.batch_summary_dialog import BatchSummaryDialog

        dialog = BatchSummaryDialog(results, output_dir, self)
        if not dialog.exec() or not dialog.retry_requested:
            return
        retry_queue = [
            {"url": r["url"], "filename": r["filename"], "title": r["title"]}
            for r in results
            if r["status"] in ("failed", "cancelled")
        ]
        if retry_queue:
            self._start_batch(retry_queue, output_dir, self._batch_formats)

    # ------------------------------------------------------------------
    # Transcription
    # ------------------------------------------------------------------
    def _rerun_video_from_channel(self, url: str) -> None:
        """Handles "Re-run" from the channel video browser: loads the URL
        into the main window exactly as if it had been pasted, and runs it
        through this window's own pipeline rather than a second parallel
        one -- same progress bar, results table, autosave, everything."""
        self.raise_()
        self.activateWindow()
        self.url_input.setText(url)
        self._use_url()
        self._start_transcription()

    def _start_transcription(self) -> None:
        if not self.video_path:
            return
        if self._worker is not None:
            QMessageBox.warning(
                self, "Already running",
                "A transcription is already in progress. Wait for it to finish, or cancel it, first.",
            )
            return

        self._stop_player()
        self._show_studio()
        self.results_view.clear()
        self._set_export_enabled(False)
        self._set_start_enabled(False)
        self.cancel_button.setVisible(True)
        self.cancel_button.setEnabled(True)
        self.progress_bar.setVisible(True)
        self.status_label.setText("Starting...")
        self._current_title = None
        self._open_library_path = None
        self._studio_title_label.setText("Transcribing...")

        language = LANGUAGES.get(self.language_combo.currentText())

        AUTOSAVE_DIR.mkdir(parents=True, exist_ok=True)
        self._autosave_path = _unique_path(
            AUTOSAVE_DIR, _slugify(_fallback_name(self.video_path)), ".txt"
        )

        self._worker = TranscriptionWorker(
            video_path=self.video_path,
            model_size=self.model_combo.currentData(),
            language=language,
            diarize=self.diarize_checkbox.isChecked(),
            hf_token=self._get_hf_token() or None,
        )
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        worker = self._worker
        thread = self._thread

        # Every handler below is a real bound method of `self` (a QObject
        # living on the GUI thread) rather than a wrapping closure -- that's
        # what lets Qt's auto-connection logic detect these signals cross
        # threads and marshal them onto the GUI thread automatically. A
        # bare closure has no attached QObject for Qt to inspect, so it
        # can't tell -- and silently runs the handler (and whatever widgets
        # it touches) directly on the worker's background thread instead.
        # That's a real crash found by running this for real: mutating
        # QWidgets off the GUI thread eventually segfaults, consistently
        # right after the burst of updates near the end of a transcription.
        # Wrapping in `type=Qt.ConnectionType.QueuedConnection` does NOT
        # fix this for a bare closure either -- confirmed directly, Qt still
        # needs a real QObject receiver to queue against.
        #
        # A force-stopped worker's OS thread can't reliably be disconnected
        # (see _force_stop_if_still_running) -- disconnect() blocks the same
        # way wait() does against a thread with no cancellation point. So
        # instead of relying on disconnecting a stale worker, every handler
        # checks self.sender() against the worker/thread that's still
        # current before doing anything -- a signal from an abandoned
        # worker that fires late is then simply inert, no blocking call
        # required.
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_phase_message)
        worker.title_resolved.connect(self._on_title_resolved)
        worker.segment_progress.connect(self._on_segment_progress)
        worker.segment_ready.connect(self._on_segment_ready)
        worker.finished.connect(self._on_transcription_finished)
        worker.failed.connect(self._on_transcription_failed)
        worker.cancelled.connect(self._on_transcription_cancelled)
        # These three only tell the worker's own thread to quit -- harmless
        # even if stale, and bound to this specific thread regardless.
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.cancelled.connect(thread.quit)
        thread.finished.connect(self._cleanup_thread)

        thread.start()

    def _on_title_resolved(self, title: str) -> None:
        if self.sender() is not self._worker:
            return
        self._current_title = title
        self._studio_title_label.setText(title)
        AUTOSAVE_DIR.mkdir(parents=True, exist_ok=True)
        self._autosave_path = _unique_path(AUTOSAVE_DIR, _slugify(title), ".txt")

    def _on_segment_ready(self, segment) -> None:
        if self.sender() is not self._worker:
            return
        self.results_view.add_segment(segment)
        # Re-writes the whole file each time rather than appending a line --
        # simpler and reuses export_txt as-is, and transcripts are small
        # enough that this stays cheap. Never let a write failure (e.g. a
        # full disk) take down the transcription itself.
        if self._autosave_path is None:
            return
        try:
            export_txt(self.results_view.segments(), str(self._autosave_path))
        except OSError:
            pass

    def _cancel_transcription(self) -> None:
        if self._worker is None or self._thread is None:
            return
        self.cancel_button.setEnabled(False)
        self.status_label.setText("Cancelling...")
        self._worker.request_cancel()

        # The worker checks for cancellation between pipeline steps, but it can
        # also be stuck in a single blocking call (a model download with a dead
        # connection, a very slow ffmpeg run) that never reaches a checkpoint.
        # Give it a couple of seconds to stop cleanly, then force it — but only
        # this specific run, in case a new one has since been started.
        watched_thread = self._thread
        watched_worker = self._worker
        QTimer.singleShot(
            2500, lambda: self._force_stop_if_still_running(watched_thread, watched_worker)
        )

    def _force_stop_if_still_running(self, watched_thread: QThread, watched_worker: TranscriptionWorker) -> None:
        if self._thread is not watched_thread or not watched_thread.isRunning():
            return

        # terminate() asks the OS to kill the thread, but a thread with no
        # cancellation point (a tight compute loop, some native calls) may
        # never actually respond to it. Critically, QThread.wait() is *not*
        # reliably bounded by its own timeout in that case either — measured
        # directly, wait(1000) can simply never return. So this never blocks
        # the GUI thread waiting for confirmation: terminate(), detach right
        # away, and let a non-blocking poll finish the cleanup later if the
        # OS thread ever actually dies.
        watched_thread.terminate()

        # No disconnect() call here on purpose: it carries the exact same
        # risk as wait() above -- confirmed directly, it can block just as
        # indefinitely against a thread with no cancellation point. Safety
        # against a late signal from this abandoned worker instead comes
        # from the identity guard set up in _start_transcription, which
        # needs no blocking call at all.
        #
        # Known residual limitation: if the worker thread is truly never
        # yielding the GIL at all (a tight pure-Python or non-releasing
        # native loop with no I/O), even this UI update can be delayed
        # behind it -- an inherent constraint of CPython's single GIL, not
        # something fixable from the application side short of moving
        # transcription into a separate process. In practice this doesn't
        # come up: ffmpeg extraction is subprocess/I/O-bound and faster-
        # whisper's native inference releases the GIL during computation
        # the same way blocking I/O does, so real hangs behave like the
        # network-stall / slow-I/O case this mechanism was built for.
        self.status_label.setText(
            "Cancelled — the background task could not be confirmed stopped "
            "and may still be finishing silently. Safe to start another one."
            f"{self._autosave_note()}"
        )
        self._set_export_enabled(bool(self.results_view.segments()))
        self._detach_thread(delete=False)
        self._poll_for_stale_thread_cleanup(watched_thread, watched_worker, attempts_left=30)

    def _poll_for_stale_thread_cleanup(self, thread: QThread, worker: TranscriptionWorker, attempts_left: int) -> None:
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

    def _cleanup_thread(self) -> None:
        if self.sender() is not self._thread:
            return
        self._detach_thread(delete=True)
        # By this point self._worker/_thread are already None (set just
        # above), so the next item's _start_transcription() won't trip
        # the "already running" guard. A cancelled batch already cleared
        # _batch_queue back in _on_transcription_cancelled, so this only
        # fires here for a completed or failed item -- both continue.
        if self._batch_queue is not None:
            self._advance_or_finish_batch()

    def _detach_thread(self, delete: bool) -> None:
        self.progress_bar.setVisible(False)
        self.cancel_button.setVisible(False)
        self.cancel_button.setEnabled(True)
        self._set_start_enabled(True)
        # Only delete the Qt objects once we know the thread actually stopped —
        # deleting a QThread that is still executing is undefined behavior.
        # If it never stopped, drop the Python references and let it leak
        # rather than risk a crash or another hang.
        if delete:
            if self._worker is not None:
                self._worker.deleteLater()
            if self._thread is not None:
                self._thread.deleteLater()
        self._worker = None
        self._thread = None

    def _on_phase_message(self, message: str) -> None:
        if self.sender() is not self._worker:
            return
        # Reset to indeterminate for phases with no known progress (extraction,
        # diarization) -- _on_segment_progress switches it to determinate once
        # transcription starts reporting real percentages.
        self.progress_bar.setRange(0, 0)
        if self._batch_queue is not None:
            message = f"{message} {self._batch_progress_text()}"
        self.status_label.setText(message)

    def _on_segment_progress(self, percent: int, seconds_done: float, total_seconds: float) -> None:
        if self.sender() is not self._worker:
            return
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(percent)
        text = (
            f"Transcribing... {percent}% "
            f"({_format_hms(seconds_done)} / {_format_hms(total_seconds)})"
        )
        if self._batch_queue is not None:
            text = f"{text} {self._batch_progress_text()}"
        self.status_label.setText(text)

    def _on_transcription_finished(self, segments) -> None:
        if self.sender() is not self._worker:
            return
        self.results_view.set_segments(segments)
        if self._batch_queue is not None:
            # No interactive speaker-rename in batch mode -- the whole
            # point is walking away while several videos process
            # unattended, not babysitting a rename prompt per video.
            self._export_current_batch_item(segments)
            self._set_export_enabled(bool(segments))
            return
        # Single transcription: save a Library sidecar so the transcript
        # can be searched, reopened and re-exported later. Best-effort --
        # a failed write must not take down the finish path.
        title = self._current_title or _fallback_name(self.video_path or "transcript")
        try:
            save_to_library(title, segments, source=self.video_path or "")
        except Exception:  # noqa: BLE001 - library is non-essential
            pass
        self.library_tab.refresh()
        self.status_label.setText(f"Done — {len(segments)} segments.")
        self._set_export_enabled(bool(segments))

    def _on_transcription_failed(self, message: str) -> None:
        if self.sender() is not self._worker:
            return
        if self._batch_queue is not None:
            # One bad link (private video, deleted, typo) shouldn't stop
            # the rest of the batch -- note it and keep going, same
            # philosophy as the channel watcher's per-video handling. The
            # reason lands in the end-of-batch summary, where Retry
            # remaining picks it back up.
            result = self._batch_queue[self._batch_index].get("_result")
            if result is not None:
                result["status"] = "failed"
                result["detail"] = message
            return
        self.status_label.setText("Failed.")
        note = self._autosave_note()
        QMessageBox.critical(self, "Transcription failed", f"{message}{note}")
        if self.results_view.segments():
            # Something was transcribed before the failure (e.g. the text
            # finished but diarization broke) -- worth keeping visible and
            # exportable, not just a mention in the message box above.
            self._set_export_enabled(True)
        else:
            # Nothing to show at all -- don't strand on an empty Studio
            # page whose only way out is a button simply labeled "New".
            self._show_intake()

    def _on_transcription_cancelled(self) -> None:
        if self.sender() is not self._worker:
            return
        if self._batch_queue is not None:
            done = sum(1 for r in self._batch_results if r["status"] == "done")
            total = len(self._batch_results)
            self.status_label.setText(f"Batch cancelled after {done}/{total} video(s).")
            results = self._batch_results
            output_dir = self._batch_output_dir
            self._batch_queue = None
            self._batch_index = 0
            self._batch_output_dir = None
            self._batch_results = []
            self._set_export_enabled(bool(self.results_view.segments()))
            # Videos that never ran stay "cancelled" in the results, so
            # the summary still shows what got done -- and Retry remaining
            # picks the batch back up from there instead of from scratch.
            if any(r["status"] in ("done", "skipped", "failed") for r in results):
                self._show_batch_summary(results, output_dir)
            return
        self.status_label.setText(f"Cancelled.{self._autosave_note()}")
        self._set_export_enabled(bool(self.results_view.segments()))

    def _autosave_note(self) -> str:
        if self._autosave_path is not None and self.results_view.segments():
            return f"\n\nWhatever was transcribed so far was auto-saved to:\n{self._autosave_path}"
        return ""

    def _set_export_enabled(self, enabled: bool) -> None:
        self.export_txt_button.setEnabled(enabled)
        self.export_srt_button.setEnabled(enabled)
        self.export_docx_button.setEnabled(enabled)

    # ------------------------------------------------------------------
    # Self-update from GitHub
    # ------------------------------------------------------------------
    def _is_busy(self) -> bool:
        """Anything running that an update + restart would kill."""
        if self._worker is not None or self._batch_queue is not None:
            return True
        if self.up_next_tab.is_busy():
            return True
        if self.this_week_tab.is_busy():
            return True
        return self._channel_dialog is not None and self._channel_dialog.is_busy()

    def _refresh_update_button(self) -> None:
        if self._update_thread is not None:
            return  # Check/update in progress -- its own handlers own the button.
        busy = self._is_busy()
        # While an update is staged, say so persistently -- this used to
        # reset to "Check for updates" the moment a check finished (or on
        # this method's own 1-second timer), so declining the restart
        # prompt just once hid the downloaded update until the owner
        # happened to check again by hand; closing Scribe normally never
        # installed it either. Checked here means it's also checked right
        # at startup, since this method already runs once in __init__.
        staged = updater.find_staged_update() if updater.is_frozen() else None
        if staged is not None:
            if staged.tag != self._last_seen_staged_tag:
                # Logged once per distinct staged version, not every tick
                # of this 1-second timer -- that would just spam the log
                # for as long as the update sits there.
                _logger.info("Update staged and ready: %s", staged.tag)
                self._last_seen_staged_tag = staged.tag
            self.update_button.setEnabled(not busy)
            self.update_button.setText("Restart to install update")
            self.update_button.setToolTip(
                "A transcription or channel check is running -- restart once it finishes to install."
                if busy else f"Version {staged.tag} is downloaded and ready. Click to restart and install it."
            )
            return
        self._last_seen_staged_tag = None  # next staged update (even the same tag) logs again
        self.update_button.setEnabled(not busy)
        self.update_button.setText("Check for updates")
        self.update_button.setToolTip(
            "Can't update while a transcription or channel check is running."
            if busy else (
                "Check GitHub for a newer release of Scribe."
                if updater.is_frozen() else "Check GitHub for a newer version of Scribe."
            )
        )

    def _run_update_worker(self, mode: str, release=None) -> None:
        worker = updater.UpdateWorker(mode, release)
        thread = QThread()
        worker.moveToThread(thread)
        self._update_worker, self._update_thread = worker, thread
        thread.started.connect(worker.run)
        worker.checked.connect(self._on_update_checked)
        worker.applied.connect(self._on_update_applied)
        worker.failed.connect(self._on_update_failed)
        worker.release_checked.connect(self._on_release_checked)
        worker.release_downloaded.connect(self._on_release_downloaded)
        worker.download_progress.connect(self._on_download_progress)
        # Every terminal signal quits the thread; download_progress is
        # not terminal (it fires many times), so it is not in this list.
        for signal in (worker.checked, worker.applied, worker.failed,
                       worker.release_checked, worker.release_downloaded):
            signal.connect(thread.quit)
        thread.finished.connect(self._cleanup_update_thread)
        self.update_button.setEnabled(False)
        self.update_button.setText({
            "check": "Checking...", "check_release": "Checking...",
            "apply": "Updating...", "download_release": "Downloading...",
        }.get(mode, "Working..."))
        thread.start()

    def _cleanup_update_thread(self) -> None:
        if self.sender() is not self._update_thread:
            return
        self._update_worker.deleteLater()
        self._update_thread.deleteLater()
        self._update_worker = None
        self._update_thread = None
        # The apply step starts only here, once the check's thread is fully
        # finished -- starting it any earlier let this cleanup run late and
        # tear down the brand-new apply thread instead (found in testing).
        if self._apply_after_check:
            self._apply_after_check = False
            self._run_update_worker("apply")
            return
        # Same dance as the git path above, for the frozen download step.
        if self._download_after_check:
            self._download_after_check = False
            release = self._pending_release
            self._pending_release = None
            if release is not None:
                self._run_update_worker("download_release", release)
                return
        self._refresh_update_button()

    def _on_update_button_clicked(self) -> None:
        # While an update is staged, the button offers to install it
        # directly rather than re-running a GitHub check for a release
        # already sitting on disk.
        if updater.is_frozen():
            staged = updater.find_staged_update()
            if staged is not None:
                if self._is_busy():
                    QMessageBox.information(
                        self, "Busy",
                        "A transcription or channel check is running -- restart once it finishes to install.",
                    )
                    return
                answer = QMessageBox.question(
                    self, "Update ready",
                    f"Version {staged.tag} is downloaded and ready. Restart now to install it?",
                )
                if answer == QMessageBox.StandardButton.Yes:
                    self._restart_to_install(staged.bat_path)
                return
        self._check_for_updates()

    def _check_for_updates(self) -> None:
        if self._is_busy() or self._update_thread is not None:
            return
        if updater.is_frozen():
            self._run_update_worker("check_release")
            return
        self._run_update_worker("check")

    def _on_update_checked(self, info) -> None:
        if not info.available:
            self.status_label.setText(f"Scribe is up to date ({info.current}).")
            return
        changes = "\n".join(f"  • {line}" for line in info.commits[:15])
        if len(info.commits) > 15:
            changes += f"\n  …and {len(info.commits) - 15} more"
        answer = QMessageBox.question(
            self, "Update available",
            f"{len(info.commits)} update(s) available ({info.current} → {info.latest}):\n\n"
            f"{changes}\n\nUpdate now? Scribe will restart afterwards.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        # Something may have been started while the dialog was open.
        if self._is_busy():
            QMessageBox.information(
                self, "Busy", "A transcription or channel check started -- update again once it finishes."
            )
            return
        # The check thread is still winding down at this moment; its
        # cleanup handler starts the apply step -- unless that cleanup
        # already ran while the question dialog was open.
        if self._update_thread is None:
            self._run_update_worker("apply")
        else:
            self._apply_after_check = True

    def _on_update_applied(self, reinstalled: bool) -> None:
        if self._is_busy():
            # Never kill running work. The code is already updated on disk;
            # it takes effect the next time Scribe is opened.
            self.status_label.setText("Updated -- the new version loads next time Scribe starts.")
            return
        self.status_label.setText(
            "Updated (new requirements installed) -- restarting..." if reinstalled
            else "Updated -- restarting..."
        )
        try:
            updater.restart()
        except OSError as exc:
            QMessageBox.warning(
                self, "Restart failed",
                f"Scribe updated but couldn't restart itself ({exc}). Close and reopen it to finish.",
            )
            return
        QTimer.singleShot(300, self.close)

    def _on_update_failed(self, message: str) -> None:
        self.status_label.setText("Update failed.")
        QMessageBox.warning(self, "Update failed", message)

    # Frozen-exe updates: download a release, stage it, restart to swap.
    def _on_release_checked(self, info) -> None:
        staged = updater.find_staged_update()
        if staged is not None:
            if staged.tag == info.latest and info.available:
                answer = QMessageBox.question(
                    self, "Update ready",
                    f"Version {info.latest} is already downloaded. Restart now to install it?",
                )
                if answer == QMessageBox.StandardButton.Yes:
                    self._restart_to_install(staged.bat_path)
                else:
                    self.status_label.setText("Update downloaded -- restart Scribe to install it.")
                return
            # A staged update for an older release -- superseded, drop it.
            updater.discard_staged_update()
        if not info.available:
            self.status_label.setText(f"Scribe is up to date ({info.current}).")
            return
        size_mb = info.size_bytes // (1024 * 1024) if info.size_bytes else 0
        answer = QMessageBox.question(
            self, "Update available",
            f"Version {info.latest} is available"
            + (f" ({size_mb} MB download)" if size_mb else "")
            + ".\n\nUpdate now? Scribe will download it, then restart to install.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if self._is_busy():
            QMessageBox.information(
                self, "Busy", "A transcription or channel check started -- update again once it finishes."
            )
            return
        # The check thread is still winding down; its cleanup handler
        # starts the download step -- unless that cleanup already ran
        # while the question dialog was open.
        if self._update_thread is None:
            self._run_update_worker("download_release", info)
        else:
            self._pending_release = info
            self._download_after_check = True

    def _on_download_progress(self, downloaded: int, total: int) -> None:
        if total:
            self.status_label.setText(
                f"Downloading update... {downloaded / (1024 * 1024):.0f} / {total / (1024 * 1024):.0f} MB"
            )
            self.update_button.setText(f"Downloading... {100 * downloaded // total}%")
        else:
            self.status_label.setText(f"Downloading update... {downloaded / (1024 * 1024):.0f} MB")

    def _on_release_downloaded(self, bat_path: str) -> None:
        answer = QMessageBox.question(
            self, "Update downloaded",
            "The update is downloaded and ready. Restart now to install it?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status_label.setText("Update downloaded -- restart Scribe to install it.")
            return
        self._restart_to_install(bat_path)

    def _restart_to_install(self, bat_path) -> None:
        """Launch the swap script and quit; it installs after we exit."""
        if self._is_busy():
            QMessageBox.information(
                self, "Busy",
                "A transcription or channel check is running -- restart once it finishes to install the update.",
            )
            return
        self.status_label.setText("Restarting to install the update...")
        try:
            updater.launch_update_script(Path(bat_path))
        except OSError as exc:
            QMessageBox.warning(
                self, "Restart failed",
                f"Scribe couldn't start the installer ({exc}). Close and reopen it, then check for updates again.",
            )
            return
        QTimer.singleShot(300, self.close)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def _default_export_path(self, suffix: str) -> str:
        # A URL source has no meaningful parent directory to default to,
        # and Path(url).stem produces garbage like "watch?v=xyz" -- not
        # the actual episode title. Use the real resolved title once
        # known, saving into Documents, matching what autosave already
        # does correctly for the same case.
        if self.video_path and is_url(self.video_path):
            stem = _slugify(self._current_title or _fallback_name(self.video_path))
            return str(Path.home() / "Documents" / f"{stem}{suffix}")
        stem = Path(self.video_path).stem if self.video_path else "transcript"
        return str(Path(self.video_path or ".").parent / f"{stem}{suffix}")

    def _export_txt(self) -> None:
        self._export(export_txt, "Text files (*.txt)", ".txt")

    def _export_srt(self) -> None:
        self._export(export_srt, "Subtitle files (*.srt)", ".srt")

    def _export_docx(self) -> None:
        self._export(export_docx, "Word documents (*.docx)", ".docx")

    def _export(self, export_fn, file_filter: str, suffix: str) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Export transcript", self._default_export_path(suffix), file_filter
        )
        if not path:
            return
        try:
            export_fn(self.results_view.segments(), path)
            self.status_label.setText(f"Exported to {path}")
        except Exception as exc:  # noqa: BLE001 - show any export failure to the user
            QMessageBox.critical(self, "Export failed", str(exc))
