// Caption overlay. Injected into the tab the user is on (a game, say) only
// when they press the Scribe shortcut there (activeTab). Running it again
// on the same tab removes it.
//
// It shows the line being spoken in the YouTube video playing in another
// tab. The service worker sends the text; this file only draws it.
//
// The overlay is a popover, so it lives in the browser's top layer and
// stays visible over a fullscreen game. When the page enters or leaves
// fullscreen it re-shows itself so it is back on top of the stack.

(() => {
  const existing = globalThis.__scribeOverlay;
  if (existing) {
    existing.remove();
    return;
  }

  const POS_KEY = "overlayPos";
  const SIZE_KEY = "overlaySize";
  const SIZES = [16, 20, 24, 30, 38];

  const host = document.createElement("div");
  host.setAttribute("popover", "manual");
  // Popovers get centering and borders from the browser; undo all of it.
  host.style.cssText = [
    "all: initial",
    "position: fixed",
    "inset: auto",
    "margin: 0",
    "padding: 0",
    "border: 0",
    "background: transparent",
    "overflow: visible",
    "z-index: 2147483647",
    "left: 50%",
    "bottom: 8%",
    "transform: translateX(-50%)",
    "max-width: 90vw",
  ].join(";");

  const root = host.attachShadow({ mode: "closed" });
  root.innerHTML = `
    <style>
      :host { all: initial; }
      .box {
        display: flex; align-items: flex-start; gap: 8px;
        padding: 8px 12px; border-radius: 10px;
        background: rgba(0, 0, 0, 0.72); color: #fff;
        font: 600 var(--size, 24px)/1.3 system-ui, -apple-system, "Segoe UI", sans-serif;
        text-shadow: 0 1px 2px #000;
        user-select: none;
        min-width: 12em;
      }
      .text { flex: 1; white-space: pre-wrap; overflow-wrap: anywhere; }
      .text.muted { color: #cbd5e1; font-weight: 400; font-size: 0.7em; }
      .box { position: relative; }
      .tools {
        position: absolute; right: 6px; top: -22px; display: flex; gap: 3px;
        padding: 2px; border-radius: 6px; background: rgba(0,0,0,.72);
        opacity: 0; transition: opacity .15s;
      }
      .box:hover .tools { opacity: 1; }
      button {
        all: unset; cursor: pointer; font: 600 12px/1 system-ui, sans-serif;
        color: #fff; background: rgba(255,255,255,.15); border-radius: 4px;
        width: 18px; height: 18px; text-align: center; line-height: 18px;
      }
      button:hover { background: #2563eb; }
      .grip { cursor: move; }
    </style>
    <div class="box">
      <div class="text muted">Scribe: waiting for a YouTube video…</div>
      <div class="tools">
        <button class="grip" title="Drag to move">⠿</button>
        <button class="bigger" title="Bigger text">+</button>
        <button class="smaller" title="Smaller text">−</button>
        <button class="close" title="Close (or press the Scribe shortcut again)">×</button>
      </div>
    </div>`;
  const box = root.querySelector(".box");
  const textEl = root.querySelector(".text");

  let sizeIndex = 2;
  function applySize() {
    box.style.setProperty("--size", `${SIZES[sizeIndex]}px`);
  }

  // ---- show / keep on top ----

  function show() {
    if (!host.isConnected) (document.body || document.documentElement).append(host);
    try {
      if (host.matches(":popover-open")) host.hidePopover();
      host.showPopover();
    } catch {
      // Very old Chrome without popovers: still shows, just not over fullscreen.
    }
  }
  const onFullscreen = () => setTimeout(show, 50);
  document.addEventListener("fullscreenchange", onFullscreen, true);
  document.addEventListener("webkitfullscreenchange", onFullscreen, true);

  // ---- drag ----

  let drag = null;
  root.querySelector(".grip").addEventListener("pointerdown", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const r = host.getBoundingClientRect();
    drag = { dx: e.clientX - r.left, dy: e.clientY - r.top, id: e.pointerId };
    e.target.setPointerCapture(e.pointerId);
  });
  root.querySelector(".grip").addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    placeAt(e.clientX - drag.dx, e.clientY - drag.dy);
  });
  root.querySelector(".grip").addEventListener("pointerup", () => {
    if (!drag) return;
    drag = null;
    const r = host.getBoundingClientRect();
    chrome.storage.local.set({
      [POS_KEY]: { x: r.left / innerWidth, y: r.top / innerHeight },
    });
  });

  function placeAt(x, y) {
    const r = host.getBoundingClientRect();
    const left = Math.min(Math.max(0, x), Math.max(0, innerWidth - r.width));
    const top = Math.min(Math.max(0, y), Math.max(0, innerHeight - r.height));
    host.style.left = `${left}px`;
    host.style.top = `${top}px`;
    host.style.bottom = "auto";
    host.style.transform = "none";
  }

  // Keep the game from seeing clicks on the overlay's buttons.
  for (const type of ["pointerdown", "mousedown", "click", "dblclick", "contextmenu"]) {
    box.addEventListener(type, (e) => e.stopPropagation());
  }

  root.querySelector(".bigger").addEventListener("click", () => {
    sizeIndex = Math.min(SIZES.length - 1, sizeIndex + 1);
    applySize();
    chrome.storage.local.set({ [SIZE_KEY]: sizeIndex });
  });
  root.querySelector(".smaller").addEventListener("click", () => {
    sizeIndex = Math.max(0, sizeIndex - 1);
    applySize();
    chrome.storage.local.set({ [SIZE_KEY]: sizeIndex });
  });
  root.querySelector(".close").addEventListener("click", () => remove());

  // ---- captions from the service worker ----

  // If the service worker restarts, the port drops; reconnect instead of
  // vanishing. Stops after a few failed tries (extension reloaded/removed).
  let port = null;
  let removed = false;
  let retries = 0;
  function onMessage(msg) {
    retries = 0;
    if (typeof msg?.text === "string") {
      textEl.classList.remove("muted");
      textEl.textContent = msg.text;
      box.style.visibility = msg.text ? "visible" : "hidden";
    } else if (typeof msg?.status === "string") {
      textEl.classList.add("muted");
      textEl.textContent = `Scribe: ${msg.status}`;
      box.style.visibility = "visible";
    }
  }
  function connect() {
    try {
      port = chrome.runtime.connect({ name: "scribe-overlay" });
    } catch {
      remove();
      return;
    }
    port.onMessage.addListener(onMessage);
    port.onDisconnect.addListener(() => {
      port = null;
      if (removed) return;
      retries += 1;
      if (retries > 3) remove();
      else setTimeout(connect, 500);
    });
  }
  connect();

  function remove() {
    removed = true;
    document.removeEventListener("fullscreenchange", onFullscreen, true);
    document.removeEventListener("webkitfullscreenchange", onFullscreen, true);
    try {
      port?.disconnect();
    } catch {}
    try {
      host.hidePopover();
    } catch {}
    host.remove();
    delete globalThis.__scribeOverlay;
  }

  globalThis.__scribeOverlay = { remove };
  applySize();
  show();
  chrome.storage.local.get([POS_KEY, SIZE_KEY]).then((saved) => {
    if (Number.isInteger(saved[SIZE_KEY])) {
      sizeIndex = Math.min(SIZES.length - 1, Math.max(0, saved[SIZE_KEY]));
      applySize();
    }
    const pos = saved[POS_KEY];
    if (pos && Number.isFinite(pos.x) && Number.isFinite(pos.y)) {
      placeAt(pos.x * innerWidth, pos.y * innerHeight);
    }
  });
})();
