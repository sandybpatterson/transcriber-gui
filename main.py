"""Entry point for TranscriberGUI."""
import os
import sys

# The real cause of a "'NoneType' object has no attribute 'write'" crash
# during the HF token check, found via the full traceback in app.log: a
# tqdm progress bar (from inside huggingface_hub's hf_hub_download) tries
# to print download progress to sys.stderr -- which pythonw.exe sets to
# None, not just a closed/redirected stream, since there's no console at
# all. This isn't specific to that one call site: *any* dependency that
# tries to print() or write a progress bar under pythonw hits the same
# crash. Command-line testing during development never caught this,
# since python.exe (used for those tests) has a real console and thus a
# real, non-None stderr -- only pythonw.exe (what the app actually
# launches as) is affected. Redirecting to a null stream here, before
# anything else runs, fixes the whole class of bug at once rather than
# chasing individual libraries that print.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from core import updater
from core.app_logging import setup_logging
from ui.dark_style import DARK_STYLESHEET
from ui.main_window import MainWindow

ICON_PATH = Path(__file__).resolve().parent / "assets" / "icon.ico"


# Windows groups taskbar buttons by AppUserModelID. Without one of its
# own, a pythonw-launched app is grouped under Python and shows the
# Python icon in the taskbar no matter what window icon Qt sets (owner
# report, 2026-12-14). Must be set before any window exists.
APP_USER_MODEL_ID = "SandyBPatterson.Scribe"


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:  # noqa: BLE001 - cosmetic; never block startup
        pass


def main() -> int:
    _set_windows_app_id()
    setup_logging()
    # Remove the previous version's backup folder, if an update left one
    # behind. The new version has proven it can launch by getting here;
    # a cleanup failure never blocks startup.
    try:
        updater.cleanup_after_update()
    except Exception:  # noqa: BLE001 - startup must never fail on cleanup
        pass
    app = QApplication(sys.argv)
    app.setApplicationName("Scribe")
    app.setApplicationDisplayName("Scribe")
    app.setStyleSheet(DARK_STYLESHEET)
    if ICON_PATH.exists():
        app.setWindowIcon(QIcon(str(ICON_PATH)))
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
