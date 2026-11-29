"""Self-update from GitHub.

Two installs, two mechanisms (same "Check for updates" button):
- Source install (a git clone, the desktop shortcut uses its venv):
  "updating" is a fast-forward `git pull` of origin -- no installer, no
  download step.
- Frozen exe (PyInstaller one-folder bundle): there is no git repo inside
  the bundle, so updating means downloading the newest release zip,
  extracting it next to the running app, and swapping the folders over
  with a small batch script that runs after the app quits. Windows locks
  the running exe, so the app can never overwrite itself while it runs --
  the swap has to happen from outside, after exit.

User data is never touched by the swap: autosaves, the Library and the
Up Next queue live in ~/Documents/TranscriberGUI Autosaves, and settings
live in QSettings (the registry on Windows). The app folder holds only
the bundle itself. One exception: imageio-ffmpeg downloads its ffmpeg
binary into the bundle on first use, so an updated copy re-downloads
ffmpeg the first time it transcribes -- a minute, not data loss.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, Signal

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

REPO = "sandybpatterson/transcriber-gui"
RELEASE_ASSET = "TranscriberGUI-windows.zip"
STAGING_DIR_NAME = "TranscriberGUI-update-staging"
BACKUP_DIR_NAME = "TranscriberGUI-old"
UPDATE_BAT_NAME = "TranscriberGUI-update.bat"
PENDING_FILE_NAME = "TranscriberGUI-update-pending.json"


class UpdateError(Exception):
    """An update step failed in a way the user should be told about."""


def is_frozen() -> bool:
    """True when running from the PyInstaller bundle (no git repo)."""
    return bool(getattr(sys, "frozen", False))


# ----------------------------------------------------------------------
# Git path (source installs)
# ----------------------------------------------------------------------

@dataclass
class UpdateInfo:
    current: str
    latest: str
    # One "abc1234 Commit subject" line per new commit, newest first.
    commits: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return bool(self.commits)


def _git(*args: str, timeout: int = 60) -> str:
    git = shutil.which("git")
    if git is None:
        raise UpdateError("Git isn't installed (or isn't on PATH), so Scribe can't update itself.")
    try:
        result = subprocess.run(
            [git, *args], cwd=APP_DIR, capture_output=True, text=True,
            timeout=timeout, creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"git {args[0]} timed out -- check the internet connection.") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise UpdateError(f"git {' '.join(args)} failed:\n{detail}")
    return result.stdout.strip()


def local_release_version() -> dict | None:
    """{"tag": "v1.0.1"|None, "sha": "..."} from version.json, or None.

    The CI build writes version.json into the bundle (see
    .github/workflows/build-exe.yml); a source checkout normally has no
    such file, which is how the app knows to use the git path instead.
    """
    try:
        data = json.loads((APP_DIR / "version.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {"tag": data.get("tag"), "sha": data.get("sha") or ""}


def current_version() -> str:
    """Short commit hash of what's running, or the release tag in the exe.

    Used for the window title ("Scribe (v1.0.1)"). Returns "" when it
    can't be read.
    """
    if is_frozen():
        local = local_release_version()
        if local:
            return local.get("tag") or (local.get("sha") or "")[:7]
        return ""
    try:
        return _git("rev-parse", "--short", "HEAD", timeout=10)
    except UpdateError:
        return ""


def _upstream() -> str:
    try:
        return _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", timeout=10)
    except UpdateError:
        return "origin/main"


def check_for_update() -> UpdateInfo:
    _git("fetch", "--quiet", "origin")
    upstream = _upstream()
    log = _git("log", "--format=%h %s", f"HEAD..{upstream}")
    return UpdateInfo(
        current=_git("rev-parse", "--short", "HEAD"),
        latest=_git("rev-parse", "--short", upstream),
        commits=[line for line in log.splitlines() if line.strip()],
    )


def apply_update() -> bool:
    """Fast-forward to the latest commit. Returns True if dependencies were
    (re)installed because requirements.txt changed."""
    # Refuse rather than merge or stash: a local edit here means someone is
    # working on the code in this folder, and an update should never be
    # the thing that tangles that work up.
    if _git("status", "--porcelain", "--untracked-files=no"):
        raise UpdateError(
            "This copy of Scribe has local code changes that aren't on GitHub yet.\n"
            "Commit and push them (or undo them) first, then update."
        )
    before = _git("rev-parse", "HEAD")
    _git("pull", "--ff-only", "--quiet", timeout=120)
    changed = _git("diff", "--name-only", before, "HEAD").splitlines()
    logger.info("Updated %s -> %s (%d files)", before[:7], current_version(), len(changed))
    if "requirements.txt" in changed:
        _install_requirements()
        return True
    return False


def _console_python() -> str:
    # sys.executable is pythonw.exe when launched from the shortcut; pip
    # works with either, but python.exe next to it is the conventional one.
    exe = Path(sys.executable)
    candidate = exe.with_name("python.exe")
    return str(candidate if candidate.exists() else exe)


def _install_requirements() -> None:
    try:
        result = subprocess.run(
            [_console_python(), "-m", "pip", "install", "-r", "requirements.txt"],
            cwd=APP_DIR, capture_output=True, text=True, timeout=1800,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("Installing the new requirements took too long and was stopped.") from exc
    if result.returncode != 0:
        raise UpdateError(
            "The code updated, but installing its new requirements failed:\n"
            + (result.stderr or result.stdout).strip()[-1500:]
        )


def restart() -> None:
    """Launch a fresh copy of the app. The caller quits the current one."""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(
        [sys.executable, str(APP_DIR / "main.py")], cwd=APP_DIR,
        creationflags=flags, close_fds=True, env=os.environ.copy(),
    )


# ----------------------------------------------------------------------
# Release path (frozen exe)
# ----------------------------------------------------------------------

@dataclass
class ReleaseInfo:
    current: str      # local tag, short sha, or "unknown"
    latest: str       # newest release tag, e.g. "v1.0.1"
    download_url: str
    size_bytes: int
    available: bool   # False when the local tag OR commit matches the release


@dataclass
class StagedUpdate:
    tag: str
    bat_path: Path


def _github_get(url: str):
    """One unauthenticated GitHub API read (the repo is public)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": "TranscriberGUI-updater",
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("No release found on GitHub yet.") from exc
        if exc.code == 403:
            raise UpdateError("GitHub refused the update check (rate limit). Try again later.") from exc
        raise UpdateError(f"GitHub answered with an error ({exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError("Couldn't reach GitHub to check for updates. Check the internet connection.") from exc


def _release_commit_sha(tag: str) -> str:
    """Commit the release tag points at ("" when it can't be resolved).

    Best-effort only: the tag-name comparison still works without it.
    """
    try:
        ref = _github_get(f"https://api.github.com/repos/{REPO}/git/ref/tags/{tag}")
        obj = ref.get("object", {})
        sha = obj.get("sha", "")
        if obj.get("type") == "tag" and sha:
            tag_obj = _github_get(f"https://api.github.com/repos/{REPO}/git/tags/{sha}")
            sha = tag_obj.get("object", {}).get("sha", "") or sha
        return sha
    except UpdateError:
        return ""


def check_for_release_update() -> ReleaseInfo:
    """Newest release vs what's running. Never guesses: a missing local
    version (a hand-built exe with no version.json) counts as unknown,
    and unknown is offered the update."""
    local = local_release_version()
    rel = _github_get(f"https://api.github.com/repos/{REPO}/releases/latest")
    tag = rel.get("tag_name") or ""
    if not tag:
        raise UpdateError("GitHub didn't return a release version.")
    asset = next(
        (a for a in rel.get("assets", []) if a.get("name") == RELEASE_ASSET),
        None,
    )
    if asset is None or not asset.get("browser_download_url"):
        raise UpdateError(f"The latest release ({tag}) has no {RELEASE_ASSET} file yet.")
    size = int(asset.get("size") or 0)
    sha = _release_commit_sha(tag)
    current = (local or {}).get("tag") or ((local or {}).get("sha") or "")[:7] or "unknown"
    # Up to date when EITHER the tag or the commit matches -- a release
    # build and a source build of the same commit are the same version.
    available = not (
        (local and local.get("tag") and local["tag"] == tag)
        or (local and local.get("sha") and sha and local["sha"] == sha)
    )
    return ReleaseInfo(
        current=current,
        latest=tag,
        download_url=asset["browser_download_url"],
        size_bytes=size,
        available=available,
    )


def download_release(url: str, dest: Path, size: int, on_progress=None) -> None:
    """Download the release zip, chunked, with progress. A failed or
    short download leaves no partial file behind."""
    req = urllib.request.Request(url, headers={"User-Agent": "TranscriberGUI-updater"})
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError("Couldn't reach GitHub to download the update. Check the internet connection.") from exc
    total = size or int(resp.headers.get("Content-Length") or 0)
    downloaded = 0
    try:
        with resp, open(dest, "wb") as fh:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if on_progress is not None:
                    on_progress(downloaded, total)
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        _unlink_quietly(dest)
        raise UpdateError(f"The update download failed ({exc}). Nothing was installed.") from exc
    if total and downloaded != total:
        _unlink_quietly(dest)
        raise UpdateError("The update download stopped short -- nothing was installed. Try again.")
    if not zipfile.is_zipfile(dest):
        _unlink_quietly(dest)
        raise UpdateError("The downloaded file isn't a valid update -- nothing was installed. Try again.")


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _staging_dir() -> Path:
    return APP_DIR.parent / STAGING_DIR_NAME


def _update_script(app_dir: Path, staging: Path) -> str:
    """The batch file that swaps the folders after the app quits.

    It waits for TranscriberGUI.exe to exit (up to 2 minutes), moves the
    old app aside as a backup, moves the new one in, launches it, then
    cleans up staging and itself. Every step checks its own result: a
    failed move rolls back instead of leaving a half-installed app. It
    writes a short log next to itself in %TEMP% so a failed update can
    be diagnosed (TranscriberGUI-update.log).
    """
    log = str(Path(tempfile.gettempdir()) / "TranscriberGUI-update.log")
    pending = str(Path(tempfile.gettempdir()) / PENDING_FILE_NAME)
    return f"""@echo off
setlocal
set "LOG={log}"
set "APP={app_dir}"
set "STAGING={staging}"
set "BACKUP={app_dir.parent / BACKUP_DIR_NAME}"
set "NEWAPP={staging / 'TranscriberGUI'}"
set "PENDING={pending}"
set "EXE=TranscriberGUI.exe"
echo [%DATE% %TIME%] Starting update >> "%LOG%"
set /a tries=0
:wait
tasklist /FI "IMAGENAME eq %EXE%" 2>nul | find /I "%EXE%" >nul
if errorlevel 1 goto stopped
set /a tries+=1
if %tries% gtr 120 (
  echo [%DATE% %TIME%] Timed out waiting for the app to close >> "%LOG%"
  exit /b 1
)
timeout /t 1 /nobreak >nul
goto wait
:stopped
if not exist "%NEWAPP%\\%EXE%" (
  echo [%DATE% %TIME%] New app missing, aborting >> "%LOG%"
  exit /b 1
)
if exist "%BACKUP%" rmdir /S /Q "%BACKUP%"
move "%APP%" "%BACKUP%" >nul
if not exist "%BACKUP%\\%EXE%" (
  echo [%DATE% %TIME%] Could not move the old app aside, aborting >> "%LOG%"
  exit /b 1
)
move "%NEWAPP%" "%APP%" >nul
if not exist "%APP%\\%EXE%" (
  echo [%DATE% %TIME%] Could not move the new app in, rolling back >> "%LOG%"
  move "%BACKUP%" "%APP%" >nul
  exit /b 1
)
echo [%DATE% %TIME%] Installed, launching >> "%LOG%"
start "" "%APP%\\%EXE%"
rmdir /S /Q "%STAGING%"
del "%PENDING%"
del "%~f0"
"""


def stage_release(zip_path: Path, tag: str) -> Path:
    """Unpack the release zip next to the app and write the swap script.

    Returns the path of the batch file. The app launches it and quits;
    the script does the swap. Raises UpdateError (and cleans up) when
    anything goes wrong -- a failed stage never touches the running app.
    """
    staging = _staging_dir()
    bat_path = Path(tempfile.gettempdir()) / UPDATE_BAT_NAME
    pending_path = Path(tempfile.gettempdir()) / PENDING_FILE_NAME
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    if staging.exists():
        raise UpdateError("Couldn't clear the old update staging folder. Close Scribe and try again.")
    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(staging)
    except (zipfile.BadZipFile, OSError) as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise UpdateError(f"Couldn't unpack the update ({exc}). Check there's enough free disk space.") from exc
    new_app = staging / "TranscriberGUI"
    if not (new_app / "TranscriberGUI.exe").is_file():
        shutil.rmtree(staging, ignore_errors=True)
        raise UpdateError("The downloaded update doesn't contain TranscriberGUI.exe -- nothing was installed.")
    try:
        bat_path.write_text(_update_script(APP_DIR, staging), encoding="utf-8")
        pending_path.write_text(json.dumps({"tag": tag, "bat": str(bat_path)}), encoding="utf-8")
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise UpdateError(f"Couldn't write the update script ({exc}).") from exc
    return bat_path


def download_and_stage(release: ReleaseInfo, on_progress=None) -> Path:
    """Download the release, stage it, return the swap script's path."""
    zip_path = Path(tempfile.gettempdir()) / RELEASE_ASSET
    download_release(release.download_url, zip_path, release.size_bytes, on_progress)
    try:
        return stage_release(zip_path, release.latest)
    finally:
        _unlink_quietly(zip_path)


def find_staged_update() -> StagedUpdate | None:
    """A downloaded-but-not-yet-installed update, if one is still valid."""
    pending_path = Path(tempfile.gettempdir()) / PENDING_FILE_NAME
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    bat = Path(pending.get("bat", ""))
    if not bat.is_file():
        return None
    if not (_staging_dir() / "TranscriberGUI" / "TranscriberGUI.exe").is_file():
        return None
    return StagedUpdate(tag=pending.get("tag", ""), bat_path=bat)


def discard_staged_update() -> None:
    """Throw away a staged update (a newer release superseded it)."""
    logger.info("Discarding staged update (superseded by a newer release)")
    shutil.rmtree(_staging_dir(), ignore_errors=True)
    tmp = Path(tempfile.gettempdir())
    for name in (UPDATE_BAT_NAME, PENDING_FILE_NAME, RELEASE_ASSET):
        _unlink_quietly(tmp / name)


def launch_update_script(bat_path: Path) -> None:
    """Run the swap script with no console window. The caller quits."""
    subprocess.Popen(
        ["cmd", "/c", str(bat_path)],
        creationflags=_NO_WINDOW, close_fds=True,
    )


def cleanup_after_update() -> None:
    """Remove the previous version's backup folder, if one is lying
    around. Called once at startup, after the new version has proven it
    can launch -- until then the backup is the rollback. Never raises.
    """
    try:
        backup = APP_DIR.parent / BACKUP_DIR_NAME
        if backup.is_dir():
            shutil.rmtree(backup, ignore_errors=True)
    except OSError:
        pass


# ----------------------------------------------------------------------
# Worker (both paths)
# ----------------------------------------------------------------------

class UpdateWorker(QObject):
    """Runs a check or an update off the GUI thread (fetch/pull/download
    can take a long time, and pip much longer)."""

    checked = Signal(object)            # UpdateInfo (git path)
    applied = Signal(bool)              # git path: requirements reinstalled
    failed = Signal(str)
    release_checked = Signal(object)    # ReleaseInfo (frozen path)
    release_downloaded = Signal(str)    # path of the swap script
    download_progress = Signal(int, int)  # downloaded, total (bytes)

    def __init__(self, mode: str, release: ReleaseInfo | None = None):
        super().__init__()
        self._mode = mode
        self._release = release

    def run(self) -> None:
        try:
            if self._mode == "check":
                self.checked.emit(check_for_update())
            elif self._mode == "apply":
                self.applied.emit(apply_update())
            elif self._mode == "check_release":
                self.release_checked.emit(check_for_release_update())
            elif self._mode == "download_release":
                if self._release is None:
                    raise UpdateError("No release to download.")
                bat = download_and_stage(self._release, self._emit_progress)
                self.release_downloaded.emit(str(bat))
            else:
                raise UpdateError(f"Unknown update mode: {self._mode}")
        except UpdateError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 - never let an update crash the app
            logger.exception("Update %s failed", self._mode)
            self.failed.emit(f"Unexpected error: {exc}")

    def _emit_progress(self, downloaded: int, total: int) -> None:
        self.download_progress.emit(downloaded, total)
