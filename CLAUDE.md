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

Remaining one-liners (queue progress percent/count, the "Watch YouTube
Channels" label, the pre-1970 date crash) and the tab merge (items 3-4
above) are tracked separately below as they're picked up.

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
