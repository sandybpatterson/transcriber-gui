# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build config for TranscriberGUI -> Windows .exe (one-folder bundle).

Build it on a Windows machine (PyInstaller doesn't cross-compile), or let the
GitHub Actions workflow (.github/workflows/build-exe.yml) build it on every
push to main:
    pip install pyinstaller && pyinstaller build.spec
The bundle lands in dist/TranscriberGUI/ -- double-click TranscriberGUI.exe
inside it. Zip that folder to share it.

Notes:
- Analysis follows the static imports from main.py, so the redesign modules
  (ui/dark_style, ui/podcasts_tab, ui/up_next_tab, ui/library_tab,
  core/podcasts, core/library, core/queue_worker) are collected automatically.
  faster_whisper and pyannote.audio stay in hiddenimports because they are
  only ever imported lazily / dynamically.
- The app icon is bundled as data (main.py already looks for assets/icon.ico).
- The bundle is BIG (torch comes in with pyannote.audio for diarization) --
  expect roughly 1-2 GB unpacked. That is the price of offline diarization.
- Check for updates (core/updater.py) works in this build too, by a
  different route than the git pull source installs use: it downloads the
  newest release zip, stages it next to the app, and swaps the folders
  over with a batch script after the app quits (Windows locks the
  running exe, so the app can never overwrite itself). The bundle
  carries a version.json stamp (written by the CI workflow) so the app
  knows what it is; a local build without version.json reports its
  version as unknown and is always offered the newest release.
"""

block_cipher = None

import os
from PyInstaller.utils.hooks import collect_data_files

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=[("assets/icon.ico", "assets")]
    + ([("version.json", ".")] if os.path.exists("version.json") else [])
    # faster-whisper ships a data file the transcriber needs at runtime:
    # assets/silero_vad_v6.onnx (the VAD model, loaded when vad_filter=True
    # in engine.py). hiddenimports only pulls in the Python code -- without
    # this, the frozen app downloads the model fine, starts transcribing,
    # then dies with NoSuchFile when VAD initialises. That is exactly what
    # happened on the first real queue run (Nov 29, 2026).
    + collect_data_files("faster_whisper"),
    hiddenimports=[
        "faster_whisper",
        "pyannote.audio",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TranscriberGUI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="TranscriberGUI",
)
