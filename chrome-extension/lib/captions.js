// Caption parsing and track choice. Pure functions, no browser APIs, so
// Node's test runner can load this file directly (see tests/).
//
// Ported from the desktop app's core/captions.py: the same duplicate-line
// cleanup and the same 3000-segment circuit breaker.

// No real video's spoken lines number in the thousands. If a parse produces
// more, the parser misread the format; better to say so than to flood the
// panel with junk.
export const MAX_REASONABLE_SEGMENTS = 3000;

function cleanText(text) {
  return String(text ?? "")
    .replace(/<[^>]+>/g, "")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/\s+/g, " ")
    .trim();
}

// Drops empty lines and a line that repeats the one before it. Auto
// captions often repeat a line as it scrolls.
function tidy(segments) {
  const out = [];
  let last = null;
  for (const seg of segments) {
    if (!seg.text || seg.text === last) continue;
    out.push(seg);
    last = seg.text;
  }
  return out;
}

// YouTube's json3 caption format:
// { events: [ { tStartMs, dDurationMs, segs: [ { utf8 } ] } ] }
export function parseJson3(data) {
  const events = Array.isArray(data?.events) ? data.events : [];
  const segments = [];
  for (const ev of events) {
    if (!Array.isArray(ev.segs)) continue;
    const text = cleanText(ev.segs.map((s) => s.utf8 ?? "").join(""));
    if (!text) continue;
    const start = (ev.tStartMs ?? 0) / 1000;
    const end = start + (ev.dDurationMs ?? 0) / 1000;
    segments.push({ start, end, text });
  }
  return finish(segments);
}

// WebVTT or SRT text. Handles '.' or ',' before milliseconds, like the
// desktop parser, and hours that may be missing in VTT ("00:01.000").
const TIME_RE =
  /(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})/;

function toSeconds(h, m, s, ms) {
  return Number(h || 0) * 3600 + Number(m) * 60 + Number(s) + Number(ms) / 1000;
}

export function parseVtt(text) {
  const lines = String(text ?? "").split(/\r?\n/);
  const segments = [];
  let i = 0;
  while (i < lines.length) {
    const m = TIME_RE.exec(lines[i]);
    if (!m) {
      i += 1;
      continue;
    }
    const start = toSeconds(m[1], m[2], m[3], m[4]);
    const end = toSeconds(m[5], m[6], m[7], m[8]);
    i += 1;
    const textLines = [];
    while (i < lines.length && lines[i].trim()) {
      textLines.push(lines[i]);
      i += 1;
    }
    // Rolling auto captions repeat the previous line on top of the new
    // one; keep only the last line of a multi-line cue in that case.
    const prev = segments.length ? segments[segments.length - 1].text : null;
    let cueText = cleanText(textLines.join(" "));
    if (prev && textLines.length > 1 && cleanText(textLines[0]) === prev) {
      cueText = cleanText(textLines.slice(1).join(" "));
    }
    segments.push({ start, end, text: cueText });
  }
  return finish(segments);
}

function finish(segments) {
  const tidied = tidy(segments);
  if (tidied.length > MAX_REASONABLE_SEGMENTS) {
    throw new Error(
      `Got ${tidied.length} caption lines, which means the captions were misread. Nothing was shown.`
    );
  }
  return tidied;
}

// Lines read from YouTube's own transcript panel carry only a start time.
// Each line ends where the next one starts.
export function fromPanelLines(lines) {
  const segments = [];
  for (let i = 0; i < lines.length; i += 1) {
    const start = lines[i].start;
    const next = lines[i + 1]?.start;
    const end = typeof next === "number" && next > start ? next : start + 5;
    segments.push({ start, end, text: cleanText(lines[i].text) });
  }
  return finish(segments);
}

// "1:02:03", "2:03" or "0:05" to seconds. Returns NaN on anything else.
export function parseClock(text) {
  const parts = String(text ?? "").trim().split(":");
  if (parts.length < 2 || parts.length > 3 || parts.some((p) => !/^\d+$/.test(p))) {
    return NaN;
  }
  return parts.reduce((acc, p) => acc * 60 + Number(p), 0);
}

export function trackLabel(track) {
  const name =
    track?.name?.simpleText ??
    (Array.isArray(track?.name?.runs) ? track.name.runs.map((r) => r.text).join("") : "") ??
    "";
  const base = name || track?.languageCode || "Unknown";
  if (track?.kind === "asr" && !/auto-generated/i.test(base)) {
    return `${base} (auto-generated)`;
  }
  return base;
}

// Prefer the saved language, then English; within a language prefer
// creator captions over auto-generated ones. Returns an index or -1.
export function pickTrack(tracks, preferredLang) {
  if (!Array.isArray(tracks) || tracks.length === 0) return -1;
  const base = (code) => String(code ?? "").toLowerCase().split(/[-_]/)[0];
  const wanted = [preferredLang, "en"].filter(Boolean).map(base);
  for (const lang of wanted) {
    for (const manual of [true, false]) {
      const idx = tracks.findIndex(
        (t) => base(t.languageCode) === lang && (t.kind === "asr") !== manual
      );
      if (idx !== -1) return idx;
    }
  }
  const firstManual = tracks.findIndex((t) => t.kind !== "asr");
  return firstManual !== -1 ? firstManual : 0;
}

// The video id from a watch, shorts, live or youtu.be URL, or null.
export function videoIdFromUrl(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return null;
  }
  const host = u.hostname.replace(/^www\.|^m\./, "");
  const valid = (id) => (id && /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null);
  if (host === "youtu.be") return valid(u.pathname.slice(1));
  if (host !== "youtube.com") return null;
  if (u.pathname === "/watch") return valid(u.searchParams.get("v"));
  const m = u.pathname.match(/^\/(?:shorts|live|embed)\/([^/?#]+)/);
  return m ? valid(m[1]) : null;
}

// The line being spoken at `time` seconds, or null in a gap between lines.
// Segments must be sorted by start. A line stays up for `linger` seconds
// past its end so short gaps don't make the caption flicker.
export function lineAt(segments, time, linger = 1.5) {
  if (!Array.isArray(segments) || !Number.isFinite(time)) return null;
  let lo = 0;
  let hi = segments.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (segments[mid].start <= time) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  if (found === -1) return null;
  const seg = segments[found];
  return time <= seg.end + linger ? seg : null;
}
