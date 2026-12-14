"""Podcasts tab for Scribe Studio: subscribe to podcast RSS feeds,
browse episodes, preview audio, and queue episodes for transcription.

Threading follows the repo's rules (see CLAUDE.md and
BatchSetupDialog.closeEvent): signal handlers are real bound methods
with a ``self.sender() is self._worker`` identity guard, and a stuck
thread is never waited on or disconnected -- stop is terminate()
only. The hydration worker is metadata-only and short-lived, so
terminate() is acceptable here exactly as in BatchSetupDialog.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from PySide6.QtCore import QObject, QSettings, Qt, QThread, QUrl, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

    _MULTIMEDIA = True
except ImportError:  # QtMultimedia not installed: no audio preview.
    _MULTIMEDIA = False

from core.podcasts import Episode, PodcastFeed, fetch_many, parse_podcast_import_file

logger = logging.getLogger(__name__)

_SETTINGS_KEY = "podcast_feeds"
_ALL_EPISODES = "__all__"


def _format_duration(seconds) -> str:
    """Seconds -> "H:MM:SS" (or "M:SS" under an hour), "" when unknown."""
    if seconds is None or seconds < 0:
        return ""
    total = int(seconds)
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:d}:{secs:02d}"


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _pub_date_key(episode: Episode) -> float:
    """Sortable epoch seconds for an episode's pub_date.

    Undated episodes sort last (``-inf``); naive datetimes are read
    as UTC so aware/naive dates never raise on comparison.

    Computed as ``(dt - epoch).total_seconds()`` rather than
    ``dt.timestamp()`` -- the docs for ``timestamp()`` note this is what
    it's equivalent to for an aware datetime, but ``timestamp()`` itself
    goes through the platform C library, which on Windows raises OSError
    for any pre-1970 date (old-time-radio archive feeds hit this). Plain
    timedelta subtraction is pure arithmetic -- no platform call, no
    pre-1970 limitation, same result for every date that already worked.
    """
    if episode.pub_date is None:
        return float("-inf")
    dt = episode.pub_date
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - _EPOCH).total_seconds()


def _newest_first(episodes: list[Episode]) -> list[Episode]:
    """Episodes newest first by pub_date; undated last, in feed order."""
    return sorted(episodes, key=_pub_date_key, reverse=True)


def _make_queue_item(episode: Episode, show_title: str) -> dict:
    """One queue-item dict in the shared contract shape (see the queue
    section on the Transcribe tab's Intake page, ui/up_next_tab.py)."""
    return {
        "id": uuid.uuid4().hex,
        "source_type": "episode",
        "title": episode.title,
        "subtitle": show_title,
        "audio_url_or_path": episode.audio_url,
        "duration_seconds": float(episode.duration_seconds)
        if episode.duration_seconds is not None
        else None,
        "language": None,
        "diarize": False,
        "status": "queued",
        "transcript_path": None,
        "error": "",
    }


class FeedHydrationWorker(QObject):
    """Fetch RSS feeds on a background thread (network, blocking).

    Emits one result per feed URL, then finished().
    """

    feed_loaded = Signal(str, object)  # feed_url, PodcastFeed
    feed_failed = Signal(str, str)  # feed_url, error message
    finished = Signal()

    def __init__(self, feed_urls: list[str], parent=None, force: bool = False):
        super().__init__(parent)
        self._feed_urls = list(feed_urls)
        self._force = force

    def run(self) -> None:
        # Several feeds at once, through the shared feed cache (see
        # core/podcasts.py). Signals are emitted from this worker's own
        # thread, one per feed, as each finishes.
        try:
            for feed_url, feed, error in fetch_many(self._feed_urls, force=self._force):
                if error is not None:
                    self.feed_failed.emit(feed_url, error)
                else:
                    self.feed_loaded.emit(feed_url, feed)
        finally:
            self.finished.emit()


class PodcastsTab(QWidget):
    queue_requested = Signal(list)  # list of queue-item dicts, for the Transcribe tab's queue section

    def __init__(self, parent=None):
        super().__init__(parent)
        self._settings = QSettings("TranscriberGUI", "TranscriberGUI")
        self._feed_urls: list[str] = self._load_stored_feeds()
        self._feeds: dict[str, PodcastFeed] = {}  # feed_url -> loaded feed
        # A feed added this session that has never yet loaded successfully.
        # Not persisted to QSettings until its first load succeeds -- a bad
        # URL used to be saved immediately and then fail on every future
        # launch until removed by hand.
        self._unconfirmed_feeds: set[str] = set()
        # Last known error per feed_url, so a failed/never-tried feed can
        # show *why* instead of "Loading feed..." forever with no retry.
        self._feed_errors: dict[str, str] = {}
        self._retry_feed_url: Optional[str] = None  # which feed Retry acts on
        self._hydration_started: Optional[float] = None  # time.monotonic(), for logging
        self._worker: Optional[FeedHydrationWorker] = None
        self._thread: Optional[QThread] = None
        # A hydration is running: _refresh_show_list() is deferred until
        # it finishes, so refreshing 20 feeds rebuilds the show/episode
        # lists once at the end instead of once per feed (the OPML-freeze
        # shape -- see _start_hydration). _show_refresh_needed records
        # whether anything actually changed while deferred.
        self._defer_show_refresh = False
        self._show_refresh_needed = False
        # "Check for new episodes" state: a snapshot of each loaded
        # feed's episode audio URLs taken when the button is pressed,
        # diffed as feeds reload. Feeds that never loaded before have no
        # baseline and are not counted as new (first load, not a refresh).
        self._check_all_active = False
        self._check_all_snapshot: dict[str, set[str]] = {}
        self._check_all_new: dict[str, int] = {}
        self._check_all_failed: list[str] = []
        self._current_episodes: list[Episode] = []
        self._current_show_title: str = ""
        self._episode_show_titles: dict[int, str] = {}
        self._preview_player = None
        self._preview_output = None
        self._preview_url: str = ""

        self._build_ui()
        self._refresh_show_list()
        if self._feed_urls:
            self._start_hydration(self._feed_urls)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # Top bar: import file + add RSS URL.
        top_bar = QHBoxLayout()
        self._import_button = QPushButton("Import File...")
        self._import_button.clicked.connect(self._on_import_file_clicked)
        top_bar.addWidget(self._import_button)
        self._rss_input = QLineEdit()
        self._rss_input.setPlaceholderText("Paste an RSS feed URL...")
        self._rss_input.returnPressed.connect(self._on_add_rss_clicked)
        top_bar.addWidget(self._rss_input, 1)
        self._add_rss_button = QPushButton("Add RSS URL")
        self._add_rss_button.clicked.connect(self._on_add_rss_clicked)
        top_bar.addWidget(self._add_rss_button)
        self._check_button = QPushButton("Check for new episodes")
        self._check_button.setToolTip(
            "Reload all subscribed feeds and report which shows have new episodes."
        )
        self._check_button.clicked.connect(self._on_check_all_clicked)
        top_bar.addWidget(self._check_button)
        layout.addLayout(top_bar)

        # Body: shows on the left, episode detail on the right.
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._show_list = QListWidget()
        self._show_list.currentRowChanged.connect(self._on_show_selected)
        splitter.addWidget(self._show_list)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        self._show_title_label = QLabel("")
        font = self._show_title_label.font()
        font.setBold(True)
        font.setPointSize(font.pointSize() + 2)
        self._show_title_label.setFont(font)
        detail_layout.addWidget(self._show_title_label)
        self._show_info_label = QLabel("")
        self._show_info_label.setWordWrap(True)
        detail_layout.addWidget(self._show_info_label)
        self._retry_button = QPushButton("Retry")
        self._retry_button.setVisible(False)
        self._retry_button.clicked.connect(self._on_retry_feed_clicked)
        detail_layout.addWidget(self._retry_button)
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search episodes...")
        self._search_input.textChanged.connect(self._on_search_changed)
        detail_layout.addWidget(self._search_input)
        self._episode_list = QListWidget()
        self._episode_list.currentItemChanged.connect(self._on_episode_selected)
        detail_layout.addWidget(self._episode_list, 1)

        episode_buttons = QHBoxLayout()
        self._preview_button = QPushButton("Preview")
        self._preview_button.clicked.connect(self._on_preview_clicked)
        if not _MULTIMEDIA:
            self._preview_button.setEnabled(False)
            self._preview_button.setToolTip("Audio preview needs QtMultimedia.")
        episode_buttons.addWidget(self._preview_button)
        self._queue_button = QPushButton("+ Queue")
        self._queue_button.clicked.connect(self._on_queue_selected_clicked)
        episode_buttons.addWidget(self._queue_button)
        self._queue_latest_button = QPushButton("Queue Latest 3")
        self._queue_latest_button.clicked.connect(self._on_queue_latest_clicked)
        episode_buttons.addWidget(self._queue_latest_button)
        episode_buttons.addStretch(1)
        detail_layout.addLayout(episode_buttons)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        # Bottom bar: remove feed + status.
        bottom_bar = QHBoxLayout()
        self._remove_feed_button = QPushButton("Remove feed")
        self._remove_feed_button.clicked.connect(self._on_remove_feed_clicked)
        bottom_bar.addWidget(self._remove_feed_button)
        self._status_label = QLabel("")
        bottom_bar.addWidget(self._status_label, 1)
        layout.addLayout(bottom_bar)

    # ------------------------------------------------------------------
    # Subscriptions (QSettings)
    # ------------------------------------------------------------------
    def _load_stored_feeds(self) -> list[str]:
        value = self._settings.value(_SETTINGS_KEY, [])
        if isinstance(value, str):
            return [value] if value else []
        if isinstance(value, (list, tuple)):
            return [str(url) for url in value if url]
        return []

    def _save_stored_feeds(self) -> None:
        self._settings.setValue(_SETTINGS_KEY, self._feed_urls)

    def _subscribe(self, feed_url: str, hydrate: bool = True) -> bool:
        """Add a feed URL if new. Returns True if it was added.

        Not saved to QSettings yet -- _on_feed_loaded persists it on its
        first successful load. A URL that never loads even once is never
        written at all, so a typo doesn't fail on every future launch
        until removed by hand.
        """
        feed_url = feed_url.strip()
        if not feed_url or feed_url in self._feed_urls:
            return False
        self._feed_urls.append(feed_url)
        self._unconfirmed_feeds.add(feed_url)
        self._refresh_show_list()
        if hydrate:
            self._start_hydration([feed_url])
        return True

    def _unsubscribe(self, feed_url: str) -> None:
        if feed_url in self._feed_urls:
            self._feed_urls.remove(feed_url)
        self._feeds.pop(feed_url, None)
        self._unconfirmed_feeds.discard(feed_url)
        self._feed_errors.pop(feed_url, None)
        self._save_stored_feeds()
        self._refresh_show_list()

    # ------------------------------------------------------------------
    # Top bar actions
    # ------------------------------------------------------------------
    def _on_import_file_clicked(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import podcast feeds",
            "",
            "Podcast imports (*.opml *.xml *.json *.txt *.csv)",
        )
        if not path:
            return
        try:
            urls = parse_podcast_import_file(path)
        except (OSError, ValueError) as exc:
            self._set_status(f"Could not import file: {exc}")
            return
        added_urls = [url for url in urls if self._subscribe(url, hydrate=False)]
        if added_urls:
            self._start_hydration(added_urls)
            added = len(added_urls)
            self._set_status(f"Imported {added} feed{'s' if added != 1 else ''}")
        elif urls:
            self._set_status("All feeds in that file are already subscribed")
        else:
            self._set_status("No feed URLs found in that file")

    def _on_add_rss_clicked(self) -> None:
        url = self._rss_input.text().strip()
        lowered = url.lower()
        if not lowered.startswith(("http://", "https://")):
            self._set_status("Enter an http(s) RSS feed URL")
            return
        if self._subscribe(url):
            self._rss_input.clear()
            self._set_status(f"Subscribed to {url}")
        else:
            self._set_status("Already subscribed to that feed")

    def _update_check_button(self) -> None:
        # Disabled while any hydration runs -- _start_hydration refuses
        # a second one while the first is still going, so a press then
        # would silently do nothing.
        busy = self._thread is not None and self._thread.isRunning()
        self._check_button.setEnabled(not busy)

    def _on_check_all_clicked(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        if not self._feed_urls:
            self._set_status("No feeds subscribed yet")
            return
        # Baseline first: episode audio URLs are the stable identity
        # (guid falls back to the audio URL in core/podcasts.py, so the
        # audio URL alone is the safest single key).
        self._check_all_snapshot = {
            url: {ep.audio_url for ep in feed.episodes if ep.audio_url}
            for url, feed in self._feeds.items()
        }
        self._check_all_new = {}
        self._check_all_failed = []
        self._check_all_active = True
        self._set_status("Checking all feeds for new episodes...")
        # force: skip the in-memory copy so new episodes are seen; the
        # conditional request still keeps unchanged feeds cheap.
        self._start_hydration(list(self._feed_urls), force=True)

    def _on_remove_feed_clicked(self) -> None:
        item = self._show_list.currentItem()
        if item is None:
            return
        feed_url = item.data(Qt.ItemDataRole.UserRole)
        if not feed_url or feed_url == _ALL_EPISODES:
            return
        self._unsubscribe(feed_url)
        self._set_status("Feed removed")

    # ------------------------------------------------------------------
    # Show / episode lists
    # ------------------------------------------------------------------
    def _refresh_show_list(self) -> None:
        selected = None
        current = self._show_list.currentItem()
        if current is not None:
            selected = current.data(Qt.ItemDataRole.UserRole)
        self._show_list.clear()
        all_item = QListWidgetItem("All Episodes")
        all_item.setData(Qt.ItemDataRole.UserRole, _ALL_EPISODES)
        self._show_list.addItem(all_item)
        for feed_url in self._feed_urls:
            feed = self._feeds.get(feed_url)
            title = feed.title if feed and feed.title else feed_url
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole, feed_url)
            self._show_list.addItem(item)
        if selected is not None:
            for row in range(self._show_list.count()):
                if self._show_list.item(row).data(Qt.ItemDataRole.UserRole) == selected:
                    self._show_list.setCurrentRow(row)
                    break
            else:
                self._show_list.setCurrentRow(0)
        elif self._show_list.count():
            self._show_list.setCurrentRow(0)

    def _on_show_selected(self, row: int) -> None:
        if row < 0:
            return
        item = self._show_list.item(row)
        feed_url = item.data(Qt.ItemDataRole.UserRole)
        self._stop_preview()
        if feed_url == _ALL_EPISODES:
            self._show_title_label.setText("All Episodes")
            self._show_info_label.setText("")
            episodes: list[Episode] = []
            # Built in the same pass that already has each episode's own
            # feed in hand -- O(episodes) total. The previous version
            # looked up each episode's show with a full linear scan over
            # every feed's episode list (_feed_url_for_episode), making
            # this O(episodes^2); with dozens of feeds that is the freeze
            # the owner hit importing a large OPML, since this whole
            # rebuild re-runs on every single feed that finishes loading.
            episode_show_titles: dict[int, str] = {}
            for url in self._feed_urls:
                feed = self._feeds.get(url)
                if feed is None:
                    continue
                show_title = feed.title or url
                for ep in feed.episodes:
                    episode_show_titles[id(ep)] = show_title
                episodes.extend(feed.episodes)
            self._current_show_title = ""
            self._current_episodes = _newest_first(episodes)
            self._episode_show_titles = episode_show_titles
            self._queue_latest_button.setEnabled(False)
            self._remove_feed_button.setEnabled(False)
            self._retry_button.setVisible(False)
            self._retry_feed_url = None
        else:
            feed = self._feeds.get(feed_url)
            if feed is None:
                self._show_title_label.setText(feed_url)
                error = self._feed_errors.get(feed_url)
                if error:
                    # Used to say "Loading feed..." forever, even for a
                    # feed that failed (or was never attempted) -- no
                    # error shown, no way to try again short of removing
                    # and re-adding it.
                    self._show_info_label.setText(f"Could not load this feed:\n{error}")
                else:
                    self._show_info_label.setText("Loading feed...")
                self._current_episodes = []
                self._current_show_title = ""
                self._retry_button.setVisible(bool(error))
                self._retry_feed_url = feed_url
            else:
                self._show_title_label.setText(feed.title or feed_url)
                info = feed.author or ""
                if feed.description:
                    info = f"{info}\n{feed.description}" if info else feed.description
                self._show_info_label.setText(info)
                self._current_episodes = list(feed.episodes)
                self._current_show_title = feed.title or feed_url
                self._retry_button.setVisible(False)
                self._retry_feed_url = None
            self._episode_show_titles = {}
            self._queue_latest_button.setEnabled(feed is not None)
            self._remove_feed_button.setEnabled(True)
        self._render_episodes()

    def _on_retry_feed_clicked(self) -> None:
        if self._retry_feed_url:
            self._start_hydration([self._retry_feed_url], force=True)

    def _on_search_changed(self, _text: str) -> None:
        self._render_episodes()

    # Second line of defense against a huge OPML: even with the lookup
    # above fixed, creating thousands of QListWidgetItems is itself slow.
    # Cap what actually renders; search still narrows down to any episode.
    _MAX_RENDERED_EPISODES = 500

    def _render_episodes(self) -> None:
        query = self._search_input.text().strip().lower()
        self._episode_list.clear()
        shown = 0
        matching = 0
        for episode in self._current_episodes:
            if query and query not in episode.title.lower():
                continue
            matching += 1
            if shown >= self._MAX_RENDERED_EPISODES:
                continue
            duration = _format_duration(episode.duration_seconds)
            text = f"{episode.title} — {duration}" if duration else episode.title
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, episode)
            self._episode_list.addItem(item)
            shown += 1
        if matching > shown:
            self._set_status(
                f"Showing the newest {shown} of {matching} episodes — "
                "search narrows this down."
            )

    def _on_episode_selected(self, _current, _previous) -> None:
        # A new selection stops any playing preview.
        self._stop_preview()

    # ------------------------------------------------------------------
    # Queueing
    # ------------------------------------------------------------------
    def _selected_episode(self) -> Optional[Episode]:
        item = self._episode_list.currentItem()
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _on_queue_selected_clicked(self) -> None:
        episode = self._selected_episode()
        if episode is None:
            self._set_status("Select an episode first")
            return
        show_title = self._current_show_title or self._episode_show_titles.get(
            id(episode), ""
        )
        self.queue_requested.emit([_make_queue_item(episode, show_title)])
        self._set_status(f"Queued: {episode.title}")

    def _on_queue_latest_clicked(self) -> None:
        if not self._current_episodes:
            self._set_status("No episodes in this show yet")
            return
        latest = _newest_first(self._current_episodes)[:3]
        items = [_make_queue_item(ep, self._current_show_title) for ep in latest]
        self.queue_requested.emit(items)
        self._set_status(f"Queued the latest {len(items)} episode(s)")

    # ------------------------------------------------------------------
    # Audio preview
    # ------------------------------------------------------------------
    def _on_preview_clicked(self) -> None:
        if not _MULTIMEDIA:
            return
        if self._preview_player is not None:
            self._stop_preview()
            return
        episode = self._selected_episode()
        if episode is None or not episode.audio_url:
            self._set_status("Select an episode with audio first")
            return
        self._preview_output = QAudioOutput()
        self._preview_player = QMediaPlayer()
        self._preview_player.setAudioOutput(self._preview_output)
        self._preview_player.errorOccurred.connect(self._on_preview_error)
        self._preview_player.setSource(QUrl(episode.audio_url))
        self._preview_url = episode.audio_url
        self._preview_player.play()
        self._preview_button.setText("Stop preview")

    def _on_preview_error(self, _error, error_string: str) -> None:
        self._set_status(f"Preview failed: {error_string}")
        self._stop_preview()

    def _stop_preview(self) -> None:
        if self._preview_player is not None:
            self._preview_player.stop()
            self._preview_player = None
            self._preview_output = None
        self._preview_url = ""
        if hasattr(self, "_preview_button"):
            self._preview_button.setText("Preview")

    def hideEvent(self, event) -> None:
        self._stop_preview()
        super().hideEvent(event)

    # ------------------------------------------------------------------
    # Feed hydration (background thread)
    # ------------------------------------------------------------------
    def _start_hydration(self, feed_urls: list[str], force: bool = False) -> None:
        if self._thread is not None and self._thread.isRunning():
            # Never run two hydrations at once; the pending URLs will
            # be picked up by the next init/add once this one finishes.
            logger.info("Hydration already running; %d feed(s) queued for next time", len(feed_urls))
            return
        if not feed_urls:
            return
        logger.info("Hydration starting: %d feed(s)", len(feed_urls))
        # From here on, per-feed loads only record their results -- the
        # show/episode lists rebuild once when the hydration finishes
        # (see _on_hydration_thread_finished), not once per feed.
        self._defer_show_refresh = True
        self._show_refresh_needed = False
        self._hydration_started = time.monotonic()
        self._worker = FeedHydrationWorker(feed_urls, force=force)
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.feed_loaded.connect(self._on_feed_loaded)
        self._worker.feed_failed.connect(self._on_feed_failed)
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._on_hydration_thread_finished)
        self._thread.start()
        self._update_check_button()

    def _on_feed_loaded(self, feed_url: str, feed: object) -> None:
        if self.sender() is not self._worker:
            return
        if not isinstance(feed, PodcastFeed):
            return
        self._feeds[feed_url] = feed
        self._feed_errors.pop(feed_url, None)
        if feed_url in self._unconfirmed_feeds:
            # First successful load confirms a brand-new subscription --
            # only now is it worth persisting.
            self._unconfirmed_feeds.discard(feed_url)
            self._save_stored_feeds()
            logger.info("New subscription confirmed and saved: %s", feed_url)
        if self._check_all_active:
            # Diff against the snapshot taken when the button was
            # pressed. A feed with no baseline (never loaded before)
            # is a first load, not a refresh -- not counted as new.
            before = self._check_all_snapshot.get(feed_url)
            if before is not None:
                now = {ep.audio_url for ep in feed.episodes if ep.audio_url}
                new = now - before
                if new:
                    self._check_all_new[feed.title or feed_url] = len(new)
        if self._defer_show_refresh:
            self._show_refresh_needed = True
            return
        self._refresh_show_list()
        self._set_status(f"Loaded: {feed.title or feed_url}")

    def _on_feed_failed(self, feed_url: str, error: str) -> None:
        if self.sender() is not self._worker:
            return
        self._feed_errors[feed_url] = error
        if self._check_all_active:
            self._check_all_failed.append(feed_url)
        if feed_url in self._unconfirmed_feeds:
            # Never loaded even once -- don't keep a dead subscription
            # around, and since it was never saved, nothing to clean up
            # in QSettings either.
            self._unconfirmed_feeds.discard(feed_url)
            if feed_url in self._feed_urls:
                self._feed_urls.remove(feed_url)
            self._feeds.pop(feed_url, None)
            self._set_status(f"Could not subscribe to {feed_url}: {error}")
            logger.info("New subscription dropped (never loaded): %s", feed_url)
        else:
            # An existing, previously-working subscription just failed to
            # refresh -- it stays subscribed; it may load next time, or
            # via the Retry button shown for it now.
            self._set_status(f"Could not load {feed_url}: {error}")
        if self._defer_show_refresh:
            self._show_refresh_needed = True
            return
        self._refresh_show_list()

    def _on_hydration_thread_finished(self) -> None:
        if self.sender() is not self._thread:
            return
        if self._hydration_started is not None:
            # The single most useful line for a repeat of the OPML freeze:
            # if this number is ever large again, it's a performance
            # problem, not a mystery -- no need to read the UI code first.
            logger.info("Hydration finished in %.1fs", time.monotonic() - self._hydration_started)
            self._hydration_started = None
        # One rebuild for the whole hydration, not one per feed (see
        # _start_hydration) -- and the check-all summary, computed
        # BEFORE the worker/thread references below are cleared.
        self._defer_show_refresh = False
        if self._show_refresh_needed:
            self._show_refresh_needed = False
            self._refresh_show_list()
        if self._check_all_active:
            self._check_all_active = False
            self._set_status(self._check_all_summary())
        if self._thread is not None:
            self._thread.deleteLater()
        if self._worker is not None:
            self._worker.deleteLater()
        self._worker = None
        self._thread = None
        self._update_check_button()

    def _check_all_summary(self) -> str:
        """One line for a finished 'Check for new episodes' run: which
        shows gained episodes, and how many feeds failed to load."""
        total_new = sum(self._check_all_new.values())
        if total_new:
            parts = [f"{n} new in {title}" for title, n in self._check_all_new.items()]
            summary = f"{total_new} new episode{'s' if total_new != 1 else ''}: " + ", ".join(parts)
        else:
            summary = "No new episodes"
        failed = len(self._check_all_failed)
        if failed:
            summary += f" ({failed} feed{'s' if failed != 1 else ''} failed to load)"
        return summary

    def stop_background_work(self) -> None:
        self._stop_preview()
        # A terminated thread never fires its finished signal, so clear
        # the deferral here or the show list would never rebuild again.
        self._defer_show_refresh = False
        self._check_all_active = False
        if self._thread is not None and self._thread.isRunning():
            # Metadata-only, short-lived worker: terminate() with no
            # wait()/disconnect(), exactly as BatchSetupDialog does.
            self._thread.terminate()

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def _set_status(self, message: str) -> None:
        self._status_label.setText(message)
