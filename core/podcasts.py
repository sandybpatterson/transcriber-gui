"""Podcast feed support for Scribe Studio.

Standard library only. Pure parsing helpers plus a small urllib-based
fetcher. No Qt / PySide6 dependency, so this module can be imported
anywhere (including tests) without a GUI toolkit.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = [
    "Episode",
    "PodcastFeed",
    "parse_duration",
    "parse_rss_text",
    "fetch_rss_feed",
    "fetch_many",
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


# ---------------------------------------------------------------------------
# Feed cache (added 2026-12-14)
# ---------------------------------------------------------------------------
#
# Before this, every feed downloaded and re-parsed in full on every check
# -- and twice at launch, since the Shows tab and the This Week tab each
# fetched every feed on their own, one at a time, uncompressed. With a
# big Pocket Casts OPML that is minutes of waiting. Three layers now:
#
# 1. In-process memo: a feed fetched in the last MEMO_SECONDS is returned
#    as-is, so both tabs at launch share one download. A per-URL lock
#    makes the second caller wait for the first instead of racing it.
# 2. Disk cache (%APPDATA%\TranscriberGUI\feed-cache): the last body
#    (gzip) plus the server's ETag / Last-Modified. The next fetch sends
#    If-None-Match / If-Modified-Since; a 304 means "unchanged" -- no
#    body transferred, the cached copy is parsed instead.
# 3. Offline fallback: if the network fails but a cached copy exists,
#    that copy is used (logged), so one flaky feed never blanks a show.
#
# Requests also send Accept-Encoding: gzip (feeds are XML and shrink a
# lot). force=True skips the memo (user pressed a refresh button) but
# still uses the conditional request, so an unchanged feed stays cheap.

import gzip as _gzip
import hashlib as _hashlib
import os as _os
import threading as _threading

MEMO_SECONDS = 600
FEED_CACHE_DIR = Path(_os.environ.get("APPDATA", str(Path.home()))) / "TranscriberGUI" / "feed-cache"

_memo: dict[str, tuple[float, "PodcastFeed"]] = {}
_memo_lock = _threading.Lock()
_url_locks: dict[str, _threading.Lock] = {}


def _url_lock(feed_url: str) -> _threading.Lock:
    with _memo_lock:
        return _url_locks.setdefault(feed_url, _threading.Lock())


def _cache_paths(feed_url: str) -> tuple[Path, Path]:
    key = _hashlib.sha1(feed_url.encode("utf-8")).hexdigest()[:20]
    return FEED_CACHE_DIR / f"{key}.json", FEED_CACHE_DIR / f"{key}.xml.gz"


def _read_cache(feed_url: str) -> tuple[dict, str | None]:
    meta_path, body_path = _cache_paths(feed_url)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("url") != feed_url:
            return {}, None
        body = _gzip.decompress(body_path.read_bytes()).decode("utf-8")
        return meta, body
    except (OSError, ValueError, EOFError):
        return {}, None


def _write_cache(feed_url: str, body: str, etag: str, last_modified: str) -> None:
    meta_path, body_path = _cache_paths(feed_url)
    try:
        FEED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = body_path.with_suffix(".tmp")
        tmp.write_bytes(_gzip.compress(body.encode("utf-8"), compresslevel=5))
        _os.replace(tmp, body_path)
        meta = {"url": feed_url, "etag": etag, "last_modified": last_modified, "saved": time.time()}
        tmp = meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta), encoding="utf-8")
        _os.replace(tmp, meta_path)
    except OSError:
        logger.warning("Could not write feed cache for %s", feed_url)


def clear_feed_memo() -> None:
    """Forget in-process copies (tests; the disk cache stays)."""
    with _memo_lock:
        _memo.clear()


def fetch_rss_feed(feed_url: str, timeout: int = 30, force: bool = False) -> PodcastFeed:
    """Fetch and parse a podcast feed, using the cache described above.

    Raises RuntimeError with a plain-English message on network or HTTP
    failure when there is no cached copy to fall back on."""
    if not feed_url or not str(feed_url).strip().lower().startswith(("http://", "https://")):
        raise RuntimeError(f"Invalid feed URL: {feed_url!r}")
    with _url_lock(feed_url):
        if not force:
            with _memo_lock:
                hit = _memo.get(feed_url)
            if hit is not None and time.monotonic() - hit[0] < MEMO_SECONDS:
                return hit[1]
        feed = _fetch_rss_feed_uncached(feed_url, timeout)
        with _memo_lock:
            _memo[feed_url] = (time.monotonic(), feed)
        return feed


def _fetch_rss_feed_uncached(feed_url: str, timeout: int) -> PodcastFeed:
    """Conditional GET against the disk cache; logs how long each feed
    took (the OPML freeze, CLAUDE.md Nov 29, left nothing in the log --
    a line per feed with its timing is what would have shown it)."""
    meta, cached_body = _read_cache(feed_url)
    headers = {"User-Agent": _USER_AGENT, "Accept-Encoding": "gzip"}
    if cached_body is not None:
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]
    request = urllib.request.Request(feed_url, headers=headers)
    started = time.monotonic()
    status = "downloaded"
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
                raw = _gzip.decompress(raw)
            charset = None
            try:
                charset = response.headers.get_content_charset()
            except Exception:
                charset = None
            body = raw.decode(charset or "utf-8", errors="replace")
            etag = response.headers.get("ETag") or ""
            last_modified = response.headers.get("Last-Modified") or ""
        _write_cache(feed_url, body, etag, last_modified)
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and cached_body is not None:
            body, status = cached_body, "unchanged (304)"
        elif cached_body is not None:
            logger.warning("Feed HTTP %d, using cached copy: %s", exc.code, feed_url)
            body, status = cached_body, f"cached copy (HTTP {exc.code})"
        else:
            logger.warning(
                "Feed fetch failed after %.1fs: %s (HTTP %d)", time.monotonic() - started, feed_url, exc.code
            )
            raise RuntimeError(
                f"Could not fetch podcast feed: server returned HTTP {exc.code} for {feed_url}"
            ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, EOFError) as exc:
        reason = getattr(exc, "reason", exc)
        if cached_body is not None:
            logger.warning("Feed unreachable (%s), using cached copy: %s", reason, feed_url)
            body, status = cached_body, "cached copy (offline)"
        else:
            logger.warning(
                "Feed fetch failed after %.1fs: %s (%s)", time.monotonic() - started, feed_url, reason
            )
            raise RuntimeError(
                f"Could not fetch podcast feed: network error reaching {feed_url} ({reason})"
            ) from exc
    fetch_elapsed = time.monotonic() - started
    parse_started = time.monotonic()
    feed = parse_rss_text(body, feed_url=feed_url)
    logger.info(
        "Feed loaded: %s (%d episodes, %s, fetch %.1fs, parse %.2fs)",
        feed_url, len(feed.episodes), status, fetch_elapsed, time.monotonic() - parse_started,
    )
    return feed


def fetch_many(feed_urls: list[str], force: bool = False, workers: int = 6):
    """Fetches several feeds at once. Yields (feed_url, feed, error) in
    completion order; error is a message string or None. Order of the
    yielded results is not the input order."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not feed_urls:
        return
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(feed_urls)))) as pool:
        futures = {pool.submit(fetch_rss_feed, url, 30, force): url for url in feed_urls}
        for fut in as_completed(futures):
            url = futures[fut]
            try:
                yield url, fut.result(), None
            except Exception as exc:  # noqa: BLE001 - reported per feed
                yield url, None, str(exc)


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


def _feed_self_url(xml_text: str) -> str | None:
    """A single feed document's own canonical URL, if it declares one.

    Used to tell a lone RSS/Atom feed saved as ``.xml`` (every importer
    sends that suffix to the OPML parser, which correctly finds zero
    <outline> elements in it since it isn't a subscription list at all)
    apart from a genuinely empty or malformed OPML file. Returns None for
    anything that isn't a single feed, or that is but declares no self
    link to subscribe to.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    local = _local_name(root.tag)
    if local == "rss":
        container = _child(root, "channel")
        if container is None:
            return None
    elif local in ("feed", "channel"):
        container = root
    else:
        return None
    for child in container:
        if _local_name(child.tag) != "link":
            continue
        href = child.attrib.get("href")
        if child.attrib.get("rel", "").lower() == "self" and href:
            return href.strip()
    return None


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
        urls = parse_opml_text(text)
        if not urls:
            # Not necessarily an empty/bad OPML file -- could be a single
            # feed's own XML, which correctly has no <outline> elements
            # for the OPML parser to find.
            self_url = _feed_self_url(text)
            if self_url:
                logger.info(
                    "Import file %s has no OPML outlines but resolved as a single feed: %s",
                    file_path.name, self_url,
                )
                return [self_url]
        logger.info("Import file %s (OPML): %d feed URL(s) found", file_path.name, len(urls))
        return urls
    if suffix == ".json":
        try:
            with file_path.open(encoding="utf-8") as handle:
                obj = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Could not parse JSON import file: {exc}") from exc
        urls = parse_json_feeds(obj)
        logger.info("Import file %s (JSON): %d feed URL(s) found", file_path.name, len(urls))
        return urls
    # .txt / .csv / unknown suffix: plain-text URL extraction.
    text = file_path.read_text(encoding="utf-8", errors="replace")
    urls = extract_urls_from_text(text)
    logger.info("Import file %s (plain text): %d feed URL(s) found", file_path.name, len(urls))
    return urls
