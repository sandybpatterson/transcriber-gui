# TranscriberGUI — Handoff
### For Claude: read this first before doing anything else.

---

## What This Is

A Windows desktop app that converts video files into text transcripts using
a local, free, offline speech-to-text model (`faster-whisper`, a
CTranslate2-based reimplementation of OpenAI's Whisper). No cloud API, no
per-use cost, no privacy concerns — everything runs on the user's own
machine.

**Owner's own name for this may be Sandy B. Patterson / Trenton** — the same
person behind the other repos in this account (`sandybpatterson.github.io`,
`soda-bot`, `original-bug-book`, `beyond-ice-and-steam`). This project was
scaffolded standalone; **check with the owner before assuming it should stay
that way** — the original brief flagged it might later integrate with or
replace functionality in Soda Bot (a separate, unrelated text-to-speech
podcast-publishing tool in the `soda-bot` repo — the reverse direction of
what this app does). As of this writing, Soda Bot has no transcription
feature of its own to integrate with, so standalone is the right call for
now, but that's worth re-checking if this project picks back up later.

---

## Git Workflow

**Push directly to `main`.** No PR process has been used on this repo so
far — every commit to date went straight to `main`. Keep doing that unless
the owner asks for a PR.

---

## Status: Working, Tested, Not Yet Packaged

### What's built
Full pipeline, all wired together:
- `main.py` — entry point
- `ui/main_window.py` — drag-drop zone, browse button, model/language
  dropdowns, diarization checkbox, Start/Cancel buttons, progress bar,
  status label, results table, three export buttons
- `ui/results_view.py` — searchable, editable, timestamped transcript table
- `core/engine.py` — `extract_audio()` (ffmpeg via `imageio-ffmpeg`, auto-
  fetched, no PATH dependency), `transcribe_audio()` (faster-whisper),
  `TranscriptionWorker` (QThread-safe pipeline runner with cooperative
  cancellation)
- `core/diarization.py` — optional pyannote.audio speaker-labeling pass,
  gated behind an `HF_TOKEN` env var
- `exporters.py` — `.txt` / `.srt` / `.docx` output

### What's actually been tested (not just written)
This matters because a scaffold that only passed a syntax check is a
different thing from one that's been run. As of 2026-09-06, verified live,
offscreen, in a throwaway venv:
- Window and results-table construction
- All three exporters producing correct output from real `Segment` data
- `extract_audio()` against a real synthetic video (espeak-ng speech muxed
  into an ffmpeg test pattern) — produces a correct mono 16kHz WAV
- The Cancel button, end-to-end, against the two realistic hang shapes this
  app can actually produce: a stall between transcript segments (cooperative
  cancel), and a genuinely blocking call with no reachable checkpoint (a
  hung socket read, modeled with a real blocking `sleep()` since it behaves
  identically from the GIL's perspective) — force-stop path confirmed
  working
- The race between cancelling a stuck run and immediately starting a new
  one — confirmed the new run's results aren't clobbered by the old one's
  eventually-abandoned worker

**Not tested**: actual Whisper model inference and actual pyannote
diarization against real audio. The sandbox this was built in blocks
`huggingface.co` at the network policy level, so no model weights could
ever be downloaded there. The code against both libraries' documented APIs
is straightforward, but "the API is used correctly" and "verified against a
real model's actual output" are different claims — the first is what's true
here, not the second. If picking this up again, running a real transcription
against a real short video is the highest-value next check.

### What's not done
- **The exe is built and released (v1.0.0, 2026-11-28), and the owner has installed and launched it** -- but no transcription has run in it yet. `.github/workflows/build-exe.yml`
  builds it on a Windows runner on every push to main (artifact under Actions) and attaches the zip
  to a GitHub Release on `v*` tags. PyInstaller doesn't cross-compile, so the build
  can only ever run on Windows (locally: `pip install pyinstaller && pyinstaller build.spec`).
- No automated test suite (the tests described above were one-off manual verification scripts in a
  scratch directory, not checked into the repo -- nothing to run automatically, nothing wired up).
  The exe workflow does a `py_compile` syntax check before building.
- No app icon, no code signing.

---

## Facebook Videos (added 2026-10-17)

URL input, batch URLs, and the "use existing captions" option all work for
Facebook as well as YouTube — `yt-dlp` already had the extractors; the
changes were around it:
- `url_fallback_name()` in `core/engine.py` — the old "everything after the
  last `/`" fallback turned `facebook.com/watch/?v=ID` into `?v=ID`; it now
  reads the `v` query parameter (fixes YouTube `watch?v=` names too).
- **Sign-in cookies** — a "Sign in for private videos" dropdown in the main
  window (`cookies_source` / `cookies_file` in QSettings), applied to every
  yt-dlp call via `ytdlp_auth_opts()`. Firefox only, deliberately: Chrome
  127+ and Edge use app-bound cookie encryption on Windows that yt-dlp
  can't read, so offering them would be a setting that silently fails.
  Chrome/Edge users export a `cookies.txt` instead.
- `explain_download_error()` appends a plain-English "you probably need to
  sign in" hint to yt-dlp's cryptic Facebook login errors.
- Caption language matching adds `xx_.*` patterns, since Facebook keys
  caption tracks by locale (`en_US`) where YouTube uses `en`.
- The channel watcher is still YouTube-only. Not touched.

**Not tested against real Facebook.** The sandbox's proxy blocks
facebook.com outright, so verification was offline only: helper functions,
yt-dlp extractor matching for each URL shape, `.srt` caption parsing, and
the main window building headless. First real-world check: one public
Facebook video, then one friends-only video with Firefox sign-in.

## A Real Bug Found by Actually Running It, and How It Was Fixed

Worth understanding before touching `core/engine.py` or
`ui/main_window.py` again, since the reasoning shapes both files:

**The bug:** the very first live end-to-end test hung for 98 minutes.
`faster-whisper`'s model download (from Hugging Face Hub, on first run) has
no reachable cancellation checkpoint from application code, and the UI had
no Cancel button at all — an indeterminate progress bar and a disabled
Start button, forever, if the network stalls. This is a realistic failure
mode for real users too: a flaky connection, or literally no internet the
first time someone opens an "offline" transcription tool.

**The fix, in two parts:**
1. `HF_HUB_DOWNLOAD_TIMEOUT` is now set (defaulting to 30s, `os.environ.
   setdefault` so it respects a value the user's already set) before both
   the transcription and diarization model downloads. This is the fix for
   the actual root cause — a dead connection now fails with a catchable
   exception in a bounded window instead of hanging at the source.
2. A Cancel button, for the general case (the user wants to abort a
   legitimately-running-but-slow transcription, not just a hung download).
   Cooperative: the worker checks a cancel flag between pipeline steps
   (after extraction, after each transcript segment, after diarization).
   For a call stuck with no reachable checkpoint, there's a force-stop
   fallback via `QThread.terminate()`.

**Two things learned the hard way while building the force-stop path, both
confirmed by direct measurement, not assumed — worth knowing before
"fixing" this code to look more conventional:**
- `QThread.wait()`, even called with an explicit bounded timeout (e.g.
  `wait(1000)`), can simply never return if the target thread has no
  cancellation point. An *unbounded* wait after `terminate()` is a common
  pattern elsewhere; here it would have frozen the GUI thread right along
  with the worker.
- `QObject.disconnect()` carries the exact same risk, against the exact
  same kind of thread. This is why the abandoned-worker safety net is an
  identity guard (`guarded()` in `_start_transcription`, checking "is the
  emitting worker still the current one?") rather than disconnecting the
  old worker's signals — disconnecting was the first approach tried, and it
  reintroduced the hang it was meant to prevent.

**Known residual limitation, left as a code comment, not silently
accepted:** if a worker is truly never yielding the GIL at all (a tight
pure-Python or non-releasing-native loop with zero I/O), even the UI
update in the force-stop path can be delayed behind it. This is an inherent
CPython single-GIL constraint, not fixable from the application side short
of moving transcription into a separate process (worth considering if this
project grows, not worth doing now). It doesn't come up in practice here:
`extract_audio()` is subprocess/I/O-bound and `faster-whisper`'s native
inference releases the GIL during computation the same way blocking I/O
does — both behave like the sleep-based test case above, which is
confirmed working.

---

## What To Do Next

1. **Get a real model downloaded and transcribing on a machine with normal
   internet access** — the biggest untested gap. Confirm actual Whisper
   output looks right on real speech, not just mocked segments.
2. **Confirm the CI-built `.exe` launches on a clean Windows machine** — no Python installed,
   double-click `TranscriberGUI.exe` inside the unzipped folder, confirm ffmpeg auto-fetch works and
   a short transcription runs. (The workflow now builds it; this is the first-run check.)
3. Only after both of those: consider a UI polish pass (the layout works
   but has never been refined against real usage — e.g., the empty results
   table takes up a lot of vertical space before any transcript exists).
4. Revisit the Soda Bot integration question with the owner once this has
   seen real use — see the note at the top.

## Self-update from GitHub (added November 2026)

The app runs straight from this git clone (`C:\src	ranscriber-gui`, the
desktop shortcut uses its `venv`). **Check for updates** in the main window
(`core/updater.py`) runs `git fetch`, lists new commits, and on Yes does a
fast-forward `git pull`, re-runs `pip install -r requirements.txt` only if
that file changed, then relaunches Scribe and closes the old window.
- Greyed out while a transcription, a batch or a channel check is running
  (polled once a second); re-checked right before pulling and before
  restarting -- running work is never killed by an update.
- Refuses to update if this folder has uncommitted code changes.
- Workflow: every change is committed and pushed to
  `sandybpatterson/transcriber-gui`, so other copies can pick it up.
- The window title shows the running commit, e.g. `Scribe (fcb2553)`,
  or the release tag in the exe, e.g. `Scribe (v1.0.1)`.
- Frozen exe (PyInstaller bundle): the same button downloads the newest
  release zip instead -- no git repo inside the bundle, so it checks
  `releases/latest` against the `version.json` stamp the CI build writes
  into the bundle, downloads `TranscriberGUI-windows.zip` with progress,
  extracts it next to the running app, and swaps the folders over with a
  batch script that runs after the app quits (Windows locks the running
  exe). The old folder is kept as `TranscriberGUI-old` until the new
  version launches once, then cleaned up at startup. User data is never
  in the app folder (autosaves/Library/queue live in
  ~/Documents/TranscriberGUI Autosaves, settings in QSettings), so the
  swap can't lose any of it; imageio-ffmpeg's binary is re-downloaded
  on first use after an update. A downloaded-but-not-installed update
  is offered again on the next check instead of re-downloading.

---

## Log sending (added November 2026)

The app writes `app.log` to `%APPDATA%\TranscriberGUI\` (`core/app_logging.py`,
rotating, 2 MB x 3 backups). With a GitHub token pasted once into the
"Send logs to GitHub" row on the Transcribe tab (`core/log_sender.py`), the
app uploads `app.log` to `logs/<UTC stamp>/app.log` in this repo:
- On close (MainWindow.closeEvent), on an uncaught exception (the excepthook
  in app_logging, best-effort, 10 s timeout), and on "Send logs now".
- The exe has no git, so it uses the GitHub Contents API. The token needs
  Contents read/write on this repo only; it lives in QSettings on the user's
  PC, is never baked into the download, never printed, never logged.
- The repo is public, so uploaded logs are publicly readable (same trade-off
  as AFSD's public logs repo); app.log contains the user's Windows username
  in file paths.
- Each send goes to a fresh timestamped folder, so no SHA lookup is needed
  and sends never overwrite each other. A failed send never raises and never
  blocks closing or crashing for long.

---

## Windows .exe build (added November 2026)

- No `.exe` existed before this: the app ran from source (`python main.py` in a venv). Now
  `.github/workflows/build-exe.yml` builds it on a Windows runner on every push to main and uploads
  `TranscriberGUI-windows.zip` as an artifact (90-day retention); pushing a `v*` tag also attaches
  the zip to a GitHub Release on that tag. Download, unzip, double-click `TranscriberGUI.exe` --
  no Python needed. `build.spec` bundles the app icon and notes the size caveat (torch comes in
  with pyannote.audio, so the unpacked bundle is roughly 1-2 GB).
- Check for updates works in the exe too now (added 2026-11-28, v1.0.1):
  it downloads the newest release and swaps itself over -- see
  "Self-update from GitHub" above. The v1.0.0 exe predates it, so a v1.0.0
  copy still needs one manual download from the Releases page; from
  v1.0.1 on, the button does the whole job.
- First launch done: the owner installed v1.0.0 and launched it
  (2026-11-28). First transcription in the exe FAILED (2026-11-29):
  a 2h45m queue item died at VAD init with
  `onnxruntime ... NoSuchFile: ... faster_whisper\assets\silero_vad_v6.onnx`.
  Cause: `build.spec` listed faster-whisper in hiddenimports (code only)
  but never bundled its data file. Fixed the same day:
  `build.spec` now adds `collect_data_files("faster_whisper")` to datas.
  Rule: any package whose runtime needs a data file must be in datas,
  not just hiddenimports. Ships in v1.0.3.
- Small-download setup (added 2026-11-29): `Install TranscriberGUI.bat`
  in the repo root. The owner did not want the ~440 MB exe bundle as the
  only download, so the setup is the small route: source zip (under 1 MB)
  plus this file. It checks for Python 3.11+ (uses a good system Python,
  else downloads 3.12.8 into the folder, same pattern as Install AFSD.bat),
  makes a private `.venv`, pip-installs the core libraries, asks before
  installing speaker identification (pyannote.audio + torch, ~2 GB — safe
  to skip, pyannote is imported lazily in core/diarization.py), asks
  before making a desktop shortcut, then launches via pythonw. Re-runs
  skip what is already there. Updates for a setup install are manual for
  now (re-download the source); the in-app updater's git path assumes a
  clone.

---

## Batch improvements (added November 2026)

The multi-URL batch flow ("Transcribe multiple URLs...") was reworked
around the real scenario of pasting several YouTube videos (or a playlist)
and walking away:
- A pasted YouTube playlist link expands into its videos
  (`is_playlist_url` / `expand_playlist_url` in `core/engine.py` -- only a
  `youtube.com/playlist` page expands; a watch URL carrying `list=` stays
  one video). Duplicate URLs are dropped.
- Titles (and lengths) look themselves up shortly after pasting -- the
  "Look up titles" button is now a manual re-check, and Start works even
  before the lookup runs (it starts automatically once titles are in).
- The queue table has a Length column; the batch saves .txt/.srt/.docx as
  picked in the setup dialog (was .txt only).
- Re-running a batch skips videos already saved in the output folder, so
  a cancelled batch resumes instead of redoing finished work.
- A summary dialog at the end lists Done / Skipped / Failed per video,
  with "Open output folder" and "Retry remaining" (failed + never-ran
  only). The status line also names the video currently running.
- Verified headless against real YouTube metadata (playlist expansion,
  title+duration lookup, dedupe) in a throwaway venv; the GUI itself was
  not launched there -- first real check should be a small batch on the
  Windows PC.

## Scribe Studio redesign (added November 2026)

Four tabs replace the single vertical window, plus a global dark stylesheet.
The Transcribe tab is a QStackedWidget: Page 0 Intake (DropZone, URL input,
model/language/diarization row, Recent Transcripts list) and Page 1 Studio
(title bar, QMediaPlayer + QAudioOutput playback bar, inline speaker strip,
search bar, ResultsView table, .txt/.srt/.docx export). It switches to Studio
when transcription begins or a saved transcript opens; the "New" button goes
back to Intake. Playback is local-files-only -- a URL source's audio lives in
a temp dir the worker cleans up, so the play button is disabled for URLs
(with a tooltip saying so); QtMultimedia import is guarded, so a missing
QtMultimedia just disables playback/preview instead of crashing startup.

- `ui/dark_style.py` -- the palette (canvas #0B0F17, panels #111827, hairline
  #1E293B, input wells #0B0F17 / #334155 borders, text #F1F5F9, muted #94A3B8,
  accent #2563EB), applied by `app.setStyleSheet(...)` in `main.py`.
- `ui/results_view.py` -- `rename_speaker(old, new)` updates `self._segments`
  and refreshes column 1; a speaker-button strip above the table filters on
  single-click and opens an inline rename prompt on double-click. This
  REPLACES the post-transcription SpeakerRenameDialog prompt -- the dialog
  file stays in the repo but MainWindow no longer calls it.
- `core/podcasts.py` -- stdlib-only import + RSS/Atom parsing:
  `parse_podcast_import_file` (OPML/XML, JSON, .txt/.csv URL extraction,
  deduped), `fetch_rss_feed` (User-Agent "ScribePodcastClient/1.0"),
  `parse_duration` (HH:MM:SS / MM:SS / seconds to integer seconds).
  Episodes with no enclosure get `audio_url == ""`; MainWindow filters
  those out of a queue request instead of queueing a failure.
- `ui/podcasts_tab.py` -- Import File... + Add RSS URL, feeds hydrated in a
  background FeedHydrationWorker, QSplitter with show list / episode detail,
  audio preview, "+ Up Next" per episode and "Queue Latest 3".
  `queue_requested` emits queue-item dicts; `stop_background_work()` stops
  hydration (MainWindow calls it on close).
- `core/queue_worker.py` + `ui/up_next_tab.py` -- the conversion queue. Items
  persist in `AUTOSAVE_DIR / "up_next_queue.json"`. QueueWorker is sequential,
  mirrors channel_processor.py cancellation (cooperative `request_cancel`,
  no `wait()`/`disconnect()`), captions-first with FALLBACK_MODEL_SIZE
  fallback, skip-existing when all chosen formats are already saved, and
  emits `item_finished(id, transcript_path, segments)` so the tab can write
  the library sidecar. The Up Next tab REPLACES the batch dialog as the queue
  UI -- the batch dialog still collects URLs/titles/formats, but
  `_open_batch_setup` converts its queue to queue-item dicts and hands them
  to `up_next_tab.add_items()`; the old `_start_batch` machinery stays in
  main_window.py dormant (do not delete it in this pass).
- `core/library.py` + `ui/library_tab.py` -- every completed transcript is
  saved as a JSON sidecar in `AUTOSAVE_DIR / "library"` (metadata + segments)
  by `save_to_library(title, segments, source=...)`; the Library tab is a
  searchable table with Open, .txt, .srt, .docx, Delete. MainWindow writes a
  sidecar on single-transcription finish and on queue-item finish (via the
  Up Next tab's guarded lazy import); `open_transcript_requested` opens the
  entry in the Studio.
- Threading rules from above apply unchanged to the new QueueWorker and
  podcast hydration thread: handlers are real bound methods with
  `self.sender() is self._worker` identity guards; force-stop is
  `terminate()` + non-blocking poll, never `wait()` / `disconnect()`.
- Verified headless: py_compile + stub-Qt import on every new/changed file;
  podcasts.py pure functions tested live (46 checks: RSS 2.0/Atom, OPML,
  JSON, text, malformed XML, local http.server fetch); library round-trip
  (20 checks: save/list/load/segments/delete, corrupt JSON skipped);
  queue-worker logic tested with stubbed transcribe/download (5-item queue:
  skipped/done/failed/done/done, caller dicts unmutated). The GUI itself was
  never launched here (no PySide6 on that VM) -- first real check is a small
  run on the Windows PC via Check for updates: transcribe one short local
  video, check the four tabs, dark mode, speaker rename, podcast import,
  Up Next queue, Library open/re-export.

*Last updated: September 2026*

---

## Approved follow-ups (November 29, 2026) — prework for Claude

The owner approved items 1, 2, 5, 6, 7 from the second idea list (2026-11-29).
Each one below is pre-investigated: the exact code locations, what happens
today, and a concrete change. Implement one at a time; each is independent
except where noted. Nothing here is built yet.

### 1. Show the voice-model download progress

Problem: the first run downloads the voice model with nothing on screen —
the owner's own log showed a full minute of downloading before anything
happened. The only progress is buried in the log file.

- Today: `core/engine.py` `transcribe_audio()` constructs
  `WhisperModel(model_size, ...)` with no progress hook; the Hugging Face
  download happens inside that constructor. `on_progress` already exists
  and already reaches the status label on both paths (single:
  TranscriptionWorker.progress to the main-window status; queue:
  item_progress to the Up Next status label) — the `_LogForwardingHandler`
  in the same function already forwards faster-whisper INFO logs that way.
- Change: inside `transcribe_audio`, BEFORE `WhisperModel(...)`,
  pre-fetch with `from huggingface_hub import snapshot_download`
  (huggingface_hub ships with faster-whisper, so no new dependency), repo
  `f"Systran/faster-whisper-{model_size}"`. `model_size` is already
  resolved by the callers — the captions fallback happens before the call,
  so it is always a real size (MODEL_SIZES = tiny/base/small/medium/
  large-v3-turbo). Pass a tiny `tqdm_class` whose `update(n)` calls
  `on_progress(f"Downloading voice model... {pct}%")`, throttled to when
  the percent changes. snapshot_download uses the same HF cache the
  constructor reads, so a pre-fetched model is found locally and NOT
  re-downloaded — verify this with the tiny model in a scratch test before
  pushing. If the model is already cached, snapshot_download returns
  without downloading; emit nothing in that case (no spurious "100%"
  flash — only report when update() is actually called with n > 0).
  Failures raise as today and are caught by the existing callers (item
  failed / error popup) — do not swallow them. HF_HUB_DOWNLOAD_TIMEOUT=30
  is already set in the same function; the pre-download inherits it.
- Verify: delete the cached model for one size, transcribe a short clip,
  watch the status label count up; a second run shows no download message.

### 2. Keep partial transcripts when a long transcription fails

Problem: segments are only saved at the end, so a 3-hour file that fails
at 2 hours means starting over from zero.

- Today: `transcribe_audio()` already accepts `on_segment` and calls it
  per yielded segment (the generator is lazy — see the comment at the
  transcribe call). The single path already wires it
  (TranscriptionWorker.run defines on_segment, emitting segment_ready, so
  the Studio shows segments live). The queue path does NOT pass it:
  `core/queue_worker.py` `_process_one()` calls `transcribe_audio(...,
  on_progress=progress)` with no on_segment, and `_save_segments()` writes
  final files only on success.
- Change (queue path first — that is where a 3-hour loss happens): in
  `_process_one`, pass an `on_segment` that appends one line per segment
  to `output_dir / f"{stem}.partial.txt"` (stem is already computed in
  `_process_one`). Line format must match export_txt exactly:
  `f"[{seg.speaker}] {seg.text}" if seg.speaker else seg.text` (see
  exporters.py export_txt). Keep one open handle per item or append per
  segment — either is fine; flush per segment so a crash keeps what was
  done. On success, `_save_segments` writes the final files and deletes
  the partial. On failure AND on cancellation, keep the partial — it is
  still useful — and set `item["partial_path"] = str(partial_path)`; the
  queue persists items to JSON via `_persist_queue`, so a string path
  survives a restart. In the tab, `_on_item_finished` deletes the partial
  if it exists; `_on_open_transcript` may open the partial when no
  transcript_path exists (optional). Single path: same helper in
  TranscriptionWorker's existing on_segment — write the partial next to
  the autosave (AUTOSAVE_BASE in core/library.py) instead of output_dir,
  since the single path has no output dir yet.
- Scope limit, say it plainly: this keeps what was done; it is NOT a true
  resume. faster-whisper cannot resume mid-file, and a retry still
  transcribes from the start — the user just keeps the completed portion
  as a file. Do not build resume.
- Caveat: the up-front VAD + language-detection phase runs over the whole
  file before the first segment (see the comment in transcribe_audio), so
  checkpointing cannot help a failure there — only the transcription
  phase.
- Verify: transcribe a long file, stop it midway (or force an error),
  confirm the .partial.txt holds the completed lines and the item records
  its path.

### 5. Pause the queue

Problem: only Stop exists, and Stop strands the running item (review
issue 8).

- Today: `core/queue_worker.py` QueueWorker has `_cancel_requested` +
  `request_cancel()` + `_check_cancelled()` (raises
  TranscriptionCancelled); `run()` checks between items and at checkpoints
  inside `_process_one`. `ui/up_next_tab.py` `stop()` calls
  request_cancel, then force-stops after 2.5 s; `_on_convert_clicked`
  builds a fresh worker from "queued" items only; `_on_retry` resets
  "failed"/"cancelled" to "queued" ("running" is NOT reset — that is the
  stranded-item bug); `_update_buttons` shows Stop only while busy
  (`is_busy()`).
- Change: worker — add `_pause_requested = False` plus
  `request_pause()` / `request_resume()`; in `run()`'s item loop, after
  `_check_cancelled()` and before each item,
  `while self._pause_requested and not self._cancel_requested:
  QThread.msleep(200)`; add a `paused = Signal()` next to the existing
  signals and emit it on entry so the tab can update the label, and log
  "Paused" on resume. Pause takes effect BETWEEN items only —
  transcription itself is a blocking call and cannot pause mid-item;
  document that in the button tooltip / status text. Tab — add a "Pause"
  button next to Stop in the buttons row (same visibility rule as Stop:
  visible only while busy — see _update_buttons); pressing it calls
  `worker.request_pause()` and swaps its own text to "Resume"; pressing
  Resume calls `request_resume()`. While paused the status label says
  "Paused — press Resume to continue." Stop must still work while paused
  (the wait loop checks _cancel_requested first). Do NOT reuse
  request_cancel for pause. Do NOT create a new thread or worker — the
  same worker just waits.
- Also fix the stranded item in the same change (same area): the worker
  works on COPIES of the items, so setting status on the worker's copy
  does nothing for persistence — the fix belongs in the TAB: in
  `_on_queue_cancelled`, before `_persist_queue()`, reset any item still
  "running" to "cancelled". Then Retry picks it up.
- Verify: queue 2 items, pause during the first — the first finishes, the
  second does not start, label says Paused; Resume starts it; Stop while
  paused ends the queue and the item shows "cancelled", not "running".

### 6. Check all podcast feeds for new episodes

Problem: feeds only load when you click each show. There is no "check all
my shows" button.

- Today: subscriptions live in QSettings key "podcast_feeds"
  (`_SETTINGS_KEY`, ui/podcasts_tab.py:41), loaded into `self._feed_urls`;
  loaded feeds in `self._feeds: dict[str, PodcastFeed]`. On launch the tab
  hydrates all saved feeds. `_start_hydration(feed_urls)` refuses to run
  while a hydration thread is running (returns silently — a refresh
  pressed mid-hydration is dropped). `_on_feed_loaded` stores the feed,
  calls `_refresh_show_list()`, sets status "Loaded: {title}".
  `_on_feed_failed` sets a status line only. There is NO stored per-feed
  episode list — episodes come from the feed objects themselves.
- Change: add a "Check for new episodes" button beside Import File / Add
  RSS URL. On click, if a hydration is already running, do nothing
  (disable the button while `self._thread is not None and
  self._thread.isRunning()` — the same condition as the guard). Before
  starting, snapshot the current episode identity per feed:
  `{url: {episode audio URL (or guid) for each episode} for url, feed in
  self._feeds.items()}` — check core/podcasts.py PodcastFeed fields first
  for the stable id; audio URL is the safest. Call
  `_start_hydration(self._feed_urls)` (all saved feeds, same as launch).
  In `_on_feed_loaded`, diff the new episode set against the snapshot and
  collect `new_counts[feed.title] = len(new_ids)`. In
  `_on_hydration_thread_finished` — compute the summary BEFORE the
  existing lines that clear `self._worker` / `self._thread` — set the
  status to e.g. "3 new in X, 1 new in Y" (or "No new episodes" / "2 feeds
  failed to load"), listing only feeds with new episodes or failures.
- Ordering warning: build this AFTER (or together with) review issue 7,
  the OPML freeze — `_refresh_show_list()` runs on EVERY feed load today,
  so refreshing 20 feeds rebuilds the whole episode list 20 times on the
  GUI thread. The refresh must rebuild the list once at the end, or only
  when the selected show gains episodes.
- Verify: subscribe to a feed, note the count, point at a feed with a new
  episode (or edit a test feed), press the button, confirm the summary
  names the feed and the count.

### 7. Keep downloaded audio so a retry does not re-download it

Problem: the queue deletes the downloaded audio when an item finishes or
fails, so retrying a failed 3-hour podcast downloads all 3 hours again.

- Today: `core/queue_worker.py` `_process_one()` downloads URL audio
  into `tempfile.TemporaryDirectory(prefix="transcribergui_queue_")` and
  calls `download_dir.cleanup()` in the finally — success or fail, the
  audio is gone. `core/engine.py` `download_audio()` (line 229) uses
  yt-dlp with outtmpl `%(id)s.%(ext)s` in the given output dir, so the
  file is named by video ID. Local files are unaffected (extract_audio's
  WAV byproduct is also deleted, but the source file still exists — out of
  scope).
- Change: replace the TemporaryDirectory with a persistent cache dir
  `AUTOSAVE_BASE / "audio-cache"` (AUTOSAVE_BASE is in
  core/library.py:18 — `~/Documents/TranscriberGUI Autosaves`; do NOT
  invent a new location). Pass the cache dir as download_audio's
  output_dir. Before downloading, VERIFY with a scratch test whether
  yt-dlp already skips an existing file (download the same short URL
  twice into the same dir and confirm the second run does not re-fetch) —
  do not assert this from memory. If it skips, the cache works with no
  other change. If it does not skip, guard in _process_one:
  `ydl.extract_info(url, download=False)` to get the video id, glob the
  cache dir for `f"{id}.*"` and reuse a non-empty match, else download.
  Remove the `download_dir.cleanup()` call for the cache path (keep it
  only if the temp dir is still used anywhere). Recording the cached path
  on the item is optional; if recorded, always check existence before
  reuse — a later cache clear may remove it.
- Cache policy (pick one, say which): delete cached files older than 30
  days at queue start, OR cap the cache at ~5 GB by deleting oldest
  first. Either is fine; skipping the policy is not — a dozen 3-hour
  podcast audios is several GB, and the user must not discover that by
  running out of disk.
- Side benefit (note it, do not build it here): a kept audio file is also
  what review item 3 needs (playback for URL transcripts in the Studio) —
  this change unblocks that one.
- Verify: queue a URL item, let it fail (or stop it), press Retry,
  confirm the second run does not re-download (watch the log: no
  "Downloading audio... %" lines, or check the file's mtime is unchanged).

### What to preserve while building these

- Threading guards: real bound methods + `sender()` identity checks on
  every worker signal (the pattern that fixed a real shipped crash). New
  signals (paused) follow the same pattern.
- Never `QThread.wait()` or `disconnect()` on a possibly-stuck thread
  (repo rule); the pause wait loop must keep checking `_cancel_requested`
  so Stop still works.
- The queue worker only emits signals, never touches widgets.
- One item at a time: implement, push, and verify each item separately;
  do not batch all five into one push.

---

## UI flow review (November 29, 2026)

Muse reviewed the whole UI flow twice at the owner's ask ("the flow, the
function — just think about it", then "think longer on it even more"). First
pass by Muse, deep pass by a coordinator + 3 readers over the code. Nothing
below is built yet — these are notes for whoever picks them up. Headline
first: the OPML "crash" the owner hit is a FREEZE, not a crash (issue 7
below), which is why the log had no traceback.

### First pass (6)

1. **Two copies of the same settings.** The Transcribe tab and the Up Next
   tab each have their own model, language and speakers settings, and they
   do not match. Set a large model on one, the queue still runs on the
   other's defaults. Fix: one shared set of settings, or have Up Next read
   the Transcribe tab's values.
2. **Queues need a second press.** Videos or podcast episodes land on the
   Up Next tab, the app jumps you there, and then nothing happens until
   "Convert Queue" is pressed. It looks stalled when it is just waiting.
   Fix: start converting automatically once items are queued, or make the
   queue button the same action as Start.
3. **"Convert Queue" vs "Start transcription."** Same job, different words
   in different places. Fix: one verb everywhere.
4. **Three ways to open an old transcript.** Recent list, Library tab, and
   Open Transcript on Up Next, in three different places — and the Studio
   hides behind a switch with only a "New" button back. Fix: one obvious
   place to reopen transcripts.
5. **Podcast import gives no summary.** Feeds just start loading in the
   background. If one is bad you only get a status line. Fix: after an
   import, say which feeds loaded and which failed.
6. **The logs token row is in the wrong place.** It sits in the middle of
   the working tab, between the speakers setup and recent transcripts.
   Setup items like that belong together, out of the way of the work.

### Deep pass (ranked, verified against the code)

7. **Adding a big OPML freezes the app — the crash the owner hit.**
   `ui/podcasts_tab.py` `_on_feed_loaded` / `_refresh_show_list` /
   `_on_show_selected`. Every feed that loads calls `_refresh_show_list()`,
   which clears the show list, re-selects "All Episodes", and rebuilds the
   whole episode list — sorting every episode from every loaded feed, then
   scanning all feeds per episode to find its show (work that grows with
   the square of the episode count), all on the GUI thread. With dozens of
   shows that is minutes of frozen UI, no error, nothing in the log.
   Fix: only rebuild the episode list when the selected show actually
   gains episodes; look each episode's show up from a title map built once
   per feed load; cap how many episodes "All Episodes" renders at once.
   Confidence: medium — a small OPML would not trigger it; confirm by how
   many feeds are in the owner's OPML and whether the log's "Loaded:" lines
   stop mid-way.
8. **Stopping a queue strands one video as "running" forever.**
   `ui/up_next_tab.py` `_on_queue_cancelled`; `core/queue_worker.py` `run`
   (sets the item to "running" and never resets it on cancel). Press Stop
   mid-video: the queue says "Cancelled" but that video stays "running"
   forever, even after closing and reopening. Convert only runs "queued",
   Retry only resets "failed"/"cancelled", Clear Completed only removes
   "done"/"skipped" — no way to move it or remove it. Fix: on cancel, set
   the running item back to "cancelled" and save it. Confidence: high.
9. **Edits to a reopened transcript silently vanish.**
   `ui/results_view.py` `_on_item_changed` / `rename_speaker`;
   `ui/main_window.py` `_open_library_entry`. Reopen an old transcript
   from the Library, fix a speaker name or text in the Studio, go back or
   open another — edits are gone; the Library copy still has the old text.
   No Save button, no unsaved-changes warning. `save_to_library` is only
   called when a transcription finishes, never after an edit. Fix: save
   Studio edits back to the Library entry automatically, or add a Save
   button + warn before leaving with unsaved edits.
10. **Pasting a URL leaves Start greyed out.** `ui/main_window.py`
    `_set_video_path` (Start is only enabled here; the URL box has no
    text-changed handler, only `returnPressed`). Paste a YouTube URL and
    "Start transcription" stays greyed out — nothing says you must also
    click "Use URL" or press Enter. Fix: enable Start when the URL box
    holds a valid-looking URL, or auto-accept the URL when Start is pressed.
11. **One bad URL line blocks the whole batch.**
    `ui/batch_setup_dialog.py` `_start_lookup` (warns and returns on any
    invalid line, aborting the whole lookup). One typo'd line among ten
    pasted URLs blocks the batch; Start just repeats the "Not all valid
    URLs" warning. Fix: skip the invalid lines (saying which were skipped)
    and run the valid ones.
12. **A failed feed shows "Loading feed…" forever, with no retry.**
    `ui/podcasts_tab.py` `_on_show_selected` / `_on_feed_failed`;
    `_start_hydration` silently drops URLs when a load is already running.
    Click a feed that failed (or one never attempted) and the detail pane
    says "Loading feed…" forever. No error shown, no Retry button; the only
    error was a status line the next message overwrote. Fix: remember the
    failure per feed; show the error in the detail pane with a Retry button
    for just that feed.
13. **A bad RSS URL is saved before it ever loads — then fails every
    launch.** `ui/podcasts_tab.py` `_on_add_rss_clicked` / `_subscribe`
    (appends and saves to QSettings before hydration runs). Paste a URL,
    the app says "Subscribed to …", seconds later a load error replaces
    it — but the bad URL is already saved and fails on every launch until
    removed by hand. Fix: don't save the URL until its first load succeeds.
14. **OPML subscribes to the show's homepage instead of its feed.**
    `core/podcasts.py` `parse_opml_text` (takes whichever of `url`/`xmlUrl`
    comes first in the file's attributes, instead of preferring `xmlUrl`).
    Some shows never appear: the app quietly subscribes to the homepage,
    which then fails as "not a feed". Verified by running the parser.
    Fix: always prefer the `xmlUrl` attribute.
15. **Declining "Restart now to install?" loses the update with no
    reminder.** `ui/main_window.py` `_on_release_checked` (a "No" only sets
    a status line) and `_refresh_update_button` (always resets the button
    text to "Check for updates"). The downloaded update sits hidden until
    he happens to check again; closing the app normally never installs it.
    Fix: while an update is staged, keep the button saying "Restart to
    install update" (checked on startup too) until it is installed or
    discarded.
16. **A finished queue ends with one status line — the real summary never
    shows.** `ui/up_next_tab.py` `_show_summary`; `ui/main_window.py`
    `_show_batch_summary` / `BatchSummaryDialog` (only reachable from the
    old in-window batch path — `_start_batch` is dead for new batches).
    The batch finishes on Up Next: one status line ("8 done, 0 skipped, 2
    failed"), no popup, no Open-output-folder button; the only sign of
    failure is a raw error in the Status column. Fix: show the
    BatchSummaryDialog when the Up Next queue finishes.

### Also found (one line each)

- A failed single transcription shows a raw technical error popup and
  "Failed." — and strands him on the Studio page, where the only way back
  is a button called "New" (`_on_transcription_failed`).
- The batch title lookup silently overwrites a file name he hand-edited
  while titles were still loading (`_on_title_found`).
- A single feed saved as a `.xml` file gets "No feed URLs found" even
  though it's a good feed — the importer sends every `.xml` to the OPML
  parser (`parse_podcast_import_file`).
- Library Open/Export/Delete are always clickable with nothing selected
  and silently do nothing.
- While a queue runs, the only progress is one overwriting status line —
  no percent, no "item 2 of 5" — and the finish summary counts every "done"
  item ever left in the list, not just this run.
- "Watch YouTube Channels" sounds automatic but nothing ever happens on
  its own — checks are manual only, and channel transcripts never reach
  the Library, only a plain .txt in a channel folder.
- A pre-1970 episode date (old-time-radio archives) can break the Podcasts
  tab — `_pub_date_key` calls `timestamp()` with no guard, which raises on
  Windows. Low-medium confidence.

### Ruled out (so they don't get re-investigated)

- The background worker does catch fetch errors — `fetch_rss_feed`
  failures become `feed_failed`, not a crash — including a bogus feed
  charset and an HTML page instead of RSS.
- An OPML starting with an XML declaration or a BOM parses fine.
- Episodes with no audio file are already filtered out before queueing.
- `parse_opml_text` recursing ~1,000 outlines deep would raise
  `RecursionError`, but real exports nest 1–3 levels, so that isn't his file.

### Things that are actually good — do NOT change

- Per-feed failure isolation: one bad feed fails as a status line, never
  takes down the other feeds or the tab.
- The threading guards: real bound methods with `sender()` identity checks
  on every worker signal — that pattern already fixed a real shipped crash,
  and the queue worker mirrors it.
- The batch dialog's "start when ready": pressing Start while titles are
  still loading queues the start instead of demanding a second click.
- The queue survives restarts: persisted to disk and reloaded on launch.
- The staged update is reused, not re-downloaded.
- The diarization wizard verifies before claiming "ready": the setup state
  only flips to verified after the token actually passes a real access
  check against the required repos.
---

## Deep-pass fixes applied (November 29, 2026)

All 10 of the deep-pass issues above (7–16) are fixed and verified --
each against a real, isolated repro, not just read and reasoned about:

- **#7 (the OPML freeze)**: confirmed the actual mechanism -- clearing and
  rebuilding the show list recreates every `QListWidgetItem`, including
  the current one, so reselecting "All Episodes" at the same row still
  fires `currentRowChanged` every time, and that rebuild called
  `_feed_url_for_episode()` (a full scan of every feed) once per episode.
  Fixed by building the episode-to-show-title map directly while already
  iterating each feed, plus a 500-episode render cap. Verified with a
  synthetic 60-feed/40-episode timing test: 204x faster, identical output
  (74ms -> 0.36ms per rebuild; ~4.5s -> ~22ms across a full OPML import).
- **#8 (stuck "running" item)**: `_on_queue_cancelled` now resets any
  item still "running" back to "cancelled" so Retry and Clear Completed
  can reach it. Verified live.
- **#9 (vanishing edits)**: added `ResultsView.segments_changed` and
  `core.library.overwrite_library_entry` (writes to the same sidecar
  path, preserves the original `created` timestamp); MainWindow saves on
  every edit while a Library entry is open. Verified: signal fires on a
  real table edit, and the overwrite reuses the same file rather than
  creating a new one.
- **#10 (URL paste leaves Start disabled)**: the URL box now accepts
  itself the moment the text looks like a valid URL, instead of requiring
  Enter or "Use URL". Verified live.
- **#11 (one bad batch line blocks everything)**: invalid lines are now
  skipped (with a warning naming them) instead of aborting the whole
  lookup.
- **#12 (failed feed stuck "Loading feed..." forever)** and **#13 (bad
  URL saved before it loads)**: redesigned together, since they share the
  same subscribe/hydrate lifecycle. A feed is now "unconfirmed" until its
  first successful load -- only then does it get written to QSettings; a
  brand-new URL that fails is dropped entirely rather than kept around
  failing on every future launch. An *existing* confirmed feed that fails
  still stays subscribed (unchanged, intentionally), but now shows its
  real error with a Retry button instead of "Loading feed..." forever.
  Verified end to end with a local HTTP server: failing-then-removed for
  a new subscription, and failing-then-error-shown-then-Retry-recovers for
  an existing one.
- **#14 (OPML prefers homepage over feed)**: `parse_opml_text` now always
  prefers `xmlUrl` over a plain `url` attribute, regardless of which one
  the file lists first. Verified with a synthetic OPML with the attributes
  in both orders.
- **#15 (declining restart loses the update)**: `_refresh_update_button`
  now checks for a staged update on every refresh (including its own
  1-second timer, and at startup) and shows "Restart to install update"
  persistently until it's actually installed or superseded, instead of
  resetting to "Check for updates" the moment the dialog closes. Clicking
  it while staged installs directly rather than re-checking GitHub.
  Verified live with a faked staged update.
- **#16 (no real finish summary)**: Up Next now shows `BatchSummaryDialog`
  when a queue finishes, mapped from its own item shape. While fixing
  this, also closed the adjacent "also found" issue where both the status
  line and (now) the dialog counted every `"done"`/`"failed"` item ever
  left in the list rather than just the run that just finished --
  `_last_run_ids` scopes both to the Convert press that actually produced
  them. Retry re-queues and re-converts; since the worker's `finished`
  signal reaches this handler *before* `thread.quit()`, `is_busy()` can
  still read `True` for a beat right after a run ends, so retry waits
  (non-blocking, no `wait()`) for that to clear rather than silently
  no-op. Verified end to end with a real queue (one item succeeds, one
  fails, retry re-runs just the failure, confirmed with both an
  event-pumping and a worst-case non-pumping dialog stub).

**Still open, not touched this pass:** the first-pass items (1-6: the
Transcribe/Up Next settings duplication, the queue needing a second
press, "Convert Queue" vs "Start transcription" naming, three places to
reopen a transcript, podcast import having no summary, the logs token
row's placement) and the remaining "also found" one-liners (the failed-
single-transcription popup stranding the user on "New", batch title
lookup overwriting a hand edit, a lone `.xml` feed misrouted to the OPML
parser, Library buttons being clickable with nothing selected, no
percent/item-count during a running queue, "Watch YouTube Channels"
reading as automatic when it isn't, and the pre-1970 episode date crash
on Windows). These lean more toward product/design judgment calls than
confirmed bugs with one clear fix, which is why they were left for the
owner to weigh in on rather than guessed at.

---

## Owner direction on the open items (November 29, 2026)

Asked directly, in order:

1. **Scope for this pass**: just the one-liners for now, not the
   first-pass redesign items -- but see below, since the owner then
   answered the design questions anyway and that direction is recorded
   here for whenever they're picked up.
2. **Queue auto-start**: no auto-start the moment something lands in the
   queue. One explicit press, then the whole queue runs one item after
   another without asking again -- which is already how `QueueWorker`
   behaves; what actually needs fixing is the naming (see item 20 below).
3. **Settings duplication**: not a small fix -- merge Up Next *into* the
   Transcribe tab as its queue section, so there is only one settings row,
   full stop, rather than two that can disagree.
4. **Reopening transcripts**: Library tab only. Drop the Recent list on
   Intake and Up Next's separate Open Transcript entry point.

Items 20 and 21 below (the tab merge and the reopen consolidation) carry
out 3 and 4. Item 2's direction is already satisfied by the existing
`QueueWorker` design -- the merge's renaming work covers what was
actually broken about it (two different words, "Convert Queue" and
"Start transcription", for the same action).

---

## One-liners fixed (November 29, 2026)

Four of the seven "also found" one-liners, each verified against a real
repro:

- **Failed transcription stranding on Studio**: `_on_transcription_failed`
  now returns to Intake automatically when there's nothing to show (no
  segments at all), but stays on Studio with exports enabled when a
  partial transcript exists before the failure -- so a real partial
  result isn't bounced away from, only a dead end with nothing to look at.
- **Batch title lookup overwriting a hand-edited filename**: the File
  name column's `itemChanged` is now tracked per row
  (`_user_edited_rows`); `_on_title_found` skips a row the owner already
  typed into, instead of silently replacing it the moment the real title
  arrives. Verified live: an edited row keeps its text, an untouched row
  still gets the looked-up title.
- **A single feed saved as `.xml` misrouted to the OPML parser**:
  `parse_podcast_import_file` now falls back to reading the document as
  a single RSS/Atom feed (via its own `<link rel="self">`) when the OPML
  parser correctly finds zero `<outline>` elements in it -- that's often
  not a bad file, just not a subscription list at all. Verified against a
  real single-feed `.xml` with a self link, a real OPML file (unaffected),
  and a feed with no self link (falls back cleanly, no crash).
- **Library buttons clickable with nothing selected**: Open/Export/Delete
  now track `itemSelectionChanged` and disable themselves with no row
  selected, matching every other list-with-actions in the app. Verified
  live: disabled on an empty library, disabled with entries but no
  selection, enabled the moment a row is selected.

The remaining three one-liners (queue progress percent/count, the "Watch
YouTube Channels" label, the pre-1970 date crash) are fixed below. The
tab-merge and reopen-consolidation items are tracked separately as their
own tasks, per the owner's direction further down.

---

## Last 3 one-liners fixed (November 30, 2026)

- **Queue has no sense of overall progress**: Up Next's status line used
  to just show "Transcribing..." for every item in a batch with no way to
  tell item 1 of 10 from item 9 of 10. `UpNextTab` now tracks
  `_current_run_total`/`_current_run_position` (set when Convert is
  pressed, incremented as each queued item starts) and prefixes every
  progress message with `Item N/M:`. Reset to 0 when the run's summary is
  shown, so a later one-off message (outside a run) doesn't carry a stale
  prefix. Verified live with a real 3-item queue: progress text was
  exactly `Item 1/3: Transcribing...`, `Item 2/3: Transcribing...`,
  `Item 3/3: Transcribing...`.
- **"Watch YouTube Channels" implied an automatic background watcher**:
  it's manual-only -- a check only ever runs when the button inside is
  pressed, nothing is scheduled. Renamed the main-window button to "Check
  YouTube Channels..." with a tooltip spelling that out, renamed the
  dialog's window title to "YouTube Channel Checker," and rewrote the
  dialog's intro text (which is what actually planted the wrong
  impression -- it said new videos "will ever be transcribed
  automatically") to state plainly that checks are manual only and that
  transcripts save as plain `.txt` files, not into the Library. Left the
  internal module/class names (`core/channel_watcher.py`,
  `ChannelWatcher`) alone -- this was a user-facing-copy fix, not a
  rename of the feature.
- **Pre-1970 episode dates crash on Windows**: `_pub_date_key` used
  `dt.timestamp()` to get sortable epoch seconds for an episode's
  `pub_date`. On Windows, `datetime.timestamp()` goes through the
  platform C library, which raises `OSError` for any date before 1970 --
  hits real old-time-radio archive feeds. Replaced with
  `(dt - _EPOCH).total_seconds()`, which the Python docs note is
  equivalent for an aware datetime but is pure arithmetic with no
  platform call and no pre-1970 limitation. Verified: identical results
  to the old method across several ordinary dates (2024, a naive 2000
  date, 1980), a real pre-1970 date (1938-10-30) computes with no error,
  and a mixed Modern/Old-Time-Radio/Undated sort still comes out in the
  right order.

All 7 of the "also found" one-liners approved for this pass are now
fixed. Next up, per the owner's explicit direction already recorded
above: merging Up Next into the Transcribe tab as its queue section, and
consolidating all transcript-reopening to the Library tab alone.

---

## Logging pass (November 29, 2026)

Asked directly by the owner, alongside "leave notes for what you've
changed": several modules at the center of today's fixes had *zero*
logging -- `core/podcasts.py`, `core/library.py`, `ui/podcasts_tab.py`,
`ui/up_next_tab.py`, `ui/batch_setup_dialog.py`, `ui/batch_summary_dialog.py`,
`exporters.py`, `ui/library_tab.py`. That's not an oversight to wave off:
it's the literal reason the OPML freeze (#7 above) took real
investigation to find instead of a one-line answer from the log --
nothing in that code path ever raised, so nothing was ever logged.

Added, matching the existing `logger = logging.getLogger(__name__)` +
lazy `%s`/`%d` convention from `core/engine.py` and `core/queue_worker.py`:

- **`core/podcasts.py`**: `fetch_rss_feed` now logs each feed's fetch and
  parse time on success, and elapsed time plus the reason on failure.
  This is the single highest-value addition -- if a OPML-sized hydration
  is ever slow again, the log shows exactly which feed(s) and how long,
  with no need to read the UI code first. `parse_podcast_import_file`
  logs how many URLs it found per import, by suffix.
- **`core/library.py`**: logs every save, in-place overwrite, and delete
  (with path and segment count), plus a warning (previously fully
  silent) when `list_library_entries` skips a corrupt sidecar.
- **`ui/podcasts_tab.py`**: logs hydration start (feed count) and finish
  (total elapsed time -- the other half of the OPML-freeze diagnostic
  pair above), and the two new lifecycle events from today's #12/#13 fix
  (a new subscription confirmed-and-saved vs. dropped-because-it-never-
  loaded).
- **`ui/up_next_tab.py`**: logs a Convert press (item count), a cancel
  (how many items got reset from "running", tying directly to today's #8
  fix), the finish summary's counts, and a retry request.
- **`ui/main_window.py`**: the Studio-edit-save failure path (`except
  OSError: pass`) now actually logs via `_logger.exception` instead of
  swallowing the error with no trace. The staged-update detection in
  `_refresh_update_button` logs once per distinct staged version --
  deliberately *not* on every tick of its 1-second timer, which would
  have just spammed the log for as long as an update sat there.
- **`core/updater.py`**: `discard_staged_update` now logs when it throws
  away a superseded staged update.

Verified end to end through the real `setup_logging()` / rotating file
handler (not just that the calls don't raise): a real `app.log` was
produced and inspected after driving the actual code paths -- OPML
import, library save/overwrite/delete, a real feed-hydration failure
through actual Qt threads, and five rapid-fire calls to
`_refresh_update_button` with a staged update already present, confirming
exactly one log line rather than one per tick.

---

## Up Next merged into the Transcribe tab (November 30, 2026)

Carries out item 3 of the owner direction above ("merge these into one
tab, upnext is just the que on the transcribe tab"). Up Next is no
longer a top-level tab -- `MainWindow._tabs` now has exactly three pages
(Transcribe / Podcasts / Library). The queue lives as a section on the
Transcribe tab's Intake page, below the logs row and above Recent
Transcripts.

- **One shared settings row**: `UpNextTab` no longer builds its own
  model/language/diarize combos. Its constructor now takes three
  required keyword-only getter callables -- `get_model_size`,
  `get_language`, `get_diarize` -- and `MainWindow` passes lambdas that
  read the Intake page's own `model_combo`/`language_combo`/
  `diarize_checkbox` live, at Start-Queue time. There is now exactly one
  place to set the model, language, or diarization for either a
  single-video transcription or a queued run -- they can no longer
  disagree.
- **Kept the module/class name** (`ui/up_next_tab.py`, `UpNextTab`)
  rather than renaming it to match its new role -- it still owns real,
  nontrivial logic (persistence, the worker thread, the table) that
  didn't change, and renaming would have touched `build.spec`'s
  hiddenimports and every reference below for no functional gain. The
  module docstring now explains the merge for whoever reads it next.
- **Naming consistency** (satisfies owner item 2's actual complaint,
  since the auto-start behavior itself was already correct): the
  queue's "Convert Queue" button is now "Start Queue", echoing "Start
  transcription" on the same page without claiming to be the same
  action -- one transcribes `self.video_path`, the other runs the
  queue.
- **Entry points updated**: Podcasts' "+ Up Next" button is now
  "+ Queue"; both `_on_podcast_queue_requested` and `_open_batch_setup`
  now call a new `MainWindow._show_queue()` (switches `self._tabs` to
  the Transcribe tab and `self._stack` to the Intake page) instead of
  switching to a tab that no longer exists.
- **Known tradeoff, not fixed here**: the queue section lives on the
  Intake page specifically, not the Studio page -- so if Studio is
  showing a transcript, checking the queue means clicking "New" first
  (which doesn't discard the Studio transcript's data, just navigates
  away from viewing it). Before this merge, Up Next was a sibling tab
  reachable with one click regardless of what Transcribe's internal
  Intake/Studio state was. Flagging this in case the owner wants the
  queue visible from both Intake and Studio later -- not changed now
  since it wasn't asked for and would mean relocating the
  model/language/diarize controls too (they currently live only on
  Intake).

**Verified** with a real offscreen Qt run (`QT_QPA_PLATFORM=offscreen`):
tab bar is exactly `["Transcribe", "Podcasts", "Library"]`; `up_next_tab`
is a real descendant of `_intake_page` in the widget tree; it carries no
`model_combo`/`language_combo`/`diarize_check` of its own; changing the
Intake page's model combo or diarize checkbox is immediately reflected
by the queue section's own getters; `_show_queue()` lands on the
Transcribe tab's Intake page; and an item added via `add_items()` shows
up in the table.

Task #21 (Library-only reopening -- owner item 4) is tracked separately
and not done yet.

---

## Transcript reopening consolidated to the Library tab only (November 30, 2026)

Carries out item 4 of the owner direction above ("Just Library -- one
place"). There is now exactly one way to reopen a saved transcript in
the whole app: the Library tab.

- **Removed the Intake page's "Recent transcripts" list** entirely --
  the `QListWidget`, its double-click handler
  (`_on_recent_double_clicked`), and `_refresh_recent_list()` (along with
  every call to it: on showing Intake, after a single transcription
  finishes, after a queue item changes). It was a second, narrower
  version of what the Library tab already does in full (search, export,
  delete), just capped at the 10 most recent entries.
- **Removed the queue section's "Open Transcript" button** and its
  handler `_on_open_transcript` (which also dropped `_selected_item()`,
  left with no other caller once that handler was gone). A finished
  queue item already gets a Library sidecar (`_on_item_finished` in
  `up_next_tab.py`, unchanged), so its transcript was always reachable
  from the Library tab too -- this just removes the second, narrower
  path to the same file.
- Cleaned up now-unused imports left behind by both removals:
  `QListWidget`/`QListWidgetItem` and the `list_library_entries` import
  in `main_window.py`; `QDesktopServices`/`QUrl` in `up_next_tab.py`.
- `MainWindow`'s and `UpNextTab`'s module docstrings updated to say
  reopening is Library-only now, so this doesn't get silently
  reintroduced by someone reading old comments.

**Verified** with a real offscreen Qt run: `MainWindow` has no
`recent_list`/`_refresh_recent_list`/`_on_recent_double_clicked`; the
queue section has no `open_button`/`_on_open_transcript`/
`_selected_item`; the Library tab's own `open_transcript_requested`
signal is still wired exactly as before; and the rest of the window
(tabs, queue section, Start Queue button) still builds and works,
confirmed by re-running the prior merge-verification script
unchanged.

This closes out both items from the owner's architectural direction
(tasks #20 and #21). The only outstanding item from that whole pass is
the known tradeoff flagged above -- the queue section isn't visible
while Studio is showing a transcript -- which wasn't asked for and is
left for the owner to weigh in on.

---

## Queue crash resilience: partial transcripts (November 30, 2026)

Picked as the single most important thing left to do, even though it
wasn't on this session's own list -- it's "approved follow-up #2" from
the prework notes further up, independently confirmed by reading
`core/queue_worker.py` directly: `_save_segments` only ever wrote to
disk once, at the very end of an item, after `transcribe_audio`/
`diarize_audio` fully returned. The single-video flow in
`ui/main_window.py` already autosaves after every segment
(`_on_segment_ready`); the queue never did. A crash, force-quit, or
power loss partway through a long item -- exactly the scenario an
unattended overnight queue run exists for -- used to lose everything
transcribed for that item, with nothing recoverable.

**Fix, in `core/queue_worker.py`:**
- `_process_one` now computes `<stem>.partial.txt` in the output folder
  before starting transcription, and passes a new `on_segment` callback
  into `transcribe_audio` (that function already supported one --
  `TranscriptionWorker` uses it for the exact same reason -- the queue
  worker just never passed one). The callback accumulates segments and
  rewrites the whole partial file on every single segment, the same
  full-rewrite tradeoff `_on_segment_ready` already makes ("transcripts
  are small enough that this stays cheap").
- On a normal successful save, `_cleanup_partial` deletes the partial
  file -- it's redundant once the real export exists.
- On a caught, clean failure (bad token, network error, etc.),
  `run()`'s except block now checks whether a partial survived and, if
  so, appends `(partial transcript saved: <path>)` to the error message
  that already shows up in the table's Status column and the summary
  dialog -- so the user doesn't have to go spelunking in the output
  folder to find it.
- On a cancel or a hard crash, nothing extra runs (there's no code left
  to run in a hard crash) -- the partial file sitting on disk already
  *is* the whole mechanism. That's deliberate: this is a safety net
  written incrementally as a side effect of transcribing, not something
  that depends on any cleanup code executing afterward.

**Verified** with a real (non-Qt-threaded, direct `run()` call) test
against the actual `QueueWorker`, monkeypatching `extract_audio`/
`transcribe_audio` to control the scenario precisely:
1. A transcription that calls `on_segment` twice with real `Segment`
   objects and then raises mid-run: `item_failed`'s message mentions
   the partial transcript, and the `.partial.txt` file on disk
   contains both segments that were transcribed before the failure.
2. A normal successful run: `item_finished` fires, the real `.txt` is
   saved, and the `.partial.txt` is gone (cleaned up).

Not done, and not asked for yet: the single-video flow doesn't need
this (already autosaves), and there's no UI surfacing of "a partial
transcript exists from a previous crash" beyond the error-message
breadcrumb above -- no scan-on-startup, no "resume from partial"
feature. Flagging in case the owner wants that built out later.

---

## First real-world bug reports after installing (November 30, 2026)

Sandy installed via `Install TranscriberGUI.bat` on a real Windows PC
and reported three issues with the queue section right after the
Up-Next-into-Transcribe-tab merge above. All three confirmed directly
(not just read-through) and fixed:

- **"The up next list is hard to see."** Confirmed with a real offscreen
  render at the app's default 900x700 size: the queue table was
  squeezed down to **72px tall (about one visible row)**, because the
  Intake page now stacks the drop zone, several option rows, the logs
  row, AND the whole queue section with no scrolling -- everything had
  to fit the window, so the table lost the competition for space. Fixed
  two ways: `_build_intake_page` now wraps its content in a
  `QScrollArea` (`setWidgetResizable(True)`, no frame) so nothing is
  forced to shrink below its natural size, and the queue table itself
  got `setMinimumHeight(220)` as a floor. Re-measured after the fix:
  table is 220px tall, about 6 rows visible without scrolling, confirmed
  with both a before/after screenshot and the same offscreen-geometry
  script.
- **"Can't delete anything from it."** There was `Clear Completed`
  (done/skipped only) but nothing for a single queued, failed, or
  cancelled row. Added a `Remove` button (`up_next_tab.py`, between Move
  Down and Start Queue) that deletes exactly the selected row,
  disabled under the same `not busy` rule as Move Up/Down/Retry --
  removing a not-yet-started queued item while the worker is mid-run
  wouldn't actually stop it from being processed anyway (the worker
  took its own snapshot of the queue at Start Queue time), so disabling
  avoids a confusing desync between the table and what's actually
  running.
- **"Allows duplicates from the same feed when it shouldn't."**
  `add_items()` never checked for an episode already in the list --
  clicking "+ Queue" twice, or "Queue Latest 3" overlapping a manual
  add, piled up the same episode more than once. `add_items()` now
  tracks every `audio_url_or_path` already in `self._items` (regardless
  of status -- a finished item's source still counts) and skips any
  incoming item whose source matches, including duplicates **within**
  the same incoming batch. Reports a status-line note when it skips
  anything. `main_window.py`'s `_on_podcast_queue_requested` now
  *appends* its own "no audio file" note to whatever's already on the
  status label instead of overwriting it, since both reasons can apply
  to the same batch.

**Verified**: a real offscreen Qt run confirmed the Remove button
deletes exactly the selected row and tracks selection state correctly;
a second run confirmed a duplicate `audio_url_or_path` is skipped both
across two `add_items()` calls and within a single call, regardless of
the existing item's status, while a genuinely new item still gets
added. Re-ran every prior verification script in this file (the tab
merge, the Library-only reopening, the partial-transcript crash test)
to confirm none of this broke anything already fixed this session.

---

## Voice-model download progress (November 30, 2026)

Approved follow-up #1, built at the owner's request (2026-11-30). A first
run used to sit silent for a full minute while faster-whisper's model
weights downloaded inside the `WhisperModel` constructor, which has no
progress hook -- the owner's own log showed exactly that gap.

- `core/engine.py` `transcribe_audio()` now pre-fetches the model with
  `huggingface_hub.snapshot_download(f"Systran/faster-whisper-{model_size}")`
  before constructing `WhisperModel`, but only when an `on_progress`
  callback is wired (both call paths -- single and queue -- wire one, so
  the status label counts up on either). The snapshot uses the same HF
  cache the constructor reads, so a pre-fetched model is found locally
  and NOT re-downloaded.
- The progress hook is a tiny tqdm stand-in (`_ModelDownloadProgress`
  in the same file): only the methods huggingface_hub actually calls on
  a custom `tqdm_class`, verified against the 2.5.0 wheel's
  `_snapshot_download` / `utils/tqdm` code -- `__init__` with
  total/desc/... kwargs, `update(n)`, `refresh()`, `set_description()`,
  `set_description_str()`, `close()`, and direct assignment to `.total`
  (the aggregate-bar code adds each file's size to the parent bars'
  totals). Percent is shared across the transfer and reconstruction bars
  (one lock, one last-percent) so the display only ever climbs, and
  only reports when `update()` is actually called with n > 0 -- a cached
  model transfers nothing and shows no download message at all.
- Failures raise exactly as a constructor failure would, and the
  existing callers handle them the same way (item failed / error popup)
  -- nothing is swallowed.

**Verified** with a scratch test (not committed): stubbed
`huggingface_hub` mimicking the real 2.5.0 aggregate-bar protocol
(two bars, totals grown per file, updates from two threads) plus a
stubbed `faster_whisper`. Four cases pass: a fresh download reports
10%..100% monotonically and `snapshot_download` is called with
`Systran/faster-whisper-tiny` before `WhisperModel` is constructed; a
cached model (no bytes transferred) emits no download message; with no
`on_progress` the prefetch is skipped entirely; a prefetch failure
raises for the callers to handle. `py_compile` clean on `engine.py`.
Not verified here: a real first-run download on Windows (no
faster-whisper on this VM) -- the first real proof is the status label
counting up on Trenton's PC when a model downloads.

---

## Queue pause button (November 30, 2026)

Approved follow-up #5, built at the owner's request (2026-11-30). Until
now the queue only had Stop, and Stop strands the running item (review
issue 8) -- there was no way to simply hold the queue and come back to
it.

- `core/queue_worker.py`: `QueueWorker` gained `_pause_requested` plus
  `request_pause()` / `request_resume()` and a `paused` signal. In
  `run()`'s item loop, after the cancel check and before each item, a
  pause request emits `paused` and waits in a `QThread.msleep(200)`
  loop that keeps checking `_cancel_requested` -- Stop still works
  while paused, and the queue ends instead of starting the next item.
  Pause takes effect BETWEEN items only: transcription itself is a
  blocking call and cannot pause mid-item, and the button tooltip says
  so. No new thread or worker -- the same worker just waits. `request_cancel`
  is never reused for pause.
- `ui/up_next_tab.py`: a "Pause" button sits next to Stop in the
  buttons row, visible only while the queue is busy (same rule as
  Stop). Pressing it swaps its text to "Resume"; the worker's `paused`
  signal (real bound method, `sender()` identity guard, same pattern
  as every other worker signal) sets the status line to "Paused --
  press Resume to continue." If the user hits Resume before the worker
  reaches the next item boundary, the wait never happens and the stale
  signal is ignored. Queue end / cancel / force-stop resets the button
  (hidden, text back to "Pause").
- The stranded-item fix from the prework (reset "running" to
  "cancelled" in `_on_queue_cancelled`) was already in place from the
  deep-review pass -- verified in the live code, not redone here.

**Verified** with a scratch test (not committed): stubbed Qt signals
plus the REAL `QueueWorker` driven on a thread with two file items and
a fake 0.4 s transcription. Three cases pass: pause during item 1 --
the `paused` signal fires, item 2 does not start while paused, Resume
lets it run and both finish "done"; Stop while paused -- the queue ends
promptly with `cancelled`, item 2 stays "queued", thread exits; no
pause requested -- the queue runs straight through. `py_compile` clean
on both touched files. Not verified here: the button itself on a real
Qt run (no PySide6 on this VM) -- the first real proof is pressing
Pause on Trenton's PC.

---

## Check all feeds for new episodes (November 30, 2026)

Approved follow-up #6, built at the owner's request (2026-11-30). Feeds
only ever loaded when clicked individually -- there was no "check all my
shows" button.

- `ui/podcasts_tab.py`: a "Check for new episodes" button sits beside
  Import File / Add RSS URL. On click it snapshots each loaded feed's
  episode audio URLs (the stable identity -- guid falls back to the
  audio URL in `core/podcasts.py`), then rehydrates every subscribed
  feed. As feeds reload, new audio URLs are diffed against the snapshot
  and counted per show; the status line ends with one summary, e.g.
  "3 new episodes: 2 new in X, 1 new in Y", or "No new episodes", with
  "(N feeds failed to load)" appended when any feed fails. A feed that
  never loaded before has no baseline -- a first load is not counted as
  new. The button disables while any hydration runs (a press then
  would be silently dropped by `_start_hydration`'s guard) and
  re-enables when it finishes.
- Ordering fix from the prework (review issue 7's shape): the show /
  episode lists used to rebuild on EVERY feed load, so a 20-feed
  refresh rebuilt them 20 times on the GUI thread. `_start_hydration`
  now defers `_refresh_show_list()` for the whole hydration -- per-feed
  loads only record results -- and `_on_hydration_thread_finished`
  rebuilds the lists once at the end. This applies to every hydration
  (launch, subscribe, import, retry, check-all), not just check-all.
  `stop_background_work` clears the deferral flag too, since a
  terminated thread never fires its finished signal.

**Verified** with a scratch test (not committed): stubbed Qt (signals
with working `sender()`, real threads) running the REAL `PodcastsTab`
against fake feeds. Four cases pass: a feed gaining one episode reports
"1 new episode: 1 new in Show A" while a never-loaded feed is not
counted, the show list rebuilds exactly once for a 3-feed hydration,
and the button is disabled mid-run; a second press with nothing new
says "No new episodes"; a failing feed adds "(1 feed failed to load)";
no subscriptions says "No feeds subscribed yet". `py_compile` clean.
Not verified here: a real multi-feed refresh on Windows (no PySide6
on this VM) -- the first real proof is the button on Trenton's PC.

---

## Keep downloaded audio so retries don't re-download (November 30, 2026)

Approved follow-up #7, built at the owner's request (2026-11-30). The
queue used to download URL audio into a `TemporaryDirectory` that was
deleted when the item finished or failed, so retrying a failed 3-hour
podcast re-downloaded all 3 hours.

- `core/queue_worker.py`: URL audio now downloads into a persistent
  cache dir, `AUTOSAVE_BASE / "audio-cache"` (next to the Library and
  the queue file -- no new location invented). No extract_info guard
  was needed: verified directly against real yt-dlp (2026.11.23) and
  its source that an existing output file is skipped by default
  (`existing_video_file` / `report_file_already_downloaded`, no
  `dl()` call), and a scratch test against a local HTTP server
  confirmed the second run leaves the cached file's mtime untouched
  and reports no download progress. The WAV byproduct
  `extract_audio()` writes into the cache dir is still removed after
  use; only the raw download is kept.
- Cache policy (chosen: age-based, not size-based): `_prune_audio_cache()`
  runs once when a queue starts and deletes cached files older than 30
  days. A dozen 3-hour podcast audios is several GB, so skipping a
  policy was not an option; 30 days is predictable and needs no
  disk-size bookkeeping. Pruning never raises -- a cache problem must
  never stop a queue.
- Side benefit (not built here, noted for later): a kept audio file is
  what review item 3 needs -- Studio playback for URL transcripts --
  this change unblocks it.

**Verified** with a scratch test (not committed): real yt-dlp + the
REAL `QueueWorker` against a local HTTP server serving a 3 s mp3, with
transcription faked to fail once then succeed. Run 1 (fail): the raw
download lands in the cache and the WAV byproduct is cleaned; run 2
(retry): the item finishes "done" with the cached file's mtime
unchanged and no yt-dlp download progress; a 40-day-old file is pruned
at queue start while a fresh one is kept. The item-2 pause test was
re-run against the updated worker (all three cases pass). `py_compile`
clean. Not verified here: a real multi-hour retry on Windows (no
PySide6 on this VM) -- the first real proof is a retry on Trenton's PC
not re-downloading.

---

## v1.0.4 release (November 30, 2026)

Tag `v1.0.4` at main HEAD `c07876fc8af2`, built by the tag workflow
(run 46451347115, success, ~8 min). Release published 2026-11-30
15:39 UTC, asset `TranscriberGUI-windows.zip` 441,048,208 bytes,
download link returns HTTP 200.

Contents vs v1.0.3 (22 commits): the four approved follow-ups built
this session (model-download progress, queue pause, check-all-feeds,
audio cache) plus everything already in main -- the overnight UI
review fixes, the tab merge, Library-only reopening, partial
transcripts on queue crash, the three first-install queue fixes, and
the small-download setup file. `version.json` in the bundle carries
tag `v1.0.4`, so Check for updates in v1.0.3 will offer this as an
update and install it with the full-auto updater.

Not verified here: launching the built exe (no Windows on this VM) --
the first real proof is Trenton downloading v1.0.4 and running it.

---

## Transcribe tab cleanup (November 30, 2026)

Owner picked all six ideas from the first-tab review. Three files changed
(`ui/settings_dialog.py` new, `ui/main_window.py`, `ui/up_next_tab.py`).

1. Logs row moved out of the Transcribe tab into a new Settings dialog
   (Settings... button in the Intake row). Same behavior, same wording:
   token saves on Enter/focus-out and the field clears, "Send logs now"
   sends, status line says whether a token is saved. Auto-send on close
   / crash is untouched (still in `MainWindow.closeEvent`).
2. The chosen file name now shows inside the drop zone itself
   (`DropZone.set_selected` / `show_empty`); the "No file selected" label
   row is gone. Browse stays, right-aligned in that row.
3. A second Start button sits next to the file choice on the Intake page.
   Both Start buttons call `_start_transcription` and share one enabled
   state via `_set_start_enabled` (the four old direct `setEnabled`
   sites now go through it).
4. Empty queue collapses to one line ("Queue is empty — add a video
   above, or queue episodes from Podcasts."). The table and its buttons
   hide until the first item lands; toggled in `UpNextTab._refresh_table`,
   which is the single choke point for queue changes.
5. "Check for updates" moved out of the Intake action row to the bottom
   status row, beside the status label. Same button, same handlers.
6. Look: drop zone border is a solid hairline (`#334155`) instead of
   dashed; Intake page spacing is an even 10px; Queue label is 2pt larger.

Verification: `py_compile` clean on all three files. Launched the real
app offscreen here (PySide6 installed in a scratch venv for this) and
screenshotted it: empty state, file-picked state (name in the drop zone,
both Start buttons enabled), queued-item state (table back), and the
Settings dialog -- all as designed. First real proof is still Trenton
running it on his PC; these changes are in main only, not in any
release yet (v1.0.4 predates them).

---

## Chrome extension (added December 5, 2026)

`chrome-extension/` holds a separate, much slimmer, YouTube-only Chrome
extension (Manifest V3), at the owner's request: "a much more simpler and
slimmed down version that only works with youtube", built in a new folder
inside this repo, to be published on the Chrome Web Store. It shares no
code at runtime with the desktop app -- it is plain JavaScript; only the
caption-parsing rules (duplicate-line cleanup, 3000-segment breaker) and
the .txt/.srt formats were ported. Captions only: no Whisper, no speaker
labels, no Facebook, no podcasts. Export is .txt and .srt (no .docx --
the owner didn't ask for it).

- How it fetches: the service worker asks YouTube's player API as the
  ANDROID client (version in `ANDROID_VERSION`, background.js), then
  downloads the chosen track with `fmt=json3`. A session DNR rule strips
  the chrome-extension Origin (YouTube 403s it) and sets the Android UA,
  scoped by `initiatorDomains` to the extension's own requests. No
  cookies (`credentials: "omit"`). Fallback: content.js clicks YouTube's
  "Show transcript" panel and reads the segments (2026 and legacy
  markup), then closes it.
- Why not the page's own caption URLs: as of 2025-2026 YouTube's web
  timedtext URLs need a `pot` (proof-of-origin) token and return an empty
  200 without it; `get_transcript` returns 400. Both were ruled out.
- Verified: 10 Node unit tests (`npm test` in chrome-extension/); the
  real extension in headless Chrome against a faked YouTube (direct path,
  language switch, click-to-seek, playing-line highlight, search, the
  transcript-panel fallback, zero console errors); and real outgoing
  headers through a local HTTPS server standing in for www.youtube.com
  (Origin removed, Android UA set, no cookies, page traffic untouched,
  non-YouTube caption URLs refused). NOT verified against real YouTube:
  the build sandbox blocks youtube.com. First real check: load unpacked
  and open a captioned video.
- Packaging: `npm run zip` locally, or the `Chrome extension` workflow
  uploads the zip as an artifact on every push touching the folder.
  Listing text, permission justifications and privacy policy are in
  `STORE_LISTING.md` / `PRIVACY.md`; screenshots in `store/`.
- The exe workflow's path filter (`**.py`, etc.) does not match anything
  in the extension folder -- keep it that way (no .py files there), or
  every extension change rebuilds the 440 MB exe.

### Extension v1.1.0 (December 5, 2026)

Three owner requests, same day. Constraint from the owner: nothing that
draws extra Web Store review, so no `<all_urls>` / broad host access.

- **Captions over a fullscreen game** (`overlay.js`): the owner plays a
  fullscreen game in one tab with a video in another. A `commands`
  shortcut (`toggle-overlay`, Alt+Shift+C) grants `activeTab` on the
  game tab; background injects `overlay.js` with `scripting`. It's a
  `popover="manual"` element (top layer) and re-shows itself on
  `fullscreenchange`, so it stays above element fullscreen (verified by
  screenshot over a fullscreened canvas; note `elementFromPoint` did NOT
  report it on top in headless even though it rendered on top -- don't
  trust that check). Text comes over a port from the worker, which polls
  the YouTube tab's position every 300 ms and uses `lineAt()`. Draggable,
  text size +/-, both saved. Shortcut press can't work on chrome:// or
  the Web Store (badge "!" then).
- **Which tab to follow** (`pickSource` in background.js), shared by panel
  and overlay: pinned (panel dropdown) > the panel window's active tab if
  it's a video > playing (content.js reports play/pause; newest start
  wins; kept in `storage.session`) > most recently used video tab.
- **Player controls** in the panel (play/pause, +/-10 s, mute, volume),
  shown only when the followed video isn't the active tab. Sent to
  content.js as `control` messages; it drives the `<video>` element.
- Verified in headless Chrome with a fake game page and two fake YouTube
  tabs (real audio file for play/pause/volume/mute). The +10 s step reset
  to 0 there only because the fake server lacks range requests; the same
  `currentTime` assignment passed in the click-to-seek test. Still not
  run against real YouTube.

---

## This Week tab: get this week's episodes as text (December 14, 2026)

Owner goal: "get every podcast episode I missed this week, as text".
YouTube transcript first, audio transcription only as the fallback.
Mockup v1 (one button) was rejected as too basic; v2 approved. Tabs are
now This Week (first, shown at launch) / Transcribe / Shows (the old
Podcasts tab, renamed) / Library.

- `core/weekly.py`: show links (`%APPDATA%\TranscriberGUI\show_links.json`,
  feed URL -> YouTube channel, plus an `always_audio` flag), per-episode
  overrides (`match_overrides.json`), `recent_episodes`, fuzzy matching
  (title tokens + SequenceMatcher, show name ignored, different episode
  numbers never match, date within 3 days, length checked so clips are
  flagged "check" or left unmatched), `rank_candidates` (top 3 with a
  plain reason, for Fix match), `collect_week` (one bad feed or channel
  never stops the rest), `suggest_channels` (ytsearch, a guess only).
  Channel listing uses yt-dlp flat extraction with
  `youtubetab:approximate_date` -- without it flat entries have no date.
- `core/queue_worker.py`: an item carrying the `youtube_url` key is a
  weekly item -- pulls that video's captions first (4 s gap between
  pulls, one 20 s retry on HTTP 429), else transcribes the RSS audio;
  emits `item_method(id, "youtube"|"audio")`. Items without the key
  behave exactly as before.
- `ui/this_week_tab.py`: filters (7/14/30 days, show, done, search),
  checkbox per episode, Good/Check/Audio tag, "Get N selected", click a
  row for EpisodeDialog (Fix match: candidates, paste link, use audio,
  always audio for show; Transcript: read, Copy, Save .txt), "Link
  shows..." (ShowLinksDialog with Find). Done state persists in
  `AUTOSAVE_BASE/this_week_state.json`; text goes to
  `AUTOSAVE_BASE/This Week/*.txt` and a Library sidecar. Same thread
  rules as the queue (sender() guards, no wait()/disconnect()).
- `tools/match_test.py`: read-only proof run on real feeds.

**Verified on real data** (owner's PC DESKTOP-MUC3624, 2026-12-14):
Huberman Lab 2/2 episodes matched to the right videos (same date,
lengths within seconds); the Menon episode's YouTube transcript came
back in full (648 lines). One other video's caption file got HTTP 429
repeatedly -- that is why the retry + audio fallback exist. The Daily:
no channel found by search, so it needs linking by hand or uses audio.
That PC had no Scribe before this; it was installed there as a git
clone in C:\src\transcriber-gui with .venv (Python 3.13, no speaker ID)
and a desktop shortcut.
**Verified offscreen here**: the whole tab with stubbed feeds/YouTube
(load, uncheck, run 4 items: 2 YouTube + 2 audio, state + Library
saved, refresh keeps done state, Fix match choice, Link shows save).
Not yet run in the real GUI on Windows.

### Feed cache (December 14, 2026)

Owner asked whether feeds reload everything every time: they did -- every
feed downloaded and re-parsed in full on every check, twice at launch
(Shows tab and This Week each fetched everything), one at a time, with
no compression. Now (`core/podcasts.py`): an in-process memo (10 min,
per-URL lock so both tabs share one download), a disk cache in
`%APPDATA%\TranscriberGUI\feed-cache` (gzip body + ETag/Last-Modified,
conditional GET, 304 = reuse), offline/HTTP-error fallback to the cached
copy, `Accept-Encoding: gzip`, and `fetch_many` (6 feeds at once) used by
both tabs. Refresh buttons ("Check for new episodes", "Check feeds",
Retry) pass `force=True`: skip the memo, still conditional. Verified with
a local server: 2 simultaneous callers -> 1 request; 304 path; changed
feed picked up; server down -> cached copy; new feed down -> error; 6
feeds in parallel ~0.3 s; real MainWindow offscreen launch made 3
requests for 3 feeds (was 6) and check-all still reports new episodes.
