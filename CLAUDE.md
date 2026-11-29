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
