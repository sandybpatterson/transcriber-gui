"""Podcast feed support for Scribe Studio.

Standard library only. Pure parsing helpers plus a small urllib-based
fetcher. No Qt / PySide6 dependency, so this module can be imported
anywhere (including tests) without a GUI toolkit.
"""

from __future__ import annotations

import html
import json
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

__all__ = [
    "Episode",
    "PodcastFeed",
    "parse_duration",
    "parse_rss_text",
    "fetch_rss_feed",
    "parse_opml_text",
    "parse_json_feeds",
    "extract_urls_from_text",
    "parse_podcast_import_file",
]

_USER_AGENT = "ScribePodcastClient/1.0"

_AUDIO_EXTENSIONS = (
    ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus",
    ".wav", ".flac", ".mp4", ".m4v", ".mov", ".aif", ".aiff",
)

_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")
_TAG_RE = re.compile(r"<[^>]+>")
_FEED_URL_KEYS = {"feedurl", "xmlurl", "rssurl", "url"}
_TRAILING_PUNCT = ".,;:!?)]}\"'"

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class Episode:
    title: str
    audio_url: str
    pub_date: datetime | None
    duration_seconds: int | None
    description: str
    guid: str


@dataclass
class PodcastFeed:
    title: str
    author: str
    description: str
    artwork_url: str | None
    feed_url: str
    episodes: list[Episode] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _local_name(tag: str) -> str:
    """Local name of an ElementTree tag, ignoring namespace/prefix."""
    if "}" in tag:
        tag = tag.rsplit("}", 1)[1]
    if ":" in tag:
        tag = tag.rsplit(":", 1)[1]
    return tag


def _children(elem, name: str) -> list:
    return [c for c in list(elem) if _local_name(c.tag) == name]


def _child(elem, name: str):
    for c in list(elem):
        if _local_name(c.tag) == name:
            return c
    return None


def _text(elem) -> str:
    """All text under an element, concatenated and stripped."""
    if elem is None:
        return ""
    return "".join(elem.itertext()).strip()


def _strip_tags(value: str) -> str:
    """Remove markup lightly, keeping plain text."""
    if not value:
        return ""
    text = _TAG_RE.sub("", value)
    text = html.unescape(text)
    # Collapse runs of whitespace (incl. newlines) to single spaces.
    return re.sub(r"\s+", " ", text).strip()


def _dedupe(urls) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _looks_like_audio(url: str) -> bool:
    """True if a URL looks like a podcast audio file (or any http URL
    pointing at media). Extension check on the path, query stripped."""
    if not url:
        return False
    lowered = url.strip().lower()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        return False
    path = lowered.split("?", 1)[0].split("#", 1)[0]
    return path.endswith(_AUDIO_EXTENSIONS)


def _parse_date(value: str) -> datetime | None:
    """Parse an RSS pubDate (RFC 2822) or Atom date (ISO 8601)."""
    if not value:
        return None
    value = value.strip()
    if not value:
        return None
    # RFC 2822 / RSS pubDate, e.g. "Mon, 23 Nov 2026 10:00:00 GMT".
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        pass
    # ISO 8601 / Atom, e.g. "2026-11-23T10:00:00Z".
    candidate = value
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%a, %d %b %Y %H:%M:%S %Z",
        "%a, %d %b %Y %H:%M:%S %z",
    ):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# Duration
# ---------------------------------------------------------------------------


def parse_duration(value) -> int | None:
    """Parse "HH:MM:SS", "MM:SS", or plain seconds to integer seconds.

    Accepts an int or a numeric string. Returns None for None, empty,
    or unparseable values.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value < 0 or value != value:  # NaN guard
            return None
        return int(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        if len(parts) not in (2, 3):
            return None
        try:
            numbers = [float(p.strip()) for p in parts]
        except ValueError:
            return None
        if any(n < 0 for n in numbers):
            return None
        # Minutes/seconds must be < 60 in a well-formed clock value;
        # be lenient and still compute rather than rejecting outright
        # for values such as "90:00".
        total = 0.0
        for n in numbers:
            total = total * 60 + n
        return int(total)
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        return None
    if number < 0:
        return None
    return int(number)


# ---------------------------------------------------------------------------
# RSS / Atom parsing
# ---------------------------------------------------------------------------


def _episode_audio_url(item) -> str:
    # 1. <enclosure url="..."/>
    for enc in _children(item, "enclosure"):
        url = (enc.get("url") or "").strip()
        if url:
            return url
    # 2. <link> elements (Atom: href + rel/type; RSS: text).
    for link in _children(item, "link"):
        href = (link.get("href") or "").strip()
        text = _text(link)
        rel = (link.get("rel") or "").strip().lower()
        mime = (link.get("type") or "").strip().lower()
        for candidate in (href, text):
            if not candidate:
                continue
            if rel == "enclosure" or mime.startswith("audio/") or mime.startswith("video/"):
                return candidate
            if _looks_like_audio(candidate):
                return candidate
    # 3. <guid> if it looks like an audio/http URL.
    guid = _child(item, "guid")
    if guid is not None:
        candidate = _text(guid)
        if _looks_like_audio(candidate):
            return candidate
    return ""


def _episode_pub_date(item) -> datetime | None:
    for name in ("pubDate", "published", "updated", "date"):
        child = _child(item, name)
        if child is not None:
            parsed = _parse_date(_text(child))
            if parsed is not None:
                return parsed
    return None


def _episode_description(item) -> str:
    for name in ("description", "summary", "content"):
        child = _child(item, name)
        if child is not None:
            text = _text(child)
            if text:
                return _strip_tags(text)
    return ""


def _episode_duration(item) -> int | None:
    child = _child(item, "duration")
    if child is None:
        return None
    return parse_duration(_text(child))


def _parse_item(item) -> Episode:
    title = _text(_child(item, "title"))
    audio_url = _episode_audio_url(item)
    guid_elem = _child(item, "guid")
    guid = _text(guid_elem) if guid_elem is not None else ""
    if not guid:
        guid = audio_url
    return Episode(
        title=title,
        audio_url=audio_url,
        pub_date=_episode_pub_date(item),
        duration_seconds=_episode_duration(item),
        description=_episode_description(item),
        guid=guid,
    )


def _parse_rss_channel(channel, feed_url: str) -> PodcastFeed:
    title = _text(_child(channel, "title"))
    description = _strip_tags(_text(_child(channel, "description")))
    if not description:
        subtitle = _child(channel, "subtitle")
        if subtitle is not None:
            description = _strip_tags(_text(subtitle))
    author = _text(_child(channel, "author"))
    if not author:
        author = _text(_child(channel, "managingEditor"))
    artwork_url = None
    for image in _children(channel, "image"):
        href = (image.get("href") or "").strip()
        if href:
            artwork_url = href
            break
        url_child = _child(image, "url")
        if url_child is not None and _text(url_child):
            artwork_url = _text(url_child)
            break
    if artwork_url is None:
        for name in ("logo", "icon"):
            elem = _child(channel, name)
            if elem is not None and _text(elem):
                artwork_url = _text(elem)
                break
    episodes = [_parse_item(item) for item in _children(channel, "item")]
    return PodcastFeed(
        title=title,
        author=author,
        description=description,
        artwork_url=artwork_url,
        feed_url=feed_url,
        episodes=episodes,
    )


def _parse_atom_feed(root, feed_url: str) -> PodcastFeed:
    title = _text(_child(root, "title"))
    description = _strip_tags(_text(_child(root, "subtitle")))
    if not description:
        description = _strip_tags(_text(_child(root, "summary")))
    author = ""
    author_elem = _child(root, "author")
    if author_elem is not None:
        author = _text(_child(author_elem, "name")) or _text(author_elem)
    artwork_url = None
    for image in _children(root, "image"):
        href = (image.get("href") or "").strip()
        if href:
            artwork_url = href
            break
    if artwork_url is None:
        for name in ("logo", "icon"):
            elem = _child(root, name)
            if elem is not None and _text(elem):
                artwork_url = _text(elem)
                break
    episodes = [_parse_item(entry) for entry in _children(root, "entry")]
    return PodcastFeed(
        title=title,
        author=author,
        description=description,
        artwork_url=artwork_url,
        feed_url=feed_url,
        episodes=episodes,
    )


def parse_rss_text(xml_text: str, feed_url: str = "") -> PodcastFeed:
    """Parse an RSS 2.0 or Atom feed document (no network).

    Raises ValueError with a plain message on malformed XML.
    """
    if xml_text is None or (isinstance(xml_text, str) and not xml_text.strip()):
        raise ValueError("Empty feed document")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Could not parse feed XML: {exc}") from exc
    local = _local_name(root.tag)
    if local == "rss":
        channel = _child(root, "channel")
        if channel is None:
            raise ValueError("RSS feed has no channel element")
        return _parse_rss_channel(channel, feed_url)
    if local == "feed":
        return _parse_atom_feed(root, feed_url)
    if local == "channel":
        return _parse_rss_channel(root, feed_url)
    raise ValueError(f"Unsupported feed format: root element is <{local}>")


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def fetch_rss_feed(feed_url: str, timeout: int = 30) -> PodcastFeed:
    """Fetch and parse a podcast feed over HTTP(S).

    Raises RuntimeError with a plain-English message on network or
    HTTP failure.
    """
    if not feed_url or not str(feed_url).strip().lower().startswith(("http://", "https://")):
        raise RuntimeError(f"Invalid feed URL: {feed_url!r}")
    request = urllib.request.Request(
        feed_url, headers={"User-Agent": _USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            charset = None
            try:
                charset = response.headers.get_content_charset()
            except Exception:
                charset = None
            body = raw.decode(charset or "utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Could not fetch podcast feed: server returned HTTP {exc.code} for {feed_url}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Could not fetch podcast feed: network error reaching {feed_url} ({exc.reason})"
        ) from exc
    except (TimeoutError, OSError) as exc:
        raise RuntimeError(
            f"Could not fetch podcast feed: network error reaching {feed_url} ({exc})"
        ) from exc
    return parse_rss_text(body, feed_url=feed_url)


# ---------------------------------------------------------------------------
# Import files: OPML / JSON / plain text
# ---------------------------------------------------------------------------


def parse_opml_text(text: str) -> list[str]:
    """Collect feed URLs from OPML text (recursing into nested outlines)."""
    if text is None or not str(text).strip():
        raise ValueError("Empty OPML document")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"Could not parse OPML: {exc}") from exc
    urls: list[str] = []

    def walk(elem) -> None:
        for child in list(elem):
            if _local_name(child.tag) == "outline":
                # Always prefer xmlUrl over a plain "url" attribute. Some
                # OPML exports carry both on the same <outline> (xmlUrl for
                # the real feed, url for the show's homepage) -- picking
                # whichever happened to come first in attribute order
                # subscribed to the homepage instead of the feed, silently
                # dropping the show (it then fails to load as "not a feed").
                attrs = {k.lower(): v for k, v in child.attrib.items()}
                candidate = attrs.get("xmlurl") or attrs.get("url")
                if isinstance(candidate, str):
                    url = candidate.strip()
                    if url.startswith(("http://", "https://")):
                        urls.append(url)
                walk(child)
            else:
                walk(child)

    walk(root)
    return _dedupe(urls)


def parse_json_feeds(obj) -> list[str]:
    """Recursively scan dicts/lists for feed-URL keys.

    Matches feedUrl, xmlUrl, rssUrl and url (case-insensitive) whose
    string value starts with http(s). Covers Pocket Casts / AntennaPod
    style exports.
    """
    urls: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str) and key.lower() in _FEED_URL_KEYS:
                    if isinstance(value, str):
                        url = value.strip()
                        if url.startswith(("http://", "https://")):
                            urls.append(url)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    return _dedupe(urls)


def extract_urls_from_text(text: str) -> list[str]:
    """Every http(s) URL in the text, stripped of trailing punctuation."""
    if not text:
        return []
    urls: list[str] = []
    for match in _URL_RE.finditer(text):
        url = match.group(0).rstrip(_TRAILING_PUNCT)
        # Also strip a trailing unmatched '(' etc. left by the regex set.
        url = url.rstrip(".,;:!?)]}\"'")
        if url.startswith(("http://", "https://")) and len(url) > len("https://"):
            urls.append(url)
    return _dedupe(urls)


def parse_podcast_import_file(path) -> list[str]:
    """Parse a podcast import file, dispatching on its suffix.

    .opml/.xml -> OPML, .json -> JSON feed list, .txt/.csv -> plain
    text URLs; any other suffix falls back to plain-text extraction.
    Deduplicates, preserving first-seen order. Raises
    FileNotFoundError if the file does not exist and ValueError with
    a plain message on bad JSON.
    """
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    if suffix in (".opml", ".xml"):
        text = file_path.read_text(encoding="utf-8", errors="replace")
        return parse_opml_text(text)
    if suffix == ".json":
        try:
            with file_path.open(encoding="utf-8") as handle:
                obj = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Could not parse JSON import file: {exc}") from exc
        return parse_json_feeds(obj)
    # .txt / .csv / unknown suffix: plain-text URL extraction.
    text = file_path.read_text(encoding="utf-8", errors="replace")
    return extract_urls_from_text(text)
