// Runs on youtube.com. Three small jobs for the side panel:
//  - jump the video to a time (click a line in the panel),
//  - report the playing position, so the panel can highlight the line,
//  - fallback: read YouTube's own "Show transcript" panel when the direct
//    caption download fails.
// It never sends anything off the page.

(() => {
  const PANEL_TIMEOUT_MS = 6000;

  function video() {
    return document.querySelector("#movie_player video") || document.querySelector("video");
  }

  function clockToSeconds(text) {
    const parts = String(text ?? "").trim().split(":");
    if (parts.length < 2 || parts.length > 3 || parts.some((p) => !/^\d+$/.test(p))) return NaN;
    return parts.reduce((acc, p) => acc * 60 + Number(p), 0);
  }

  // Two generations of YouTube's transcript markup: the 2026 one first.
  function readSegments() {
    const lines = [];
    for (const el of document.querySelectorAll("transcript-segment-view-model")) {
      const ts = el.querySelector(".ytwTranscriptSegmentViewModelTimestamp");
      const tx = el.querySelector('span[role="text"]') || el.querySelector(".yt-core-attributed-string");
      if (ts && tx) lines.push({ start: clockToSeconds(ts.textContent), text: tx.textContent });
    }
    if (!lines.length) {
      for (const el of document.querySelectorAll("ytd-transcript-segment-renderer")) {
        const ts = el.querySelector(".segment-timestamp");
        const tx = el.querySelector(".segment-text");
        if (ts && tx) lines.push({ start: clockToSeconds(ts.textContent), text: tx.textContent });
      }
    }
    return lines.filter((l) => Number.isFinite(l.start) && l.text.trim());
  }

  function findTranscriptButton() {
    return (
      document.querySelector("ytd-video-description-transcript-section-renderer button") ||
      document.querySelector('button[aria-label="Show transcript"]') ||
      document.querySelector('button[aria-label="Transcript"]')
    );
  }

  function closePanel() {
    const btn =
      document.querySelector(
        'ytd-engagement-panel-section-list-renderer[visibility$="EXPANDED"] #visibility-button button'
      ) ||
      document.querySelector('button[aria-label="Close transcript"]');
    btn?.click();
  }

  async function scrapePanel() {
    let lines = readSegments();
    if (lines.length) return { lines };

    const button = findTranscriptButton();
    if (!button) {
      throw new Error("This video has no transcript on YouTube.");
    }
    button.click();
    lines = await new Promise((resolve) => {
      const done = () => {
        const found = readSegments();
        if (found.length) {
          observer.disconnect();
          clearTimeout(timer);
          resolve(found);
        }
      };
      const observer = new MutationObserver(done);
      observer.observe(document.body, { childList: true, subtree: true });
      const timer = setTimeout(() => {
        observer.disconnect();
        resolve(readSegments());
      }, PANEL_TIMEOUT_MS);
      done();
    });
    closePanel();
    if (!lines.length) throw new Error("YouTube's transcript panel didn't load.");
    return { lines };
  }

  function info() {
    const v = video();
    const title =
      document.querySelector("ytd-watch-metadata h1")?.textContent?.trim() ||
      document.title.replace(/\s*-\s*YouTube\s*$/, "");
    return { url: location.href, title, time: v ? v.currentTime : null };
  }

  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (sender.id !== chrome.runtime.id) return false;
    if (msg?.type === "seek") {
      const v = video();
      if (v && Number.isFinite(msg.time)) {
        v.currentTime = msg.time;
        sendResponse({ ok: true });
      } else {
        sendResponse({ ok: false, error: "No video on this page." });
      }
      return false;
    }
    if (msg?.type === "info") {
      sendResponse({ ok: true, result: info() });
      return false;
    }
    if (msg?.type === "scrapePanel") {
      scrapePanel()
        .then((result) => sendResponse({ ok: true, result }))
        .catch((err) => sendResponse({ ok: false, error: err?.message || String(err) }));
      return true;
    }
    return false;
  });
})();
