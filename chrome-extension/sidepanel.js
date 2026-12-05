import { fromPanelLines, pickTrack, trackLabel, videoIdFromUrl } from "./lib/captions.js";
import { formatClock, safeFileName, toSrt, toTxt } from "./lib/exporters.js";

const $ = (id) => document.getElementById(id);
const els = {
  title: $("title"),
  track: $("track"),
  reload: $("reload"),
  search: $("search"),
  copy: $("copy"),
  txt: $("txt"),
  srt: $("srt"),
  stamps: $("stamps"),
  status: $("status"),
  lines: $("lines"),
};

const state = {
  tabId: null,
  videoId: null,
  title: "",
  tracks: [],
  segments: [],
  loadToken: 0, // a newer load makes older, still-running loads drop their results
};
let lastNow = -1; // index of the line highlighted as playing

// ---- messaging ----

async function ask(message) {
  const res = await chrome.runtime.sendMessage(message);
  if (!res?.ok) throw new Error(res?.error || "Something went wrong.");
  return res.result;
}

async function askTab(message) {
  if (state.tabId == null) throw new Error("No YouTube tab.");
  let res;
  try {
    res = await chrome.tabs.sendMessage(state.tabId, message);
  } catch {
    throw new Error("Reload the YouTube tab once so Scribe can reach it.");
  }
  if (!res?.ok) throw new Error(res?.error || "Something went wrong.");
  return res.result;
}

// ---- rendering ----

function setStatus(text) {
  els.status.textContent = text;
}

function setReady(ready) {
  for (const el of [els.search, els.copy, els.txt, els.srt]) el.disabled = !ready;
}

function clearTranscript() {
  state.segments = [];
  lastNow = -1;
  els.lines.replaceChildren();
  els.search.value = "";
  setReady(false);
}

function renderTracks() {
  els.track.replaceChildren(
    ...state.tracks.map((t, i) => {
      const opt = document.createElement("option");
      opt.value = String(i);
      opt.textContent = trackLabel(t);
      return opt;
    })
  );
  els.track.hidden = state.tracks.length < 2;
}

function renderLines() {
  const frag = document.createDocumentFragment();
  state.segments.forEach((seg, i) => {
    const li = document.createElement("li");
    li.dataset.index = String(i);
    const time = document.createElement("span");
    time.className = "time";
    time.textContent = formatClock(seg.start);
    const text = document.createElement("span");
    text.className = "text";
    text.textContent = seg.text;
    li.append(time, text);
    frag.append(li);
  });
  els.lines.replaceChildren(frag);
  applySearch();
}

function applySearch() {
  const q = els.search.value.trim().toLowerCase();
  let shown = 0;
  for (const li of els.lines.children) {
    const seg = state.segments[Number(li.dataset.index)];
    const textEl = li.querySelector(".text");
    const hit = !q || seg.text.toLowerCase().includes(q);
    li.hidden = !hit;
    if (hit) shown += 1;
    if (!q) {
      textEl.textContent = seg.text;
      continue;
    }
    if (!hit) continue;
    // Highlight matches with text nodes only, never innerHTML.
    textEl.replaceChildren();
    const lower = seg.text.toLowerCase();
    let pos = 0;
    let at = lower.indexOf(q);
    while (at !== -1) {
      textEl.append(seg.text.slice(pos, at));
      const mark = document.createElement("mark");
      mark.textContent = seg.text.slice(at, at + q.length);
      textEl.append(mark);
      pos = at + q.length;
      at = lower.indexOf(q, pos);
    }
    textEl.append(seg.text.slice(pos));
  }
  if (state.segments.length) {
    setStatus(q ? `${shown} of ${state.segments.length} lines match.` : "");
  }
}

// ---- loading ----

async function currentTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab ?? null;
}

async function loadForActiveTab({ force = false } = {}) {
  const tab = await currentTab();
  const videoId = tab?.url ? videoIdFromUrl(tab.url) : null;
  if (!force && tab?.id === state.tabId && videoId === state.videoId) return;

  const token = ++state.loadToken;
  state.tabId = tab?.id ?? null;
  state.videoId = videoId;
  state.tracks = [];
  state.title = "";
  clearTranscript();
  renderTracks();

  if (!videoId) {
    els.title.textContent = "Scribe";
    setStatus("Open a YouTube video.");
    return;
  }

  els.title.textContent = tab.title?.replace(/\s*-\s*YouTube\s*$/, "") || "YouTube video";
  setStatus("Loading transcript…");

  let directError = null;
  try {
    const info = await ask({ type: "getTracks", videoId });
    if (token !== state.loadToken) return;
    if (info.title) {
      state.title = info.title;
      els.title.textContent = info.title;
    }
    state.tracks = info.tracks;
    if (state.tracks.length) {
      const { lang } = await chrome.storage.local.get("lang");
      const idx = pickTrack(state.tracks, lang);
      renderTracks();
      els.track.value = String(idx);
      await loadTrack(idx, token);
      return;
    }
    directError = info.playable ? "This video has no captions." : info.reason || "YouTube won't play this video here.";
  } catch (err) {
    directError = err.message;
  }

  // Fallback: read YouTube's own transcript panel on the page.
  if (token !== state.loadToken) return;
  try {
    setStatus("Trying YouTube's transcript panel…");
    const { lines } = await askTab({ type: "scrapePanel" });
    if (token !== state.loadToken) return;
    showSegments(fromPanelLines(lines));
  } catch (err) {
    if (token !== state.loadToken) return;
    setStatus(directError || err.message);
  }
}

async function loadTrack(index, token = ++state.loadToken) {
  const track = state.tracks[index];
  if (!track) return;
  clearTranscript();
  setStatus("Loading transcript…");
  try {
    const segments = await ask({ type: "getCaptions", baseUrl: track.baseUrl });
    if (token !== state.loadToken) return;
    if (!segments.length) throw new Error("These captions are empty.");
    showSegments(segments);
  } catch (err) {
    if (token !== state.loadToken) return;
    // The direct download failed; try the page's own panel before giving up.
    try {
      const { lines } = await askTab({ type: "scrapePanel" });
      if (token !== state.loadToken) return;
      showSegments(fromPanelLines(lines));
    } catch {
      if (token !== state.loadToken) return;
      setStatus(err.message);
    }
  }
}

function showSegments(segments) {
  state.segments = segments;
  renderLines();
  setReady(segments.length > 0);
  setStatus(segments.length ? "" : "This video has no captions.");
}

// ---- actions ----

function exportName(ext) {
  return `${safeFileName(state.title || els.title.textContent, state.videoId || "transcript")}.${ext}`;
}

function download(text, name, type) {
  const url = URL.createObjectURL(new Blob([text], { type: `${type};charset=utf-8` }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

els.copy.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(toTxt(state.segments, { timestamps: els.stamps.checked }));
    setStatus("Copied.");
    setTimeout(() => els.status.textContent === "Copied." && setStatus(""), 1500);
  } catch {
    setStatus("Couldn't copy. Try the .txt button instead.");
  }
});

els.txt.addEventListener("click", () =>
  download(toTxt(state.segments, { timestamps: els.stamps.checked }), exportName("txt"), "text/plain")
);
els.srt.addEventListener("click", () => download(toSrt(state.segments), exportName("srt"), "application/x-subrip"));

els.search.addEventListener("input", applySearch);
els.reload.addEventListener("click", () => loadForActiveTab({ force: true }));

els.track.addEventListener("change", async () => {
  const idx = Number(els.track.value);
  const lang = state.tracks[idx]?.languageCode;
  if (lang) await chrome.storage.local.set({ lang });
  loadTrack(idx);
});

els.lines.addEventListener("click", async (e) => {
  const li = e.target.closest("li");
  if (!li) return;
  const seg = state.segments[Number(li.dataset.index)];
  try {
    await askTab({ type: "seek", time: seg.start });
  } catch (err) {
    setStatus(err.message);
  }
});

// ---- follow the playing line ----

async function followPlayback() {
  if (document.hidden || !state.segments.length) return;
  let info;
  try {
    info = await askTab({ type: "info" });
  } catch {
    return;
  }
  if (typeof info?.time !== "number") return;
  const t = info.time;
  let now = -1;
  for (let i = 0; i < state.segments.length; i += 1) {
    if (state.segments[i].start <= t) now = i;
    else break;
  }
  if (now === lastNow) return;
  els.lines.querySelector("li.now")?.classList.remove("now");
  lastNow = now;
  const li = els.lines.children[now];
  if (!li) return;
  li.classList.add("now");
  // Only scroll along when the user isn't searching or reading elsewhere.
  if (!els.search.value && !els.lines.matches(":hover")) {
    li.scrollIntoView({ block: "center", behavior: "smooth" });
  }
}
setInterval(followPlayback, 1000);

// ---- react to tab changes ----

chrome.tabs.onActivated.addListener(() => loadForActiveTab());
chrome.tabs.onUpdated.addListener((tabId, change) => {
  if (tabId === state.tabId && (change.url || change.status === "complete")) loadForActiveTab();
});
chrome.windows.onFocusChanged.addListener(() => loadForActiveTab());

loadForActiveTab();
