"""Proof run for the weekly YouTube matching (core/weekly.py).

Run from the repo folder with the app's venv:
    .venv\\Scripts\\python tools\\match_test.py            (your subscribed feeds)
    .venv\\Scripts\\python tools\\match_test.py FEED_URL   (one feed)
    add --days 14 for a longer window, --no-captions to skip the transcript pull

For each feed: this week's episodes, the linked YouTube channel (or the
top search guess when the show isn't linked yet -- nothing is saved),
the chosen video and why, then pulls the YouTube transcript for the
first good match to prove that step too. Read-only: changes no settings.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import weekly  # noqa: E402
from core.podcasts import fetch_rss_feed  # noqa: E402


def subscribed_feeds() -> list[str]:
    from PySide6.QtCore import QSettings

    value = QSettings("TranscriberGUI", "TranscriberGUI").value("podcast_feeds", [])
    if isinstance(value, str):
        value = [value]
    return [v for v in (value or []) if v]


def fmt_len(sec) -> str:
    if not sec:
        return "?"
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("feeds", nargs="*")
    ap.add_argument("--days", type=int, default=weekly.WEEK_DAYS)
    ap.add_argument("--no-captions", action="store_true")
    args = ap.parse_args()

    feeds = args.feeds or subscribed_feeds()
    if not feeds:
        print("No feeds. Pass a feed URL, or subscribe to some in Scribe first.")
        return 1
    links = weekly.load_links()
    totals = {"episodes": 0, "good": 0, "check": 0, "none": 0}
    proved = None
    for feed_url in feeds:
        print("=" * 78)
        try:
            feed = fetch_rss_feed(feed_url)
        except Exception as exc:  # noqa: BLE001
            print(f"FEED FAILED {feed_url}: {exc}")
            continue
        episodes = weekly.recent_episodes(feed, days=args.days)
        print(f"{feed.title}  ({len(episodes)} episode(s) in {args.days} days)")
        if not episodes:
            continue
        link = links.get(feed_url) or {}
        channel = link.get("channel_url")
        if not channel:
            try:
                guesses = weekly.suggest_channels(feed.title, limit=3)
            except Exception as exc:  # noqa: BLE001
                guesses = []
                print(f"  channel search failed: {exc}")
            if guesses:
                channel = guesses[0]["channel_url"]
                print(f"  not linked; guessed channel: {guesses[0]['channel_name']}  {channel}")
                for g in guesses[1:]:
                    print(f"     other guess: {g['channel_name']}  {g['channel_url']}")
            else:
                print("  not linked; no YouTube channel found -- every episode will use audio")
        else:
            print(f"  linked channel: {link.get('channel_name') or ''} {channel}")
        videos = []
        if channel:
            try:
                videos = weekly.list_channel_videos(channel)
                dated = sum(1 for v in videos if weekly.video_date(v))
                print(f"  {len(videos)} recent video(s), {dated} with a date")
            except Exception as exc:  # noqa: BLE001
                print(f"  channel listing failed: {exc}")
        matches = weekly.match_episodes(episodes, videos, feed.title)
        for i, ep in enumerate(episodes):
            totals["episodes"] += 1
            m = matches.get(i)
            date = ep.pub_date.strftime("%a %b %d") if ep.pub_date else "?"
            print(f"\n  EP  {ep.title}  [{date}, {fmt_len(ep.duration_seconds)}]")
            if m:
                totals[m.confidence] += 1
                print(f"  {m.confidence.upper():5} {m.video.get('title')}  [{fmt_len(m.video.get('duration'))}]")
                print(f"        {weekly.youtube_watch_url(m.video)}  ({m.reason})")
                if proved is None and m.confidence == "good":
                    proved = weekly.youtube_watch_url(m.video)
            else:
                totals["none"] += 1
                cands = weekly.rank_candidates(ep, videos, feed.title, limit=2)
                print("  AUDIO no match" + ("; closest:" if cands else ""))
                for c in cands:
                    print(f"        - {c.video.get('title')}  ({c.reason})")
    print("=" * 78)
    print(f"TOTAL {totals['episodes']} episodes: {totals['good']} good, {totals['check']} check, {totals['none']} audio")
    if proved and not args.no_captions:
        from core.captions import fetch_captions

        print(f"\nPulling YouTube transcript for {proved} ...")
        segs = fetch_captions(proved)
        if segs:
            text = " ".join(s.text for s in segs)
            print(f"TRANSCRIPT OK: {len(segs)} segments, {len(text.split())} words")
            print("  first words: " + " ".join(text.split()[:40]))
        else:
            print("TRANSCRIPT FAILED: no captions came back")
    return 0


if __name__ == "__main__":
    sys.exit(main())
