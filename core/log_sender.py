"""Send the app log to the TranscriberGUI repo, AFSD-style.

The app has no git (the exe is a frozen bundle), so logs go up through
the GitHub Contents API with a personal token the user pastes once into
Settings. The token lives in QSettings on the user's own PC -- it is
never baked into the download, never printed, and never logged.

Sends happen (a) when the app closes, (b) right after an uncaught
exception is logged, and (c) when the user presses "Send logs now".
Each send uploads app.log to a fresh timestamped folder
(logs/YYYYMMDD-HHMMSS/app.log), so no SHA lookup is ever needed and
sends never overwrite each other.

The repo is public, so the uploaded logs are readable by anyone with
the link -- same trade-off as AFSD's public logs repo. app.log
contains the user's Windows username in file paths.
"""
from __future__ import annotations

import base64
import json
import logging
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from core.app_logging import LOG_PATH

logger = logging.getLogger(__name__)

LOGS_OWNER = "sandybpatterson"
LOGS_REPO = "transcriber-gui"
SETTINGS_KEY = "logs_token"
API_BASE = "https://api.github.com"
TIMEOUT_SEC = 10


def get_token(settings) -> str:
    """The saved GitHub token, or "" when none was pasted yet."""
    try:
        return (settings.value(SETTINGS_KEY, "", type=str) or "").strip()
    except Exception:  # noqa: BLE001 - settings read must never fail a send
        return ""


def save_token(settings, token: str) -> None:
    """Save (or clear, when blank) the GitHub token in QSettings."""
    try:
        token = (token or "").strip()
        if token:
            settings.setValue(SETTINGS_KEY, token)
        else:
            settings.remove(SETTINGS_KEY)
    except Exception:  # noqa: BLE001 - settings write must never crash the UI
        pass


def has_token(settings) -> bool:
    return bool(get_token(settings))


def send_logs(
    token: str,
    log_path: Optional[Path] = None,
    api_base: str = API_BASE,
    timeout: float = TIMEOUT_SEC,
    opener=None,
) -> tuple[bool, str]:
    """Upload app.log to logs/<UTC stamp>/app.log in the repo.

    Returns (True, "Logs sent ...") or (False, reason). Never raises
    and never puts the token in the returned message.
    """
    token = (token or "").strip()
    if not token:
        return False, "No GitHub token saved yet"
    path = Path(log_path) if log_path is not None else LOG_PATH
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return False, "No log file yet"
    except OSError as exc:
        return False, f"Could not read the log file: {exc}"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    url = f"{api_base.rstrip('/')}/repos/{LOGS_OWNER}/{LOGS_REPO}/contents/logs/{stamp}/app.log"
    body = json.dumps(
        {
            "message": f"TranscriberGUI logs {stamp}",
            "content": base64.b64encode(content).decode("ascii"),
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="PUT",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, "GitHub refused the token (check it has Contents write on transcriber-gui)"
        return False, f"GitHub refused the upload ({exc.code})"
    except Exception as exc:  # noqa: BLE001 - a failed send must never crash the app
        return False, f"Could not reach GitHub: {exc}"
    logger.info("Logs sent to %s/%s logs/%s/app.log", LOGS_OWNER, LOGS_REPO, stamp)
    return True, f"Logs sent ({stamp})"


def send_logs_if_configured(settings, **kwargs) -> tuple[bool, str]:
    """Send app.log when a token is saved; otherwise a quiet no-op."""
    token = get_token(settings)
    if not token:
        return False, "No GitHub token saved yet"
    return send_logs(token, **kwargs)


def send_logs_on_crash(settings, **kwargs) -> tuple[bool, str]:
    """Best-effort crash send: same as a configured send, never raises."""
    try:
        return send_logs_if_configured(settings, **kwargs)
    except Exception:  # noqa: BLE001 - the crash path must never crash
        return False, "Log send failed"
