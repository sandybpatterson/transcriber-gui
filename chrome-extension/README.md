# Scribe: Transcripts for YouTube (Chrome extension)

A slimmed-down, YouTube-only sibling of the desktop app. It shows the
transcript of the YouTube video in the current tab, in Chrome's side panel.

- Click the toolbar icon on any YouTube video. The panel opens with the
  transcript.
- Click a line to jump the video there. The playing line is highlighted.
- Search, pick a caption language, Copy, or download `.txt` / `.srt`.
- Captions only. No Whisper, no speaker labels, no Facebook, no podcasts.
  A video with no captions says so. Use the desktop app for those.

## How it gets the transcript

1. **Direct (main path).** `background.js` asks YouTube's player API for
   the video's caption tracks as the Android app (same trick yt-dlp
   uses), then downloads the chosen track as json3. A session
   `declarativeNetRequest` rule strips Chrome's `chrome-extension://`
   Origin header and sets the Android User-Agent, for this extension's own
   requests only. No cookies are sent.
2. **Fallback.** If that fails, `content.js` opens YouTube's own "Show
   transcript" panel on the page, reads the lines, and closes it again.

YouTube changes these internals now and then. When it breaks, check first:
`ANDROID_VERSION` in `background.js` (bump it to a current YouTube Android
version), then the selectors in `content.js` `readSegments()`.

## Files

| File | Job |
| --- | --- |
| `manifest.json` | MV3 manifest |
| `background.js` | Service worker: track list and caption download |
| `content.js` | On youtube.com: seek, playing position, transcript-panel fallback |
| `sidepanel.html/.css/.js` | The panel UI |
| `lib/captions.js` | json3/VTT parsing, track choice, URL parsing (ported from `core/captions.py`) |
| `lib/exporters.js` | `.txt` / `.srt` (same formats as `exporters.py`) |
| `tests/` | Node unit tests for `lib/` |
| `scripts/build-zip.mjs` | Builds the Web Store upload zip |
| `store/` | Web Store screenshots and promo tile |
| `STORE_LISTING.md`, `PRIVACY.md` | Text to paste into the Web Store dashboard |

## Try it locally

1. Chrome → `chrome://extensions` → turn on **Developer mode**.
2. **Load unpacked** → pick this `chrome-extension` folder.
3. Open a YouTube video, click the Scribe icon (pin it from the puzzle
   piece menu first).

After editing code, press the reload arrow on the extension's card, then
reload the YouTube tab.

## Test and package

Needs Node 18+.

```
npm test          # unit tests for lib/
npm run zip       # writes dist/scribe-chrome-<version>.zip
```

Bump `version` in `manifest.json` before every Web Store upload; the
store rejects a repeat version.
