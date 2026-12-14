"""Background worker that transcribes a queue of items one at a time.

Mirrors ChannelCheckWorker's cooperative-cancellation design (see
core/channel_processor.py): the worker only ever emits signals, never
touches widgets, and stops at checkpoints when request_cancel() is
called. One bad item fails on its own and the queue carries on; only a
user cancel stops the whole queue.

Partial-transcript safety net (added 2026-11-30): unlike the single-video
flow in ui/main_window.py, which autosaves after every segment, this
worker used to write nothing to disk until an item's transcription
finished completely -- a crash, force-quit, or power loss partway
through a long item (exactly the scenario an unattended overnight queue
run exists for) lost everything transcribed for that item, not just the
one in flight. _process_one now writes the whole-so-far transcript to a
sibling "<stem>.partial.txt" after every segment (see on_segment below),
deleted once the real export succeeds, left behind as a recoverable
breadcrumb otherwise.
"""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QThread, Signal

from core.captions import fetch_captions
from core.engine import (
    FALLBACK_MODEL_SIZE,
    USE_YOUTUBE_CAPTIONS,
    TranscriptionCancelled,
    download_audio,
    extract_audio,
    is_url,
    transcribe_audio,
)
from core.library import AUTOSAVE_BASE
from exporters import export_docx, export_srt, export_txt

logger = logging.getLogger(__name__)

_FORMAT_EXPORTERS = {
    ".txt": export_txt,
    ".srt": export_srt,
    ".docx": export_docx,
}


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    n = 2
    while candidate.exists():
        candidate = directory / f"{stem} ({n}){suffix}"
        n += 1
    return candidate


def _slugify(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return slug[:80] or "transcript"


# Downloaded-audio cache (approved follow-up #7, added 2026-11-30):
# URL audio used to live in a TemporaryDirectory that was deleted when
# the item finished or failed, so retrying a failed 3-hour podcast
# re-downloaded all 3 hours. It now lives in a persistent cache dir
# under the autosave base, next to the Library and the queue file.
# yt-dlp skips a file that already exists (verified: a second
# extract_info into the same dir reports "has already been downloaded"
# and leaves the file's mtime untouched), so a retry reuses the cached
# download with no extra code -- no extract_info guard needed.
AUDIO_CACHE_DIR_NAME = "audio-cache"
# Cache policy (chosen: age-based, not size-based -- a fixed 30 days is
# predictable for the owner and needs no disk-size bookkeeping): files
# older than this are deleted when a queue starts. A dozen 3-hour
# podcast audios is several GB, so skipping a policy was not an option.
AUDIO_CACHE_MAX_AGE_DAYS = 30
# Weekly flow: minimum gap between two YouTube caption pulls.
YOUTUBE_PULL_GAP_SECONDS = 4


def _audio_cache_dir() -> Path:
    return AUTOSAVE_BASE / AUDIO_CACHE_DIR_NAME


def _prune_audio_cache(cache_dir: Path) -> None:
    """Delete cached audio older than AUDIO_CACHE_MAX_AGE_DAYS.

    Runs once when a queue starts. Never raises -- a cache problem must
    never stop a queue from running."""
    cutoff = time.time() - AUDIO_CACHE_MAX_AGE_DAYS * 86400
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        removed = 0
        for path in cache_dir.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        if removed:
            logger.info("Audio cache: removed %d file(s) older than %d days", removed, AUDIO_CACHE_MAX_AGE_DAYS)
    except OSError:
        pass


class QueueWorker(QObject):
    log = Signal(str)
    item_started = Signal(str)  # item id
    item_progress = Signal(str, str)  # item id, message
    item_finished = Signal(str, str, object)  # item id, transcript_path (first saved file), segments list
    item_failed = Signal(str, str)  # item id, error message
    item_skipped = Signal(str)  # item id
    finished = Signal()  # whole queue done (all items terminal)
    cancelled = Signal()
    paused = Signal()  # worker reached a pause point between items
    item_method = Signal(str, str)  # item id, "youtube" or "audio" (weekly flow)

    def __init__(
        self,
        items,
        output_dir,
        model_size: str = "base",
        language: Optional[str] = None,
        diarize: bool = False,
        hf_token: Optional[str] = None,
        formats=None,
    ):
        super().__init__()
        # Work on copies; never mutate the caller's dicts in place.
        self.items = [dict(item) for item in items]
        self.output_dir = Path(output_dir)
        self.model_size = model_size
        self.language = language
        self.diarize = diarize
        self.hf_token = hf_token
        self.formats = list(formats) if formats else [".txt"]
        self._cancel_requested = False
        self._pause_requested = False
        # Set by _process_one once the item currently running starts
        # transcribing, so run()'s except block can mention a surviving
        # partial transcript in the failure message. Only ever touched
        # from this worker's own thread -- no locking needed.
        self._current_partial_path: Optional[Path] = None
        self._last_youtube_pull = -1e9

    def request_cancel(self) -> None:
        self._cancel_requested = True

    def request_pause(self) -> None:
        """Ask the queue to pause at the next item boundary.

        Takes effect BETWEEN items only -- the item now transcribing is
        a blocking call and cannot pause mid-item. The wait loop below
        keeps checking _cancel_requested, so Stop still works while
        paused. Never reuse request_cancel() for pause: cancel ends the
        queue, pause just waits."""
        self._pause_requested = True

    def request_resume(self) -> None:
        self._pause_requested = False

    def _check_cancelled(self) -> None:
        if self._cancel_requested:
            raise TranscriptionCancelled()

    def run(self) -> None:
        logger.info("Queue starting: %d item(s), model=%s, diarize=%s", len(self.items), self.model_size, self.diarize)
        _prune_audio_cache(_audio_cache_dir())
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            for item in self.items:
                if item.get("status") != "queued":
                    continue
                self._check_cancelled()
                if self._pause_requested:
                    self.paused.emit()
                    logger.info("Queue paused")
                    while self._pause_requested and not self._cancel_requested:
                        QThread.msleep(200)
                    logger.info("Queue resumed")
                    # Stop pressed while paused must end the queue, not
                    # start the next item.
                    self._check_cancelled()
                item_id = item["id"]
                self.item_started.emit(item_id)
                item["status"] = "running"
                self._current_partial_path = None
                self.log.emit(f"Processing: {item.get('title') or item_id}")
                try:
                    result = self._process_one(item)
                    if result is None:
                        # Skip-existing: item_skipped already emitted.
                        continue
                    transcript_path, segments = result
                    item["status"] = "done"
                    item["transcript_path"] = transcript_path
                    item["error"] = ""
                    self.item_finished.emit(item_id, transcript_path, segments)
                except TranscriptionCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad item must not stop the queue
                    logger.exception("Failed processing queue item %s", item_id)
                    error_message = str(exc)
                    partial = self._current_partial_path
                    if partial is not None and partial.exists():
                        error_message = f"{error_message} (partial transcript saved: {partial})"
                        logger.info(
                            "Queue item %s failed but a partial transcript survives: %s", item_id, partial
                        )
                    item["status"] = "failed"
                    item["error"] = error_message
                    self.item_failed.emit(item_id, error_message)
            self.log.emit("Queue complete.")
            self.finished.emit()
        except TranscriptionCancelled:
            logger.info("Queue cancelled by user")
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001 - never crash the thread silently
            logger.exception("Queue failed")
            self.log.emit(f"Queue failed: {exc}")
            self.finished.emit()

    def _process_one(self, item: dict) -> Optional[tuple[str, list]]:
        """Transcribes one item and saves it. Returns (transcript_path,
        segments), or None when the item was skipped (already transcribed)."""
        item_id = item["id"]
        title = item.get("title") or "transcript"
        stem = _slugify(title)

        # Skip-existing: every chosen format already on disk means there
        # is nothing to do for this item -- do NOT re-transcribe.
        if all((self.output_dir / f"{stem}{ext}").exists() for ext in self.formats):
            self.log.emit(f"  Already transcribed, skipping: {title}")
            item["status"] = "skipped"
            item["transcript_path"] = str(self.output_dir / f"{stem}{self.formats[0]}")
            self.item_skipped.emit(item_id)
            return None

        source = item.get("audio_url_or_path") or ""
        source_type = item.get("source_type") or ("url" if is_url(source) else "file")
        effective_language = item.get("language") if item.get("language") is not None else self.language
        effective_diarize = item.get("diarize") if item.get("diarize") is not None else self.diarize

        def progress(message: str) -> None:
            self.item_progress.emit(item_id, message)

        # See the module docstring: this is the crash-resilience net for
        # a long transcription. partial_segments accumulates as segments
        # arrive; on_segment rewrites the whole file each time, same
        # trade-off MainWindow._on_segment_ready already makes for the
        # single-video flow ("transcripts are small enough that this
        # stays cheap"). Harmless to set up even on an item that ends up
        # using captions instead (on_segment is simply never called, and
        # _cleanup_partial's unlink(missing_ok=True) no-ops).
        partial_path = self.output_dir / f"{stem}.partial.txt"
        self._current_partial_path = partial_path
        partial_segments: list = []

        def on_segment(segment) -> None:
            partial_segments.append(segment)
            try:
                export_txt(partial_segments, str(partial_path))
            except OSError:
                pass

        segments = None
        effective_model_size = self.model_size

        # Weekly flow (core/weekly.py): a podcast episode matched to a
        # YouTube video carries "youtube_url". Pull that video's
        # transcript first; on a miss, transcribe the RSS audio. Items
        # without the key behave exactly as before.
        youtube_url = item.get("youtube_url") or ""
        weekly_item = "youtube_url" in item
        if youtube_url and not effective_diarize:
            # Space YouTube pulls a few seconds apart -- a burst of caption
            # downloads is what draws HTTP 429 (too many requests).
            wait = YOUTUBE_PULL_GAP_SECONDS - (time.monotonic() - self._last_youtube_pull)
            if wait > 0:
                QThread.msleep(int(wait * 1000))
            self._last_youtube_pull = time.monotonic()
            progress("Getting the YouTube transcript...")
            caption_segments = fetch_captions(youtube_url, language=effective_language, retry_on_rate_limit=True)
            self._check_cancelled()
            if caption_segments:
                segments = caption_segments
                item["method"] = "youtube"
                self.item_method.emit(item_id, "youtube")
                progress("Done (YouTube transcript).")
            else:
                progress("No YouTube transcript -- transcribing the audio instead.")
        if weekly_item:
            if segments is None:
                item["method"] = "audio"
                self.item_method.emit(item_id, "audio")
                if self.model_size == USE_YOUTUBE_CAPTIONS:
                    effective_model_size = FALLBACK_MODEL_SIZE
        elif (
            self.model_size == USE_YOUTUBE_CAPTIONS
            and source_type in ("url", "episode")
            and is_url(source)
            and not effective_diarize
        ):
            progress("Checking for existing captions...")
            caption_segments = fetch_captions(source, language=effective_language)
            self._check_cancelled()
            if caption_segments:
                logger.info("Using %d caption segment(s) instead of transcribing", len(caption_segments))
                segments = caption_segments
                progress("Done (used the video's existing captions).")
            else:
                progress("No captions found -- transcribing instead.")
                effective_model_size = FALLBACK_MODEL_SIZE
        elif self.model_size == USE_YOUTUBE_CAPTIONS and effective_diarize:
            # Captions carry no speaker info -- this combination always
            # needs real audio regardless of the captions preference.
            progress("Speaker identification needs real audio -- transcribing instead of using captions.")
            effective_model_size = FALLBACK_MODEL_SIZE
        elif self.model_size == USE_YOUTUBE_CAPTIONS and not is_url(source):
            progress("Captions aren't available for local files -- transcribing instead.")
            effective_model_size = FALLBACK_MODEL_SIZE

        if segments is None:
            if source_type == "file":
                progress("Extracting audio...")
                audio_path = extract_audio(source)
                extracted_audio_path = audio_path
            else:
                progress("Downloading audio...")
                cache_dir = _audio_cache_dir()
                try:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
                audio_path = download_audio(
                    source,
                    output_dir=str(cache_dir),
                    on_progress=progress,
                    check_cancelled=self._check_cancelled,
                )
                # The WAV is a byproduct living in the cache dir; remove
                # it after use. The raw download stays cached -- that is
                # the whole point (see the module note above).
                extracted_audio_path = audio_path
            try:
                self._check_cancelled()
                progress("Transcribing...")
                segments = transcribe_audio(
                    audio_path,
                    model_size=effective_model_size,
                    language=effective_language,
                    on_segment=on_segment,
                    on_progress=progress,
                )
                self._check_cancelled()

                if effective_diarize:
                    # Checked here, before starting, so the failure is
                    # immediate and explains itself instead of leaving
                    # the run looking hung on a gated-model download.
                    if not (self.hf_token or os.environ.get("HF_TOKEN")):
                        raise RuntimeError(
                            "Speaker identification needs a free Hugging Face token. "
                            "Add one in the main window and try again."
                        )
                    progress("Identifying speakers...")
                    from core.diarization import assign_speakers, diarize_audio

                    speaker_segments = diarize_audio(audio_path, hf_token=self.hf_token, on_progress=progress)
                    segments = assign_speakers(segments, speaker_segments)
                    self._check_cancelled()
            finally:
                if extracted_audio_path is not None:
                    # This WAV is a byproduct with no further use once
                    # transcribed -- clean it up rather than leaving it
                    # next to the source file forever (local files) or
                    # piling up in the audio cache (URL downloads).
                    try:
                        os.remove(extracted_audio_path)
                    except OSError:
                        pass

        result = self._save_segments(item, stem, segments)
        self._cleanup_partial(partial_path)
        return result

    def _cleanup_partial(self, partial_path: Path) -> None:
        """Removes a completed item's partial-transcript breadcrumb --
        the real export just succeeded, so it's redundant. Left in place
        on any path that doesn't reach this call (failure, cancel, crash)."""
        self._current_partial_path = None
        try:
            partial_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove partial transcript %s", partial_path)

    def _save_segments(self, item: dict, stem: str, segments) -> tuple[str, list]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        first_saved: Optional[str] = None
        for ext in self.formats:
            exporter = _FORMAT_EXPORTERS.get(ext)
            if exporter is None:
                raise ValueError(f"Unsupported transcript format: {ext}")
            out_path = _unique_path(self.output_dir, stem, ext)
            exporter(segments, str(out_path))
            self.log.emit(f"  Saved: {out_path}")
            if first_saved is None:
                first_saved = str(out_path)
        return first_saved, segments
