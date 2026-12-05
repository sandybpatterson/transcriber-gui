// Run from chrome-extension/: npm test
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MAX_REASONABLE_SEGMENTS,
  fromPanelLines,
  parseClock,
  parseJson3,
  parseVtt,
  pickTrack,
  trackLabel,
  videoIdFromUrl,
} from "../lib/captions.js";
import { formatClock, safeFileName, toSrt, toTxt } from "../lib/exporters.js";

test("json3: joins segs, skips empty and newline-only events, drops repeats", () => {
  const data = {
    events: [
      { tStartMs: 0, dDurationMs: 5000 }, // window event, no segs
      { tStartMs: 0, dDurationMs: 2000, segs: [{ utf8: "Hello" }, { utf8: " world" }] },
      { tStartMs: 2000, dDurationMs: 10, aAppend: 1, segs: [{ utf8: "\n" }] },
      { tStartMs: 2500, dDurationMs: 1500, segs: [{ utf8: "Hello world" }] },
      { tStartMs: 4000, dDurationMs: 1000, segs: [{ utf8: "Tom &amp; Jerry\nagain" }] },
    ],
  };
  assert.deepEqual(parseJson3(data), [
    { start: 0, end: 2, text: "Hello world" },
    { start: 4, end: 5, text: "Tom & Jerry again" },
  ]);
});

test("json3: garbage in gives an empty list, not a crash", () => {
  assert.deepEqual(parseJson3(null), []);
  assert.deepEqual(parseJson3({ events: "nope" }), []);
});

test("circuit breaker trips past the cap", () => {
  const events = Array.from({ length: MAX_REASONABLE_SEGMENTS + 1 }, (_, i) => ({
    tStartMs: i * 1000,
    dDurationMs: 900,
    segs: [{ utf8: `line ${i}` }],
  }));
  assert.throws(() => parseJson3({ events }), /misread/);
});

test("vtt: tags stripped, comma or dot millis, rolling auto captions", () => {
  const vtt = [
    "WEBVTT",
    "",
    "00:00:01.000 --> 00:00:03.500 align:start",
    "<c>First</c> line",
    "",
    "00:00:03,500 --> 00:00:05,000",
    "First line",
    "second line",
    "",
    "00:06.000 --> 00:07.000",
    "third",
  ].join("\n");
  assert.deepEqual(parseVtt(vtt), [
    { start: 1, end: 3.5, text: "First line" },
    { start: 3.5, end: 5, text: "second line" },
    { start: 6, end: 7, text: "third" },
  ]);
});

test("panel lines: end time is the next line's start", () => {
  const segs = fromPanelLines([
    { start: 0, text: " a " },
    { start: 4, text: "b" },
    { start: 9, text: "c" },
  ]);
  assert.deepEqual(segs, [
    { start: 0, end: 4, text: "a" },
    { start: 4, end: 9, text: "b" },
    { start: 9, end: 14, text: "c" },
  ]);
});

test("parseClock", () => {
  assert.equal(parseClock("0:05"), 5);
  assert.equal(parseClock("12:34"), 754);
  assert.equal(parseClock("1:02:03"), 3723);
  assert.ok(Number.isNaN(parseClock("2 minutes")));
});

test("pickTrack: saved language, then English, manual before auto", () => {
  const tracks = [
    { languageCode: "de", kind: "" },
    { languageCode: "en", kind: "asr" },
    { languageCode: "en-GB", kind: "" },
    { languageCode: "es", kind: "asr" },
  ];
  assert.equal(pickTrack(tracks, null), 2);
  assert.equal(pickTrack(tracks, "es"), 3);
  assert.equal(pickTrack(tracks, "fr"), 2);
  assert.equal(pickTrack([{ languageCode: "ja", kind: "asr" }, { languageCode: "ko", kind: "" }]), 1);
  assert.equal(pickTrack([], "en"), -1);
});

test("trackLabel", () => {
  assert.equal(trackLabel({ name: { simpleText: "English" }, languageCode: "en" }), "English");
  assert.equal(
    trackLabel({ name: { runs: [{ text: "English" }] }, kind: "asr", languageCode: "en" }),
    "English (auto-generated)"
  );
  assert.equal(trackLabel({ name: { simpleText: "English (auto-generated)" }, kind: "asr" }), "English (auto-generated)");
  assert.equal(trackLabel({ languageCode: "fr" }), "fr");
});

test("videoIdFromUrl", () => {
  const id = "jNQXAC9IVRw";
  assert.equal(videoIdFromUrl(`https://www.youtube.com/watch?v=${id}&t=10`), id);
  assert.equal(videoIdFromUrl(`https://m.youtube.com/watch?v=${id}`), id);
  assert.equal(videoIdFromUrl(`https://www.youtube.com/shorts/${id}`), id);
  assert.equal(videoIdFromUrl(`https://youtu.be/${id}`), id);
  assert.equal(videoIdFromUrl("https://www.youtube.com/"), null);
  assert.equal(videoIdFromUrl(`https://example.com/watch?v=${id}`), null);
  assert.equal(videoIdFromUrl("not a url"), null);
});

test("exporters: txt, srt, clock, file names", () => {
  const segs = [
    { start: 0, end: 2.5, text: "Hi" },
    { start: 3725.25, end: 3727, text: "Later" },
  ];
  assert.equal(toTxt(segs), "Hi\nLater\n");
  assert.equal(toTxt(segs, { timestamps: true }), "[0:00] Hi\n[1:02:05] Later\n");
  assert.equal(
    toSrt(segs),
    "1\n00:00:00,000 --> 00:00:02,500\nHi\n\n2\n01:02:05,250 --> 01:02:07,000\nLater\n"
  );
  assert.equal(formatClock(65), "1:05");
  assert.equal(safeFileName('What: is "this"? <1/2>.'), "What is this 1 2");
  assert.equal(safeFileName("   "), "transcript");
});

test("lineAt: current line, gaps, before start", async () => {
  const { lineAt } = await import("../lib/captions.js");
  const segs = [
    { start: 1, end: 3, text: "a" },
    { start: 3, end: 5, text: "b" },
    { start: 20, end: 22, text: "c" },
  ];
  assert.equal(lineAt(segs, 0.5), null);
  assert.equal(lineAt(segs, 1)?.text, "a");
  assert.equal(lineAt(segs, 4.9)?.text, "b");
  assert.equal(lineAt(segs, 6)?.text, "b"); // lingers 1.5 s
  assert.equal(lineAt(segs, 10), null); // long gap
  assert.equal(lineAt(segs, 21)?.text, "c");
  assert.equal(lineAt([], 5), null);
  assert.equal(lineAt(segs, NaN), null);
});
