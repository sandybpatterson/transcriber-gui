"""Library of saved transcripts.

Every completed transcript is saved here as a JSON sidecar so it can be
searched, reopened, edited, or re-exported later. Sidecars live under
``<autosave base>/library`` and hold the title, source, creation time,
and the timestamped segments.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional, Union

from core.engine import Segment

logger = logging.getLogger(__name__)

AUTOSAVE_BASE = Path.home() / "Documents" / "TranscriberGUI Autosaves"


def library_dir(base: Path | None = None) -> Path:
    """Return the library directory: ``(base or AUTOSAVE_BASE) / "library"`."""
    return (Path(base) if base is not None else AUTOSAVE_BASE) / "library"


def _resolve_library_dir(base: Path | None = None) -> Path:
    """Resolve a ``library_dir`` argument: the value itself when given
    (it is already the library directory), else the default from
    :func:`library_dir`."""
    return Path(base) if base is not None else library_dir()


def _slugify(name: str) -> str:
    """Filename-safe stem: runs of non-alphanumeric/``._-`` become ``_``.

    Matches the ``_slugify`` helpers used elsewhere in the app (main
    window, channel processor): at most 80 chars, ``"transcript"`` fallback.
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return slug[:80] or "transcript"


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    """``stem.suffix``, or ``stem (2).suffix`` etc. if that name is taken."""
    candidate = directory / f"{stem}{suffix}"
    n = 2
    while candidate.exists():
        candidate = directory / f"{stem} ({n}){suffix}"
        n += 1
    return candidate


def _segment_to_dict(segment: Union[Segment, dict]) -> dict:
    """Normalise a Segment object or a plain dict to a sidecar segment dict."""
    if isinstance(segment, dict):
        return {
            "start": float(segment.get("start") or 0.0),
            "end": float(segment.get("end") or 0.0),
            "text": str(segment.get("text") or ""),
            "speaker": segment.get("speaker"),
        }
    return {
        "start": float(getattr(segment, "start", 0.0) or 0.0),
        "end": float(getattr(segment, "end", 0.0) or 0.0),
        "text": str(getattr(segment, "text", "") or ""),
        "speaker": getattr(segment, "speaker", None),
    }


def save_to_library(
    title: str,
    segments: Iterable[Union[Segment, dict]],
    source: str = "",
    library_dir: Path | None = None,
) -> Path:
    """Save a transcript as a JSON sidecar in the library; return its path.

    The sidecar is ``{"title", "source", "created", "segments"}`` where
    ``created`` is an ISO-8601 UTC timestamp and each segment is
    ``{"start", "end", "text", "speaker"}``. The filename is the slugified
    title plus ``.json``, uniquified with ``" (2)"``, ``" (3)"``... if taken.
    """
    directory = _resolve_library_dir(library_dir)
    directory.mkdir(parents=True, exist_ok=True)
    data = {
        "title": title,
        "source": source,
        "created": datetime.now(timezone.utc).isoformat(),
        "segments": [_segment_to_dict(segment) for segment in segments],
    }
    path = _unique_path(directory, _slugify(title), ".json")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Saved to library: %s (%d segment(s))", path, len(data["segments"]))
    return path


def overwrite_library_entry(
    path: Union[str, Path],
    title: str,
    segments: Iterable[Union[Segment, dict]],
    source: str = "",
    created: str = "",
) -> None:
    """Rewrite an existing sidecar in place (same path, no uniquifying).

    For saving edits made in the Studio back to the entry they came from --
    unlike :func:`save_to_library`, which always creates a new file. Keeps
    the original ``created`` timestamp (pass the entry's own value) so
    editing a speaker name doesn't reshuffle the Library's newest-first
    order.
    """
    path = Path(path)
    data = {
        "title": title,
        "source": source,
        "created": created or datetime.now(timezone.utc).isoformat(),
        "segments": [_segment_to_dict(segment) for segment in segments],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Library entry updated in place: %s (%d segment(s))", path, len(data["segments"]))


def _read_entry(path: Path) -> dict:
    """Read one sidecar file into the entry dict shape.

    Raises FileNotFoundError if the file is missing and ValueError if the
    JSON is invalid or not a transcript object.
    """
    if not path.exists():
        raise FileNotFoundError(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Unreadable library entry: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Library entry is not a JSON object: {path}")
    raw_segments = data.get("segments", [])
    if not isinstance(raw_segments, list):
        raise ValueError(f"Library entry has no segment list: {path}")
    return {
        "path": path,
        "title": str(data.get("title") or path.stem),
        "source": str(data.get("source") or ""),
        "created": str(data.get("created") or ""),
        "segments": [_segment_to_dict(segment) for segment in raw_segments],
    }


def list_library_entries(library_dir: Path | None = None) -> list[dict]:
    """Every ``*.json`` sidecar in the library, newest first.

    Sorted by ``"created"`` (then filename) descending. Unreadable or
    corrupt files are skipped silently.
    """
    directory = _resolve_library_dir(library_dir)
    if not directory.is_dir():
        return []
    entries = []
    for path in directory.glob("*.json"):
        try:
            entries.append(_read_entry(path))
        except (OSError, ValueError) as exc:
            # Previously silent -- a corrupt sidecar just vanished from the
            # Library with no trace of why it stopped showing up.
            logger.warning("Skipping unreadable library entry %s: %s", path, exc)
            continue
    entries.sort(key=lambda entry: (entry["created"], entry["path"].name), reverse=True)
    return entries


def load_library_entry(path: Union[str, Path]) -> dict:
    """Read one sidecar; same dict shape as :func:`list_library_entries` items.

    Raises FileNotFoundError if the file is missing and ValueError if the
    JSON is invalid or not a transcript object.
    """
    return _read_entry(Path(path))


def delete_library_entry(path: Union[str, Path]) -> None:
    """Remove a sidecar file; a missing file is a no-op."""
    try:
        Path(path).unlink()
        logger.info("Deleted library entry: %s", path)
    except FileNotFoundError:
        pass


def segments_from_entry(entry: dict) -> list[Segment]:
    """Build Segment objects from an entry's ``"segments"`` list.

    Missing keys are tolerated: start/end default to 0.0, text to ``""``,
    speaker to None.
    """
    segments = []
    for raw in entry.get("segments") or []:
        if not isinstance(raw, dict):
            continue
        try:
            start = float(raw.get("start") or 0.0)
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = float(raw.get("end") or 0.0)
        except (TypeError, ValueError):
            end = 0.0
        segments.append(
            Segment(
                start=start,
                end=end,
                text=str(raw.get("text") or ""),
                speaker=raw.get("speaker"),
            )
        )
    return segments
