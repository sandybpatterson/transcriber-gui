// Service worker. Fetches a video's caption track list and the captions
// themselves straight from YouTube, the same way the desktop app's yt-dlp
// does: ask YouTube's player API as the Android app, then download the
// chosen track as json3.
//
// Requests go out without cookies (credentials: "omit"), so nothing about
// the user's YouTube account is used or sent.

import { parseJson3 } from "./lib/captions.js";

const PLAYER_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false";
const ANDROID_VERSION = "20.10.38";
const ANDROID_UA = `com.google.android.youtube/${ANDROID_VERSION} (Linux; U; Android 11) gzip`;
const TIMEOUT_MS = 20000;

// Chrome stamps a chrome-extension:// Origin on these requests and YouTube
// answers that with 403, and fetch() can't set User-Agent itself. A session
// rule fixes both, only for this extension's own requests to YouTube (the
// player API and the caption download). The page's own requests, and the
// user's normal browsing, are untouched.
async function installHeaderRules() {
  await chrome.declarativeNetRequest.updateSessionRules({
    removeRuleIds: [1],
    addRules: [
      {
        id: 1,
        priority: 1,
        action: {
          type: "modifyHeaders",
          requestHeaders: [
            { header: "origin", operation: "remove" },
            { header: "user-agent", operation: "set", value: ANDROID_UA },
          ],
        },
        condition: {
          requestDomains: ["www.youtube.com"],
          initiatorDomains: [chrome.runtime.id],
          resourceTypes: ["xmlhttprequest", "other"],
        },
      },
    ],
  });
}

chrome.runtime.onInstalled.addListener(() => {
  installHeaderRules();
  chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true });
});
chrome.runtime.onStartup.addListener(installHeaderRules);

async function fetchWithTimeout(url, options = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), TIMEOUT_MS);
  try {
    return await fetch(url, { ...options, credentials: "omit", signal: ctrl.signal });
  } catch (err) {
    if (err.name === "AbortError") throw new Error("YouTube took too long to answer.");
    throw new Error("Couldn't reach YouTube. Check your connection.");
  } finally {
    clearTimeout(timer);
  }
}

async function getTracks(videoId) {
  await installHeaderRules();
  const res = await fetchWithTimeout(PLAYER_URL, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-YouTube-Client-Name": "3",
      "X-YouTube-Client-Version": ANDROID_VERSION,
    },
    body: JSON.stringify({
      context: {
        client: {
          clientName: "ANDROID",
          clientVersion: ANDROID_VERSION,
          androidSdkVersion: 30,
          hl: "en",
          gl: "US",
        },
      },
      videoId,
      contentCheckOk: true,
      racyCheckOk: true,
    }),
  });
  if (!res.ok) throw new Error(`YouTube refused the request (HTTP ${res.status}).`);
  const data = await res.json();

  const status = data?.playabilityStatus?.status;
  const tracks = data?.captions?.playerCaptionsTracklistRenderer?.captionTracks ?? [];
  return {
    title: data?.videoDetails?.title ?? "",
    playable: status === "OK",
    reason: data?.playabilityStatus?.reason ?? "",
    tracks: tracks
      .filter((t) => t?.baseUrl)
      .map((t) => ({
        baseUrl: t.baseUrl,
        languageCode: t.languageCode,
        kind: t.kind ?? "",
        name: t.name ?? null,
      })),
  };
}

async function getCaptions(baseUrl) {
  const url = new URL(baseUrl);
  if (url.hostname !== "www.youtube.com" || !url.pathname.startsWith("/api/timedtext")) {
    throw new Error("Unexpected caption address.");
  }
  url.searchParams.set("fmt", "json3");
  const res = await fetchWithTimeout(url.toString());
  if (!res.ok) throw new Error(`YouTube refused the captions (HTTP ${res.status}).`);
  const body = await res.text();
  if (!body.trim()) throw new Error("YouTube sent back empty captions.");
  return parseJson3(JSON.parse(body));
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  // Only the extension's own pages may ask; content scripts never need this.
  if (sender.id !== chrome.runtime.id || !sender.url?.startsWith(chrome.runtime.getURL(""))) {
    return false;
  }
  const run =
    msg?.type === "getTracks"
      ? getTracks(msg.videoId)
      : msg?.type === "getCaptions"
        ? getCaptions(msg.baseUrl)
        : null;
  if (!run) return false;
  run
    .then((result) => sendResponse({ ok: true, result }))
    .catch((err) => sendResponse({ ok: false, error: err?.message || String(err) }));
  return true;
});
