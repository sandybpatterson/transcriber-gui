"""'Get this week's episodes': RSS feeds matched to YouTube videos.

The weekly flow, in one place:
1. Each podcast feed can be linked once to its YouTube channel
   (show_links.json, next to channels.json in %APPDATA%\\TranscriberGUI).
2. For each feed, episodes from the last WEEK_DAYS days are collected.
3. For a linked feed, the channel's recent uploads are listed (metadata
   only, yt-dlp flat extraction -- no downloads) and each episode is
   matched to a video by title + publish date (fuzzy).
4. Each episode becomes a queue item for core/queue_worker.QueueWorker.
   A matched item carries "youtube_url": the worker pulls that video's
   transcript first and falls back to transcribing the RSS audio only
   when there is no match or the video has no captions.

Matching is pure Python (difflib + token overlap), stdlib only, so it is
testable without network access. The network pieces (feed fetch, channel
listing) reuse core/podcasts.fetch_rss_feed and the same yt-dlp flat
listing pattern as core/channel_watcher.
"""
from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

WEEK_DAYS = 7
# How many recent uploads to list per channel. A weekly show posts a
# handful of videos a week; 40 also covers channels that post clips
# between full episodes.
CHANNEL_VIDEOS_TO_CHECK = 40
# YouTube's dates in a flat listing are approximate ("2 days ago"), and
# the video often goes up a day before or after the RSS episode.
DATE_WINDOW_DAYS = 3
# Minimum title score to accept a match. Lower when the dates agree,
# higher when the video's date is unknown.
MIN_SCORE_WITH_DATE = 0.55
MIN_SCORE_NO_DATE = 0.72

OVERRIDES_PATH = Path(os.environ.get("APPDATA", str(Path.home()))) / "TranscriberGUI" / "match_overrides.json"
LINKS_PATH = Path(os.environ.get("APPDATA", str(Path.home()))) / "TranscriberGUI" / "show_links.json"


# ---------------------------------------------------------------------------
# Show links (feed URL -> YouTube channel)
# ---------------------------------------------------------------------------


def load_links(path: Path | None = None) -> dict:
    """feed_url -> {"channel_url": str, "channel_name": str}"""
    path = path or LINKS_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_links(links: dict, path: Path | None = None) -> None:
    path = path or LINKS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(links, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def set_link(feed_url: str, channel_url: str, channel_name: str = "", path: Path | None = None) -> None:
    links = load_links(path)
    if channel_url:
        links[feed_url] = {"channel_url": channel_url, "channel_name": channel_name}
        logger.info("Linked %s -> %s", feed_url, channel_url)
    else:
        links.pop(feed_url, None)
        logger.info("Unlinked %s", feed_url)
    save_links(links, path)


def set_always_audio(feed_url: str, always_audio: bool, path: Path | None = None) -> None:
    """A show whose YouTube videos never fit (clips only, edited cuts):
    skip matching and always transcribe the podcast audio."""
    links = load_links(path)
    entry = links.setdefault(feed_url, {"channel_url": "", "channel_name": ""})
    entry["always_audio"] = bool(always_audio)
    save_links(links, path)


# Per-episode choices from "Fix match": item id -> {"youtube_url": url}
# or {"audio": True}. They beat the automatic match on every later run.


def load_overrides(path: Path | None = None) -> dict:
    return load_links(path or OVERRIDES_PATH)


def set_override(item_id: str, youtube_url: str = "", audio: bool = False, path: Path | None = None) -> None:
    overrides = load_overrides(path)
    if audio:
        overrides[item_id] = {"audio": True}
    elif youtube_url:
        overrides[item_id] = {"youtube_url": youtube_url}
    else:
        overrides.pop(item_id, None)
    save_links(overrides, path or OVERRIDES_PATH)


def apply_override(item: dict, override: Optional[dict]) -> dict:
    if not override:
        return item
    if override.get("audio"):
        item.update(youtube_url="", youtube_title="", match_confidence="none", match_reason="you chose audio")
    elif override.get("youtube_url"):
        url = override["youtube_url"]
        title = next((c["title"] for c in item.get("candidates", []) if c["url"] == url), url)
        item.update(youtube_url=url, youtube_title=title, match_confidence="good", match_reason="you picked this video")
    return item


# ---------------------------------------------------------------------------
# Title matching
# ---------------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with", "at", "by", "is",
    "it", "its", "be", "from", "as", "this", "that", "podcast", "episode", "ep", "full",
    "video", "official", "audio", "show", "pt", "part",
}
_EP_NUM_RE = re.compile(r"(?:\bep(?:isode)?\.?\s*|#|\bno\.?\s*)(\d{1,5})\b", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^0-9a-z]+")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ").replace("’", "'").replace("'", "")
    return _NON_WORD_RE.sub(" ", text).strip()


def _tokens(text: str, drop: set[str] = frozenset()) -> set[str]:
    return {t for t in _normalize(text).split() if t not in _STOPWORDS and t not in drop}


def episode_number(title: str) -> Optional[int]:
    """The episode number written in a title ("Ep 412", "#412",
    "Episode 412"), or None."""
    match = _EP_NUM_RE.search(title or "")
    return int(match.group(1)) if match else None


def title_score(episode_title: str, video_title: str, show_title: str = "") -> float:
    """0..1 similarity of two titles. The show's own name is ignored,
    since YouTube titles often append it ("... | Show Name Podcast").

    Two clearly different episode numbers score 0 -- "Ep 411" is never
    "Ep 412", however alike the rest of the titles are. The same number
    on both sides adds a bonus."""
    num_a, num_b = episode_number(episode_title), episode_number(video_title)
    if num_a is not None and num_b is not None and num_a != num_b:
        return 0.0

    show_tokens = _tokens(show_title)
    a, b = _tokens(episode_title, show_tokens), _tokens(video_title, show_tokens)
    if not a or not b:
        # Title is only the show name / stopwords: fall back to raw text.
        a, b = _tokens(episode_title), _tokens(video_title)
    if not a or not b:
        return 0.0
    overlap = len(a & b)
    containment = overlap / min(len(a), len(b))
    jaccard = overlap / len(a | b)
    seq = SequenceMatcher(None, " ".join(sorted(a)), " ".join(sorted(b))).ratio()
    # Containment matters most (YouTube titles add words), but a
    # one-word title fully "contained" in a long one shouldn't win alone.
    score = 0.5 * containment + 0.25 * jaccard + 0.25 * seq
    if min(len(a), len(b)) == 1:
        score *= 0.85
    if num_a is not None and num_a == num_b:
        score = min(1.0, score + 0.25)
    return score


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def video_date(video: dict) -> Optional[datetime]:
    """A yt-dlp entry's publish date, from timestamp or upload_date."""
    ts = video.get("timestamp") or video.get("release_timestamp")
    if ts:
        try:
            return datetime.fromtimestamp(float(ts), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    ud = video.get("upload_date") or video.get("release_date")
    if ud and len(str(ud)) == 8:
        try:
            return datetime.strptime(str(ud), "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


@dataclass
class Match:
    episode_index: int
    video: dict
    score: float
    # "good", or "check" when something looks off (length very
    # different -- usually a clip -- or no date to compare).
    confidence: str = "good"
    reason: str = ""


# Length agreement. Podcast and video lengths rarely match to the second
# (intros, ads), but a 9-minute clip of a 48-minute episode is far off.
LENGTH_CLOSE_RATIO = 0.9
LENGTH_OFF_RATIO = 0.6


def _length_ratio(ep_seconds, video_seconds) -> Optional[float]:
    try:
        a, b = float(ep_seconds or 0), float(video_seconds or 0)
    except (TypeError, ValueError):
        return None
    if a <= 0 or b <= 0:
        return None
    return min(a, b) / max(a, b)


def score_pair(ep, video: dict, show_title: str = "") -> Optional[Match]:
    """Scores one episode/video pair with a plain-English reason, or
    None when the pair is ruled out (different episode number, dates too
    far apart). Used for both auto-matching and the "Fix match" list."""
    title = title_score(ep.title, video.get("title") or "", show_title)
    if title <= 0:
        return None
    score = title
    parts = [f"title {round(title * 100)}%"]
    confidence = "good"
    ep_date, v_date = _as_utc(getattr(ep, "pub_date", None)), video_date(video)
    if ep_date is not None and v_date is not None:
        days = abs((ep_date - v_date).total_seconds()) / 86400
        if days > DATE_WINDOW_DAYS:
            return None
        score += 0.1 * (1 - days / DATE_WINDOW_DAYS)
        parts.append("same date" if days < 1 else f"date {round(days)} day(s) off")
    else:
        confidence = "check"
        parts.append("no video date")
    ratio = _length_ratio(getattr(ep, "duration_seconds", None), video.get("duration"))
    if ratio is not None:
        if ratio >= LENGTH_CLOSE_RATIO:
            score += 0.1
            parts.append("length matches")
        elif ratio < LENGTH_OFF_RATIO:
            score -= 0.15
            confidence = "check"
            parts.append("length off (maybe a clip)")
        else:
            parts.append("length close")
    return Match(-1, video, max(0.0, min(1.0, score)), confidence, ", ".join(parts))


def rank_candidates(ep, videos: list[dict], show_title: str = "", limit: int = 3) -> list[Match]:
    """Best few videos for one episode, best first -- the "Fix match"
    list. Looser than auto-matching: anything not ruled out is shown."""
    scored = [m for v in videos if v.get("id") and v.get("title") and (m := score_pair(ep, v, show_title))]
    scored.sort(key=lambda m: m.score, reverse=True)
    return scored[:limit]


def match_episodes(episodes, videos: list[dict], show_title: str = "") -> dict[int, Match]:
    """Pairs episodes (objects with .title and .pub_date) with videos
    (yt-dlp entries with "id", "title" and maybe a date).

    Returns {episode index: Match}. Each video is used at most once; the
    best-scoring pairs are taken first, so two similar episodes can't
    both claim the same video."""
    candidates: list[Match] = []
    for i, ep in enumerate(episodes):
        has_date = getattr(ep, "pub_date", None) is not None
        for video in videos:
            if not video.get("id") or not video.get("title"):
                continue
            m = score_pair(ep, video, show_title)
            if m is None:
                continue
            threshold = MIN_SCORE_WITH_DATE if (has_date and video_date(video) is not None) else MIN_SCORE_NO_DATE
            if m.score >= threshold:
                m.episode_index = i
                candidates.append(m)

    candidates.sort(key=lambda m: m.score, reverse=True)
    result: dict[int, Match] = {}
    used: set[str] = set()
    for cand in candidates:
        if cand.episode_index in result or cand.video["id"] in used:
            continue
        result[cand.episode_index] = cand
        used.add(cand.video["id"])
    return result


# ---------------------------------------------------------------------------
# This week's episodes
# ---------------------------------------------------------------------------


def recent_episodes(feed, now: Optional[datetime] = None, days: int = WEEK_DAYS) -> list:
    """Episodes of `feed` published in the last `days` days, newest first.
    Episodes with no date or no audio are left out."""
    now = _as_utc(now) or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    picked = []
    for ep in feed.episodes:
        dt = _as_utc(ep.pub_date)
        if dt is None or not ep.audio_url:
            continue
        if cutoff <= dt <= now + timedelta(days=1):
            picked.append(ep)
    picked.sort(key=lambda e: _as_utc(e.pub_date), reverse=True)
    return picked


def youtube_watch_url(video: dict) -> str:
    url = video.get("url") or ""
    if url.startswith("http") and "watch?v=" in url:
        return url
    return f"https://www.youtube.com/watch?v={video['id']}"


def make_item_id(feed_url: str, episode) -> str:
    """Stable id per episode, so pressing the button twice doesn't
    queue the same episode twice."""
    import hashlib

    key = f"{feed_url}|{episode.guid or episode.audio_url}"
    return "wk_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _candidate_dict(m: Match) -> dict:
    return {
        "url": youtube_watch_url(m.video),
        "title": m.video.get("title", ""),
        "date": (video_date(m.video).date().isoformat() if video_date(m.video) else ""),
        "duration": m.video.get("duration"),
        "reason": m.reason,
    }


def build_items(feed, episodes, matches: dict[int, Match], candidates: Optional[dict] = None) -> list[dict]:
    """Queue items in the shape QueueWorker takes. "youtube_url" is set
    only for matched episodes."""
    items = []
    for i, ep in enumerate(episodes):
        match = matches.get(i)
        pub = _as_utc(ep.pub_date)
        items.append(
            {
                "id": make_item_id(feed.feed_url, ep),
                "title": ep.title,
                "show": feed.title,
                "feed_url": feed.feed_url,
                "pub_date": pub.isoformat() if pub else "",
                "duration_seconds": ep.duration_seconds,
                "audio_url_or_path": ep.audio_url,
                "source_type": "episode",
                "youtube_url": youtube_watch_url(match.video) if match else "",
                "youtube_title": match.video.get("title", "") if match else "",
                "youtube_duration": match.video.get("duration") if match else None,
                "match_confidence": match.confidence if match else "none",
                "match_reason": match.reason if match else "",
                "candidates": [_candidate_dict(c) for c in (candidates or {}).get(i, [])],
                "status": "queued",
                "method": "",
                "error": "",
            }
        )
    return items


# ---------------------------------------------------------------------------
# Network pieces (yt-dlp)
# ---------------------------------------------------------------------------


def list_channel_videos(channel_url: str, limit: int = CHANNEL_VIDEOS_TO_CHECK) -> list[dict]:
    """A channel's recent uploads, newest first, metadata only.

    approximate_date asks yt-dlp to turn "2 days ago" into a timestamp in
    a flat listing; without it, flat entries carry no date at all."""
    import yt_dlp

    from core.channel_watcher import normalize_channel_url

    opts = {
        "extract_flat": "in_playlist",
        "playlistend": limit,
        "quiet": True,
        "no_warnings": True,
        "extractor_args": {"youtubetab": {"approximate_date": [""]}},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(normalize_channel_url(channel_url), download=False)
    entries = [e for e in (info.get("entries") or []) if e.get("id") and e.get("_type") != "playlist"]
    logger.info("%s: %d recent video(s) listed", channel_url, len(entries))
    return entries


def channel_display_name(channel_url: str) -> str:
    """The channel's name, for the Settings list. Falls back to the URL."""
    import yt_dlp

    from core.channel_watcher import normalize_channel_url

    opts = {"extract_flat": "in_playlist", "playlistend": 1, "quiet": True, "no_warnings": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(normalize_channel_url(channel_url), download=False)
    name = info.get("channel") or info.get("uploader") or info.get("title") or channel_url
    for suffix in (" - Videos", " - Live", " - Shorts"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


def suggest_channels(show_title: str, limit: int = 5) -> list[dict]:
    """Search YouTube for the show's name and return the distinct
    channels behind the top results: [{"channel_url", "channel_name"}].
    Only a suggestion -- the user picks or pastes the real one."""
    import yt_dlp

    opts = {"extract_flat": "in_playlist", "quiet": True, "no_warnings": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit * 2}:{show_title} podcast", download=False)
    seen, out = set(), []
    for e in info.get("entries") or []:
        url = e.get("channel_url") or (f"https://www.youtube.com/channel/{e['channel_id']}" if e.get("channel_id") else "")
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"channel_url": url, "channel_name": e.get("channel") or e.get("uploader") or url})
        if len(out) >= limit:
            break
    return out


def collect_week(
    feed_urls: list[str],
    links: Optional[dict] = None,
    on_progress=None,
    now=None,
    days: int = WEEK_DAYS,
    overrides: Optional[dict] = None,
    force: bool = False,
):
    """Fetches every feed, picks this week's episodes, matches linked
    feeds against their YouTube channel. Returns (items, errors) where
    errors is a list of "Show: reason" strings. One bad feed or channel
    never stops the others."""
    from core.podcasts import fetch_many

    links = load_links() if links is None else links
    items: list[dict] = []
    errors: list[str] = []
    # All feeds at once through the shared feed cache (core/podcasts.py);
    # results come back in completion order, items are sorted by date below.
    feeds = []
    for n, (feed_url, feed, error) in enumerate(fetch_many(feed_urls, force=force), 1):
        if on_progress:
            on_progress(f"Checked {n} of {len(feed_urls)} shows...")
        if error is not None:
            logger.warning("Feed failed: %s (%s)", feed_url, error)
            errors.append(f"{feed_url}: {error}")
            continue
        feeds.append((feed_url, feed))
    for feed_url, feed in feeds:
        episodes = recent_episodes(feed, now=now, days=days)
        if not episodes:
            continue
        matches: dict[int, Match] = {}
        candidates: dict[int, list[Match]] = {}
        link = links.get(feed_url) or {}
        if link.get("channel_url") and not link.get("always_audio"):
            try:
                videos = list_channel_videos(link["channel_url"])
                matches = match_episodes(episodes, videos, feed.title)
                candidates = {i: rank_candidates(ep, videos, feed.title) for i, ep in enumerate(episodes)}
            except Exception as exc:  # noqa: BLE001 - fall back to audio for this show
                logger.warning("Channel listing failed for %s (%s)", link["channel_url"], exc)
                errors.append(f"{feed.title}: couldn't list YouTube channel, using audio")
        logger.info(
            "%s: %d episode(s) this week, %d matched on YouTube", feed.title, len(episodes), len(matches)
        )
        overrides = load_overrides() if overrides is None else overrides
        for item in build_items(feed, episodes, matches, candidates):
            items.append(apply_override(item, overrides.get(item["id"])))
    items.sort(key=lambda it: it["pub_date"], reverse=True)
    return items, errors
