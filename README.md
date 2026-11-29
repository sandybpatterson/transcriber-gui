# TranscriberGUI

A Windows desktop app that converts video files into text transcripts using
a local, free AI speech-to-text model
([faster-whisper](https://github.com/SYSTRAN/faster-whisper), a
CTranslate2-based reimplementation of OpenAI's Whisper). Runs entirely
offline — no cloud API costs, no privacy concerns.

Drop in a video, pick a model size, and get a searchable, editable,
timestamped transcript you can export as plain text, subtitles, or a
formatted Word document. An optional speaker-diarization pass (via
[pyannote.audio](https://github.com/pyannote/pyannote-audio)) labels who
said what.

## Screenshot

*(coming soon)*

## Features

- Drag-and-drop or browse to select a video (`.mp4`, `.mov`, `.mkv`, `.avi`)
- Or paste a video URL — YouTube, Facebook (watch, reels, Page videos,
  `fb.watch` links), or anything else `yt-dlp` supports — one at a time or
  as a batch of many. Audio only is fetched, never the full video
- Uses a video's existing captions when it has them (fastest), falling
  back to Whisper when it doesn't
- Optional sign-in for private videos (most Facebook videos outside public
  Pages need it): reuse your Firefox login, or point at an exported
  `cookies.txt` (Chrome and Edge lock their cookies on Windows, so use the
  file option with those)
- Audio extraction via `ffmpeg` (fetched automatically on first run — no
  need to have it on your `PATH`)
- Transcription via `faster-whisper`, with a choice of model size
  (`tiny` / `base` / `small` / `medium` / `large-v3-turbo`) and language
  auto-detection
- Transcription runs on a background thread, so the UI never freezes, and
  shows live progress, with a Cancel button to stop a run in progress
- Scrollable, searchable, editable transcript panel with timestamps
- Export to `.txt` (plain), `.srt` (subtitles), or `.docx` (formatted
  document)
- Optional speaker diarization (checkbox) to label speakers in the output

## Download the .exe (no Python needed)

Every push to `main` builds a Windows `.exe` automatically. Grab the latest
`TranscriberGUI-windows.zip` under **Actions** → the newest run → **Artifacts**
(a tagged release like `v1.2.3` also has the same zip attached on the
[Releases](../../releases) page). Unzip it and double-click
`TranscriberGUI.exe` inside the `TranscriberGUI` folder. The download is big
(roughly 1–2 GB unpacked) because offline speaker diarization needs PyTorch.
From v1.0.1 on, the exe updates itself: **Check for updates** in the app
downloads the newest release and installs it when you restart. (v1.0.0
predates that, so a v1.0.0 copy needs one manual download first.)

If something goes wrong, the app can send its log to this repo: paste a
GitHub token (Contents read/write on this repo only) into the "Send logs to
GitHub" row on the Transcribe tab, and it uploads `app.log` whenever the app
closes or crashes, or when you press "Send logs now". The log itself lives at
`%APPDATA%\TranscriberGUI\app.log`. The repo is public, so sent logs are
publicly readable.

## Small download (setup file, recommended if the .exe is too big)

Download the source zip (under 1 MB), unzip it, and double-click
`Install TranscriberGUI.bat`. It checks for what the app needs and installs
only what is missing: Python 3.11+ (it uses a good one already on your PC,
or downloads 3.12.8 into the app folder if you don't have one), the app's
libraries into a private `.venv` folder, and — only if you say yes —
speaker identification (pyannote + torch, about 2 GB). It asks before
making a desktop shortcut, then starts the app. Re-running it is safe: it
skips anything already installed.

## Setup

Requires Python 3.11+.

```bash
git clone https://github.com/sandybpatterson/transcriber-gui.git
cd transcriber-gui
python -m venv venv
venv\Scripts\activate        # Windows
pip install -r requirements.txt
python main.py
```

`ffmpeg` does not need to be installed separately — it is fetched
automatically the first time the app extracts audio from a video.

Speaker diarization uses a gated Hugging Face model
(`pyannote/speaker-diarization-3.1`). To use it, accept the model's terms on
Hugging Face and set the `HF_TOKEN` environment variable to an access token
before checking the diarization box.

## Building a standalone .exe

```bash
pip install pyinstaller
pyinstaller build.spec
```

The finished executable lands in `dist/TranscriberGUI/`. The same build runs
automatically on GitHub Actions for every push to `main` (see above).

## Project layout

```
transcriber-gui/
├── main.py                 # entry point, launches QApplication
├── ui/
│   ├── main_window.py       # file picker, model/language dropdowns, start button, progress bar
│   └── results_view.py      # timestamped transcript panel, search, export buttons
├── core/
│   ├── engine.py            # ffmpeg extraction + faster-whisper, run in a QThread worker
│   └── diarization.py       # optional pyannote speaker-labeling pass
├── exporters.py             # writes .txt, .srt, .docx from transcript data
├── requirements.txt
└── build.spec               # PyInstaller config
```

## License

MIT — see [LICENSE](LICENSE).
