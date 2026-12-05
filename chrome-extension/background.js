// Service worker. Fetches a video's caption track list and the captions
// themselves straight from YouTube, the same way the desktop app's yt-dlp
// does: ask YouTube's player API as the Android app, then download the
// chosen track as json3.
//
// Requests go out without cookies (credentials: "omit"), so nothing about
// the user's YouTube account is used or sent.

import { lineAt, parseJson3, pickTrack, videoIdFromUrl } from "./lib/captions.js";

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
  if (sender.id !== chrome.runtime.id) return false;

  // From content scripts on YouTube: a video started or stopped.
  if (sender.tab && msg?.type === "playback") {
    notePlayback(sender.tab.id, !!msg.playing);
    return false;
  }

  // Everything else only from the extension's own pages.
  if (!sender.url?.startsWith(chrome.runtime.getURL(""))) return false;
  const run =
    msg?.type === "getTracks"
      ? getTracks(msg.videoId)
      : msg?.type === "getCaptions"
        ? getCaptions(msg.baseUrl)
        : msg?.type === "source"
          ? pickSource(msg.activeTabId ?? null)
          : msg?.type === "pin"
            ? setPinned(msg.tabId ?? null)
            : null;
  if (!run) return false;
  run
    .then((result) => sendResponse({ ok: true, result }))
    .catch((err) => sendResponse({ ok: false, error: err?.message || String(err) }));
  return true;
});

// ---- Which YouTube tab to follow ----
//
// With several YouTube tabs open, Scribe follows, in order:
//   1. the tab the user pinned in the side panel,
//   2. the active tab, if it is a YouTube video (side panel only),
//   3. the tab whose video is playing; if several, the one that started last,
//   4. the most recently used YouTube video tab.
// Play/pause state lives in session storage so it survives the service
// worker going to sleep, and is cleared when the browser closes.

const YT_MATCH = ["https://www.youtube.com/*", "https://m.youtube.com/*"];

// Serialized, so two quick play/pause reports can't overwrite each other.
let playbackChain = Promise.resolve();
function notePlayback(tabId, playing) {
  playbackChain = playbackChain
    .then(async () => {
      const { playing: map = {} } = await chrome.storage.session.get("playing");
      if (playing) map[tabId] = Date.now();
      else delete map[tabId];
      await chrome.storage.session.set({ playing: map });
    })
    .catch(() => {});
  return playbackChain;
}

async function setPinned(tabId) {
  await chrome.storage.session.set({ pinnedTabId: Number.isInteger(tabId) ? tabId : null });
  return true;
}

chrome.tabs.onRemoved.addListener(async (tabId) => {
  const { playing: map = {}, pinnedTabId } = await chrome.storage.session.get(["playing", "pinnedTabId"]);
  if (tabId in map) {
    delete map[tabId];
    await chrome.storage.session.set({ playing: map });
  }
  if (pinnedTabId === tabId) await chrome.storage.session.set({ pinnedTabId: null });
});

async function videoTabs() {
  return (await chrome.tabs.query({ url: YT_MATCH })).filter((t) => videoIdFromUrl(t.url));
}

async function pickSource(activeTabId) {
  const tabs = await videoTabs();
  const { playing: map = {}, pinnedTabId = null } = await chrome.storage.session.get([
    "playing",
    "pinnedTabId",
  ]);
  const list = tabs.map((t) => ({
    id: t.id,
    title: (t.title || "YouTube video").replace(/\s*-\s*YouTube\s*$/, ""),
    playing: t.id in map,
  }));
  const pick = (tab, why) => ({ tabId: tab?.id ?? null, why, pinnedTabId, tabs: list });

  const pinned = tabs.find((t) => t.id === pinnedTabId);
  if (pinned) return pick(pinned, "pinned");
  const active = tabs.find((t) => t.id === activeTabId);
  if (active) return pick(active, "active");
  const playing = tabs.filter((t) => t.id in map).sort((a, b) => map[b.id] - map[a.id]);
  if (playing.length) return pick(playing[0], "playing");
  if (tabs.length) {
    tabs.sort((a, b) => (b.lastAccessed ?? 0) - (a.lastAccessed ?? 0));
    return pick(tabs[0], "recent");
  }
  return pick(null, "none");
}

// ---- Caption overlay over another tab (a fullscreen game, say) ----
//
// The user presses the Scribe shortcut on the tab they want captions on.
// That grants activeTab for that one tab, and only then do we inject
// overlay.js there. No access to any other site is requested.

const OVERLAY_TICK_MS = 300;

async function flashBadge(tabId, text, title) {
  try {
    await chrome.action.setBadgeBackgroundColor({ color: "#b91c1c", tabId });
    await chrome.action.setBadgeText({ text, tabId });
    await chrome.action.setTitle({ title, tabId });
    setTimeout(() => {
      chrome.action.setBadgeText({ text: "", tabId }).catch(() => {});
      chrome.action.setTitle({ title: "Open transcript", tabId }).catch(() => {});
    }, 4000);
  } catch {
    // The tab may be gone.
  }
}

async function toggleOverlay(tab) {
  if (!tab?.id) return;
  try {
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["overlay.js"] });
  } catch {
    // Chrome blocks extensions on its own pages and the Web Store.
    flashBadge(tab.id, "!", "Scribe can't show captions on this page.");
  }
}

chrome.commands.onCommand.addListener((command, tab) => {
  if (command === "toggle-overlay") toggleOverlay(tab);
});

const captionCache = new Map(); // videoId -> Promise<{segments}|{error}>

function loadSegments(videoId) {
  if (!captionCache.has(videoId)) {
    const job = (async () => {
      try {
        const info = await getTracks(videoId);
        if (!info.tracks.length) {
          return { error: info.playable ? "this video has no captions." : "YouTube won't share this video's captions." };
        }
        const { lang } = await chrome.storage.local.get("lang");
        const track = info.tracks[pickTrack(info.tracks, lang)];
        return { segments: await getCaptions(track.baseUrl) };
      } catch (err) {
        return { error: err?.message || "couldn't load captions." };
      }
    })();
    captionCache.set(videoId, job);
    // Keep the cache small; a failed load is retried after a minute.
    job.then((r) => {
      if (r.error) setTimeout(() => captionCache.delete(videoId), 60000);
    });
    while (captionCache.size > 5) captionCache.delete(captionCache.keys().next().value);
  }
  return captionCache.get(videoId);
}

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "scribe-overlay" || port.sender?.id !== chrome.runtime.id) return;
  let alive = true;
  let last = null;

  const send = (msg) => {
    const key = JSON.stringify(msg);
    if (key === last || !alive) return;
    last = key;
    try {
      port.postMessage(msg);
    } catch {
      alive = false;
    }
  };

  async function tick() {
    const { tabId } = await pickSource(null);
    if (tabId == null) return send({ status: "play a YouTube video in another tab." });
    let info;
    try {
      const res = await chrome.tabs.sendMessage(tabId, { type: "info" });
      info = res?.ok ? res.result : null;
    } catch {
      info = null;
    }
    if (!info) return send({ status: "reload the YouTube tab once so Scribe can reach it." });
    const videoId = videoIdFromUrl(info.url);
    if (!videoId) return send({ status: "play a YouTube video in another tab." });
    const loaded = await loadSegments(videoId);
    if (loaded.error) return send({ status: loaded.error });
    const seg = lineAt(loaded.segments, info.time);
    send({ text: seg ? seg.text : "" });
  }

  let running = false;
  const timer = setInterval(async () => {
    if (running || !alive) return;
    running = true;
    try {
      await tick();
    } finally {
      running = false;
    }
  }, OVERLAY_TICK_MS);
  port.onDisconnect.addListener(() => {
    alive = false;
    clearInterval(timer);
  });
});
