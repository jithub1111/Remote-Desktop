"use strict";

// ---------- Storage helpers (storage can be unavailable in private mode) ----------
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
  del(k) { try { localStorage.removeItem(k); } catch {} },
};

const $ = (id) => document.getElementById(id);
const stage = $("stage"), screenEl = $("screen");
// Two <img> buffers: the next frame decodes in the hidden one, then they swap.
// img.decode() runs off the main thread (unlike createImageBitmap + canvas on iPad
// Safari, which blocked touch handling and made the cursor move in jumps).
const bufs = [$("buf0"), $("buf1")];
let front = 0;
// Zoomed-in detail: a full-resolution picture of just the visible area, laid over the
// (older) whole-monitor picture at the right spot.
const cropBufs = [$("crop0"), $("crop1")];
let cropFront = 0;
let nextCrop = null;   // where the next binary frame belongs, from the host's "frame" message
let nextPatch = null;  // ...or which piece of the whole picture it replaces
const patchEls = [];   // pieces laid over the current whole picture
let sentCrop = null, cropTimer = null;
const frame = { w: 0, h: 0 };
const cursorEl = $("cursor"), statusEl = $("status");

const savedSettings = store.get("settings", {});
const settings = Object.assign(
  { quality: 60, fps: 30, res: "auto", speed: 1, follow: false, mode: "touch", adaptive: true, cmdCtrl: true, priority: true, edge: 250 },
  savedSettings
);
if (savedSettings.v !== 2) {
  // The host captures much faster now, so move the old default of 20 fps up to 30.
  if (+settings.fps === 20) settings.fps = 30;
  settings.v = 2;
  store.set("settings", settings);
}

let token = store.get("token", null);
let ws = null, wsOpened = false, reconnectDelay = 500, reconnectTimer = null;
let monitors = [], currentMonitor = 1;
let cursor = { x: 0.5, y: 0.5 };
// Trackpad moves are drawn right away (prediction) and confirmed by the host:
// each "rel" carries a sequence number, and the host echoes the last one it applied.
let relSeq = 0;
let pendingRel = [];
let hostCursor = { x: 0.5, y: 0.5 };
let stats = null;
// view transform: screen pixel = offset + framePixel * scale
const view = { zoom: 1, tx: 0, ty: 0, fit: 1 };
const mods = new Set();      // one-shot modifiers
const lockedMods = new Set(); // double-tapped modifiers stay on

// ---------- Login ----------
function deviceName() {
  const ua = navigator.userAgent;
  if (/iPad|Macintosh/.test(ua) && navigator.maxTouchPoints > 1) return "iPad";
  if (/iPhone/.test(ua)) return "iPhone";
  const android = ua.match(/Android[^;]*;\s*([^;)]+)/);
  if (android) return android[1].trim();
  if (/Windows/.test(ua)) return "Windows PC";
  if (/Mac/.test(ua)) return "Mac";
  return "Browser";
}

async function login(pin, remember) {
  $("loginError").textContent = "";
  try {
    const r = await fetch("api/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pin, device: deviceName(), remember }),
    });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || "Login failed");
    token = j.token;
    // Without "remember", the token lives only in memory: reopening the app asks for the PIN again.
    if (remember) store.set("token", token); else store.del("token");
    store.set("remember", remember);
    showRemote();
  } catch (err) {
    showLogin(err.message);
  }
}

$("loginForm").addEventListener("submit", (e) => {
  e.preventDefault();
  login($("pin").value.trim(), $("remember").checked);
});

function showLogin(msg) {
  closeWs();
  $("remote").classList.add("hidden");
  $("login").classList.remove("hidden");
  $("loginError").textContent = msg || "";
  $("pin").value = "";
  $("pin").focus();
}

function showRemote() {
  $("login").classList.add("hidden");
  $("remote").classList.remove("hidden");
  connect();
  requestWakeLock();
}

// ---------- Connection ----------
function setStatus(text) {
  statusEl.textContent = text || "";
  statusEl.classList.toggle("hidden", !text);
}

function closeWs() {
  clearTimeout(reconnectTimer);
  if (ws) { ws.onclose = null; ws.close(); ws = null; }
}

function connect() {
  closeWs();
  setStatus("Connecting…");
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}/ws?token=${encodeURIComponent(token)}`);
  ws.binaryType = "arraybuffer";
  wsOpened = false;
  ws.onopen = () => {
    wsOpened = true;
    reconnectDelay = 500;
    pendingRel = [];
    setStatus("");
    sendConfig();
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data === "string") onJson(JSON.parse(ev.data));
    else if (isAudio(ev.data)) onAudio(ev.data);
    else {
      send({ t: "ack" }); // lets the host send the next frame (flow control)
      onFrame(new Blob([ev.data], { type: "image/jpeg" }), nextCrop, nextPatch);
      nextPatch = null;
    }
  };
  ws.onclose = () => {
    if (!wsOpened) {
      // Never opened: the token is probably stale (host restarted). Check before retrying.
      fetch("api/ping", { cache: "no-store" })
        .then(() => { store.del("token"); showLogin("Please enter your PIN to reconnect."); })
        .catch(() => scheduleReconnect());
      return;
    }
    scheduleReconnect();
  };
}

function scheduleReconnect() {
  setStatus("Connection lost. Reconnecting…");
  reconnectTimer = setTimeout(connect, reconnectDelay);
  reconnectDelay = Math.min(reconnectDelay * 2, 8000);
}

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
}

function maxWidth() {
  if (settings.res !== "auto") return +settings.res;
  const dpr = window.devicePixelRatio || 1;
  // Capped at 1920: larger frames cost the tablet decode time for little visible gain.
  return Math.min(1920, Math.round(Math.max(screen.width, screen.height) * dpr));
}

function sendConfig(extra) {
  send(Object.assign({
    t: "config", quality: +settings.quality, fps: +settings.fps,
    maxWidth: maxWidth(), follow: settings.follow, monitor: currentMonitor, adaptive: settings.adaptive,
    crop: sentCrop, patches: true, priority: settings.priority, edge: +settings.edge, audio: !!(settings.audio && audioCtx),
  }, extra || {}));
}

function onJson(msg) {
  if (msg.t === "monitors") {
    monitors = msg.monitors;
    currentMonitor = msg.current;
    renderMonitors();
  } else if (msg.t === "frame") {
    nextCrop = msg.crop;
    nextPatch = msg.patch || null;
  } else if (msg.t === "switched") {
    currentMonitor = msg.current;
    renderMonitors();
    sentCrop = null;
    keepZoomOnSwitch();
  } else if (msg.t === "cursor") {
    hostCursor = { x: msg.x, y: msg.y };
    pendingRel = pendingRel.filter((r) => r.s > msg.s);
    applyCursor();
  } else if (msg.t === "stats") {
    stats = msg;
    renderStats();
  } else if (msg.t === "audio" && msg.error) {
    setSound(false);
    setStatus("Sound isn't available from this PC right now.");
    setTimeout(() => setStatus(""), 4000);
  } else if (msg.t === "clip") {
    setPcClip(msg.text);
  }
}

function applyCursor() {
  const m = monitors[currentMonitor];
  let x = hostCursor.x, y = hostCursor.y;
  if (m && pendingRel.length) {
    for (const r of pendingRel) { x += r.dx / m.width; y += r.dy / m.height; }
  }
  cursor = { x, y };
  placeCursor();
  if (settings.mode === "trackpad") keepCursorVisible();
}

function sendRel(dx, dy) {
  relSeq += 1;
  pendingRel.push({ s: relSeq, dx, dy });
  send({ t: "rel", dx, dy, s: relSeq });
  applyCursor();
}

// Absolute moves: draw the pointer where it's going without waiting for the host.
function sendAbs(type, norm, extra) {
  pendingRel = [];
  hostCursor = { x: norm.x, y: norm.y };
  applyCursor();
  send(Object.assign({ t: type }, norm, extra || {}));
}

function renderStats() {
  const el = $("stats");
  if (!el || !stats) return;
  const mbps = (stats.kbps / 1000).toFixed(1);
  el.textContent = `Delay ${stats.rtt ?? "–"} ms · ${stats.fps} fps · ${mbps} Mbps · quality ${stats.quality}${stats.cpu != null ? ` · PC CPU ${stats.cpu}%` : ""}${stats.capture ? ` · ${stats.capture === "DXGI" ? "fast capture" : "basic capture"}` : ""}`;
}

// ---------- Frames ----------
// Pictures are shown strictly in order. A whole picture makes everything queued before
// it unnecessary; a patch only makes sense on top of what came before, so never skip one.
let decoding = false;
let queue = [];
function onFrame(blob, crop, patch) {
  if (crop) queue = queue.filter((f) => !f.crop);          // a newer zoomed view replaces older ones
  else if (!patch) queue = queue.filter((f) => f.crop);    // a whole picture replaces older wholes and patches
  queue.push({ blob, crop, patch });
  if (!decoding) drainFrames();
}
async function drainFrames() {
  decoding = true;
  while (queue.length) {
    const { blob, crop, patch } = queue.shift();
    try {
      if (patch) await showPatch(blob, patch);
      else if (crop) await showCrop(blob, crop);
      else await showFull(blob);
    } catch (e) {
      console.warn("frame decode failed", e);
    }
  }
  decoding = false;
}

async function showPatch(blob, [x0, y0, x1, y1]) {
  if (!frame.w) return;
  const el = new Image();
  el.className = "patch";
  el.alt = "";
  Object.assign(el.style, {
    left: x0 * 100 + "%", top: y0 * 100 + "%", width: (x1 - x0) * 100 + "%", height: (y1 - y0) * 100 + "%",
  });
  const url = URL.createObjectURL(blob);
  el.src = url;
  try { await el.decode(); } catch (e) { URL.revokeObjectURL(url); throw e; }
  screenEl.insertBefore(el, cropBufs[0]); // above the whole picture, below zoomed detail
  patchEls.push(el);
}
function clearPatches() {
  for (const el of patchEls.splice(0)) { URL.revokeObjectURL(el.src); el.remove(); }
}

// Decode into the hidden buffer, then swap, so a half-loaded picture never shows.
async function swapIn(pair, frontIdx, blob) {
  const back = pair[1 - frontIdx];
  const url = URL.createObjectURL(blob);
  back.src = url;
  try { await back.decode(); } catch (e) { URL.revokeObjectURL(url); throw e; }
  back.classList.add("shown");
  const old = pair[frontIdx];
  old.classList.remove("shown");
  if (old.src.startsWith("blob:")) URL.revokeObjectURL(old.src);
  return back;
}

async function showFull(blob) {
  const img = await swapIn(bufs, front, blob);
  front = 1 - front;
  clearPatches(); // the new whole picture already includes them
  cropBufs.forEach((c) => c.classList.remove("shown"));
  const resized = frame.w !== img.naturalWidth || frame.h !== img.naturalHeight;
  if (resized) {
    frame.w = img.naturalWidth; frame.h = img.naturalHeight;
    screenEl.style.width = frame.w + "px"; screenEl.style.height = frame.h + "px";
    resetView(carryZoom);
    carryZoom = 1;
  }
}

async function showCrop(blob, [x0, y0, x1, y1]) {
  if (!frame.w) return; // no whole-monitor picture to place it on yet
  const back = cropBufs[1 - cropFront];
  Object.assign(back.style, {
    left: x0 * 100 + "%", top: y0 * 100 + "%", width: (x1 - x0) * 100 + "%", height: (y1 - y0) * 100 + "%",
  });
  await swapIn(cropBufs, cropFront, blob);
  cropFront = 1 - cropFront;
}

// The part of the monitor on screen, with a margin so small pans stay sharp.
function visibleCrop() {
  if (view.zoom <= 1.05 || !frame.w) return null;
  const r = stage.getBoundingClientRect(), s = scale();
  let x0 = -view.tx / (frame.w * s), x1 = (r.width - view.tx) / (frame.w * s);
  let y0 = -view.ty / (frame.h * s), y1 = (r.height - view.ty) / (frame.h * s);
  const mx = (x1 - x0) * 0.15, my = (y1 - y0) * 0.15;
  const c = (v) => Math.min(1, Math.max(0, v));
  return [c(x0 - mx), c(y0 - my), c(x1 + mx), c(y1 + my)].map((v) => Math.round(v * 1e4) / 1e4);
}

function scheduleCrop() {
  clearTimeout(cropTimer);
  cropTimer = setTimeout(() => {
    const c = visibleCrop();
    if (JSON.stringify(c) === JSON.stringify(sentCrop)) return;
    sentCrop = c;
    send({ t: "config", crop: c });
  }, 150);
}

// ---------- View (fit / zoom / pan) ----------
// zoom = 1 fits the whole monitor; a larger zoom is kept and centred on the pointer.
function resetView(zoom = 1) {
  const r = stage.getBoundingClientRect();
  if (!frame.w) return;
  view.fit = Math.min(r.width / frame.w, r.height / frame.h);
  view.zoom = zoom;
  const s = scale();
  if (zoom > 1) {
    view.tx = r.width / 2 - cursor.x * frame.w * s;
    view.ty = r.height / 2 - cursor.y * frame.h * s;
  } else {
    view.tx = (r.width - frame.w * s) / 2;
    view.ty = (r.height - frame.h * s) / 2;
  }
  applyView();
}

// Changing monitor keeps the zoom. The next monitor may have another size, in which
// case its first picture re-fits the view: carryZoom brings the zoom along.
let carryZoom = 1;
function keepZoomOnSwitch() {
  carryZoom = view.zoom;
  resetView(view.zoom);
}

function scale() { return view.fit * view.zoom; }

function clampView() {
  const r = stage.getBoundingClientRect();
  const w = frame.w * scale(), h = frame.h * scale();
  view.tx = w <= r.width ? (r.width - w) / 2 : Math.min(0, Math.max(r.width - w, view.tx));
  view.ty = h <= r.height ? (r.height - h) / 2 : Math.min(0, Math.max(r.height - h, view.ty));
}

function applyView() {
  clampView();
  screenEl.style.transform = `translate(${view.tx}px, ${view.ty}px) scale(${scale()})`;
  placeCursor();
  scheduleCrop();
}

function placeCursor() {
  const s = scale();
  const x = view.tx + cursor.x * frame.w * s;
  const y = view.ty + cursor.y * frame.h * s;
  const inside = cursor.x >= 0 && cursor.x <= 1 && cursor.y >= 0 && cursor.y <= 1;
  cursorEl.style.display = inside ? "" : "none";
  cursorEl.style.transform = `translate(${x}px, ${y}px)`;
}

function zoomAt(px, py, factor) {
  const old = scale();
  view.zoom = Math.min(8, Math.max(1, view.zoom * factor));
  const s = scale();
  view.tx = px - (px - view.tx) * (s / old);
  view.ty = py - (py - view.ty) * (s / old);
  applyView();
}

function keepCursorVisible() {
  if (view.zoom <= 1) return;
  const r = stage.getBoundingClientRect(), s = scale(), m = 40;
  const x = view.tx + cursor.x * frame.w * s, y = view.ty + cursor.y * frame.h * s;
  if (x < m) view.tx += m - x; else if (x > r.width - m) view.tx -= x - (r.width - m);
  if (y < m) view.ty += m - y; else if (y > r.height - m) view.ty -= y - (r.height - m);
  applyView();
}

// stage-local point -> normalized host coordinates in the current monitor
function toNorm(px, py) {
  const s = scale();
  return {
    x: Math.min(1, Math.max(0, (px - view.tx) / (frame.w * s))),
    y: Math.min(1, Math.max(0, (py - view.ty) / (frame.h * s))),
  };
}

function local(e) {
  const r = stage.getBoundingClientRect();
  return { x: e.clientX - r.left, y: e.clientY - r.top };
}

// ---------- Monitors ----------
function renderMonitors() {
  const box = $("monitors");
  box.innerHTML = "";
  const list = monitors.length > 2 ? [...monitors.slice(1), monitors[0]] : monitors.slice(1);
  for (const m of list) {
    const b = document.createElement("button");
    b.textContent = m.index === 0 ? "All" : String(m.index);
    b.title = `${m.name} (${m.width}×${m.height})`;
    b.setAttribute("role", "tab");
    b.classList.toggle("active", m.index === currentMonitor);
    b.onclick = () => {
      currentMonitor = m.index; sentCrop = null;
      sendConfig({ monitor: m.index, crop: null }); renderMonitors(); keepZoomOnSwitch();
    };
    box.appendChild(b);
  }
}

// ---------- Input: mouse (desktop browsers) ----------
let lastMove = 0;
function throttledMove(p) {
  const now = performance.now();
  if (now - lastMove < 16) return;
  lastMove = now;
  sendAbs("move", toNorm(p.x, p.y));
}

const MOUSE_BUTTONS = ["left", "middle", "right"];

stage.addEventListener("contextmenu", (e) => e.preventDefault());
stage.addEventListener("wheel", (e) => {
  e.preventDefault();
  if (e.ctrlKey) { const p = local(e); zoomAt(p.x, p.y, e.deltaY < 0 ? 1.1 : 1 / 1.1); return; }
  const unit = e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 400 : 1; // lines / pages -> pixels
  wheelAcc.y += e.deltaY * unit;
  wheelAcc.x += e.deltaX * unit;
  const ny = Math.trunc(wheelAcc.y / WHEEL_STEP), nx = Math.trunc(wheelAcc.x / WHEEL_STEP);
  if (ny || nx) {
    wheelAcc.y -= ny * WHEEL_STEP; wheelAcc.x -= nx * WHEEL_STEP;
    send({ t: "scroll", dy: -ny, dx: nx });
  }
}, { passive: false });
const WHEEL_STEP = 60; // trackpad pixels per scroll step on the PC
const wheelAcc = { x: 0, y: 0 };

// ---------- Input: touch gestures ----------
const TAP_MS = 250, TAP_SLOP = 10, LONG_PRESS_MS = 550;
const pointers = new Map(); // id -> {x, y, sx, sy}
let gesture = null;
let pendingTap = null; // trackpad: delayed single-click so tap-then-drag can become a drag
let lastTapUp = 0;
let rel = { x: 0, y: 0 };

function hostPxPerScreenPx() {
  const m = monitors[currentMonitor];
  if (!m || !frame.w) return 1;
  return m.width / (frame.w * scale());
}

stage.addEventListener("pointerdown", (e) => {
  e.preventDefault();
  stage.setPointerCapture(e.pointerId);
  const p = local(e);

  if (e.pointerType === "mouse") {
    sendAbs("down", toNorm(p.x, p.y), { b: MOUSE_BUTTONS[e.button] || "left" });
    return;
  }

  pointers.set(e.pointerId, { x: p.x, y: p.y, sx: p.x, sy: p.y });
  if (pointers.size === 1) {
    const now = performance.now();
    const secondTap = settings.mode === "trackpad" && now - lastTapUp < TAP_MS;
    if (secondTap && pendingTap) { clearTimeout(pendingTap); pendingTap = null; }
    gesture = { kind: "one", start: now, moved: false, dragging: false, secondTap, x: p.x, y: p.y };
    if (settings.mode === "touch") {
      gesture.longPress = setTimeout(() => {
        if (!gesture || gesture.moved || gesture.kind !== "one") return;
        gesture.kind = "done";
        sendAbs("click", toNorm(p.x, p.y), { b: "right" });
        navigator.vibrate && navigator.vibrate(15);
      }, LONG_PRESS_MS);
    }
  } else if (pointers.size === 2) {
    endOneFinger(true);
    const [a, b] = [...pointers.values()];
    gesture = {
      kind: "two", start: performance.now(), mode: null,
      dist: Math.hypot(a.x - b.x, a.y - b.y), cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2, scrollAcc: 0,
      startCx: (a.x + b.x) / 2, startCy: (a.y + b.y) / 2,
    };
  }
});

stage.addEventListener("pointermove", (e) => {
  const p = local(e);
  if (e.pointerType === "mouse") { throttledMove(p); return; }
  const pt = pointers.get(e.pointerId);
  if (!pt || !gesture) return;
  const dx = p.x - pt.x, dy = p.y - pt.y;
  pt.x = p.x; pt.y = p.y;

  if (gesture.kind === "one") {
    if (!gesture.moved && Math.hypot(p.x - pt.sx, p.y - pt.sy) > TAP_SLOP) {
      gesture.moved = true;
      clearTimeout(gesture.longPress);
      if (settings.mode === "touch") {
        gesture.dragging = true;
        sendAbs("down", toNorm(pt.sx, pt.sy), { b: "left" });
      } else if (gesture.secondTap) {
        gesture.dragging = true;
        send({ t: "down", b: "left" });
      }
    }
    if (!gesture.moved) return;
    if (settings.mode === "touch") {
      throttledMove(p);
    } else {
      // Acceleration from finger speed (px per ms), smoothed over a few events so that
      // unevenly spaced touch events don't make the pointer jump.
      const dt = Math.max(1, e.timeStamp - (gesture.lastT || e.timeStamp - 16));
      gesture.lastT = e.timeStamp;
      const v = Math.hypot(dx, dy) / dt;
      gesture.v = gesture.v === undefined ? v : gesture.v * 0.6 + v * 0.4;
      const accel = 1 + Math.min(Math.max(gesture.v - 0.25, 0) * 1.6, 2.5);
      const k = hostPxPerScreenPx() * settings.speed * accel;
      rel.x += dx * k; rel.y += dy * k;
      const ix = Math.trunc(rel.x), iy = Math.trunc(rel.y);
      if (ix || iy) { rel.x -= ix; rel.y -= iy; sendRel(ix, iy); }
    }
  } else if (gesture.kind === "two" && pointers.size === 2) {
    const [a, b] = [...pointers.values()];
    const dist = Math.hypot(a.x - b.x, a.y - b.y);
    const cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2;
    if (!gesture.mode) {
      if (Math.abs(dist - gesture.dist) > 24) gesture.mode = "pinch";
      else if (Math.hypot(cx - gesture.startCx, cy - gesture.startCy) > 12) gesture.mode = "scroll";
    }
    if (gesture.mode === "pinch") {
      view.tx += cx - gesture.cx; view.ty += cy - gesture.cy;
      zoomAt(cx, cy, dist / gesture.dist);
      gesture.dist = dist;
    } else if (gesture.mode === "scroll") {
      gesture.scrollAcc += cy - gesture.cy;
      const notches = Math.trunc(gesture.scrollAcc / 30);
      if (notches) { gesture.scrollAcc -= notches * 30; send({ t: "scroll", dy: notches }); }
    }
    gesture.cx = cx; gesture.cy = cy;
  }
});

function endOneFinger(cancel) {
  if (!gesture || gesture.kind !== "one") return;
  clearTimeout(gesture.longPress);
  if (gesture.dragging) send({ t: "up", b: "left" });
  if (cancel) gesture.kind = "done";
}

function onPointerEnd(e) {
  const p = local(e);
  if (e.pointerType === "mouse") {
    sendAbs("up", toNorm(p.x, p.y), { b: MOUSE_BUTTONS[e.button] || "left" });
    return;
  }
  if (!pointers.has(e.pointerId)) return;
  pointers.delete(e.pointerId);
  if (!gesture) return;
  const dur = performance.now() - gesture.start;

  if (gesture.kind === "one") {
    endOneFinger(false);
    const isTap = !gesture.moved && dur < LONG_PRESS_MS && e.type === "pointerup";
    if (isTap) {
      if (settings.mode === "touch") {
        sendAbs("click", toNorm(gesture.x, gesture.y), { b: "left" });
      } else if (gesture.secondTap) {
        send({ t: "click", b: "left", n: 2 });
      } else {
        lastTapUp = performance.now();
        pendingTap = setTimeout(() => { pendingTap = null; send({ t: "click", b: "left" }); }, TAP_MS);
      }
    }
    gesture = null;
  } else if (gesture.kind === "two") {
    if (!gesture.mode && dur < 350 && pointers.size === 1) {
      const target = settings.mode === "touch" ? toNorm(gesture.startCx, gesture.startCy) : {};
      send(Object.assign({ t: "click", b: "right" }, target));
      gesture.mode = "tapped";
    }
    if (pointers.size === 0) gesture = null;
  } else if (pointers.size === 0) {
    gesture = null;
  }
}
stage.addEventListener("pointerup", onPointerEnd);
stage.addEventListener("pointercancel", onPointerEnd);

// ---------- Keyboard ----------
const kbd = $("kbdInput");
const SENTINEL = " "; // keeps a char in the field so Backspace always fires an input event
function resetKbd() { kbd.value = SENTINEL; kbd.setSelectionRange(1, 1); }

$("kbdBtn").onclick = () => {
  if (document.activeElement === kbd) { kbd.blur(); return; }
  resetKbd();
  kbd.focus();
};
kbd.addEventListener("focus", () => $("kbdBtn").classList.add("active"));
kbd.addEventListener("blur", () => $("kbdBtn").classList.remove("active"));

function activeMods() { return [...new Set([...lockedMods, ...mods])]; }
function clearOneShotMods() { mods.clear(); renderMods(); }

function sendKey(key) {
  const m = activeMods();
  if (m.length) send({ t: "combo", keys: [...m, key] });
  else send({ t: "key", key });
  clearOneShotMods();
}

function sendText(text) {
  if (!text) return;
  const m = activeMods();
  if (m.length && text.length === 1) { send({ t: "combo", keys: [...m, text.toLowerCase()] }); clearOneShotMods(); return; }
  send({ t: "text", text });
}

let composing = false;
kbd.addEventListener("compositionstart", () => { composing = true; });
kbd.addEventListener("compositionend", (e) => { composing = false; sendText(e.data); resetKbd(); });
kbd.addEventListener("input", (e) => {
  if (composing) return;
  const type = e.inputType || "";
  if (type === "deleteContentBackward") sendKey("backspace");
  else if (type === "insertLineBreak" || type === "insertParagraph") sendKey("enter");
  else if (type.startsWith("insert")) sendText(e.data ?? kbd.value.slice(1));
  resetKbd();
});
const KEY_MAP = {
  Enter: "enter", Backspace: "backspace", Tab: "tab", Escape: "esc", Delete: "delete",
  ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right",
  Home: "home", End: "end", PageUp: "pageup", PageDown: "pagedown",
};
kbd.addEventListener("keydown", (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey) return; // shortcuts: handled by the document listener
  const k = KEY_MAP[e.key];
  if (k && !e.isComposing) { e.preventDefault(); sendKey(k); }
});

// Physical keyboard (iPad Magic Keyboard, Bluetooth keyboard, laptop)
const CODE_KEYS = {
  Space: "space", Minus: "-", Equal: "=", BracketLeft: "[", BracketRight: "]", Backslash: "\\",
  Semicolon: ";", Quote: "'", Comma: ",", Period: ".", Slash: "/", Backquote: "`",
};
// The key itself, ignoring what Option/Shift turned it into (Option+C is "ç" on a Mac layout).
function baseKey(e) {
  const c = e.code || "";
  if (/^Key[A-Z]$/.test(c)) return c.slice(3).toLowerCase();
  if (/^Digit\d$/.test(c)) return c.slice(5);
  if (CODE_KEYS[c]) return CODE_KEYS[c];
  return e.key.length === 1 ? e.key.toLowerCase() : null;
}
function onPhysicalKey(e) {
  if (e.isComposing || ["Shift", "Control", "Alt", "Meta", "CapsLock"].includes(e.key)) return false;
  const named = KEY_MAP[e.key] || (/^F\d{1,2}$/.test(e.key) ? e.key.toLowerCase() : null);
  const m = [];
  if (e.ctrlKey) m.push("ctrl");
  if (e.altKey) m.push("alt");
  // On Apple keyboards ⌘ sits where Ctrl does on a PC, so ⌘C / ⌘V / ⌘Z do what you expect.
  if (e.metaKey) m.push(settings.cmdCtrl ? "ctrl" : "win");
  const held = [...new Set(m)];
  if (named) {
    if (e.shiftKey) held.push("shift");
    send(held.length ? { t: "combo", keys: [...held, named] } : { t: "key", key: named });
    return true;
  }
  if (held.length) {
    const k = baseKey(e);
    if (!k) return false;
    if (e.shiftKey) held.push("shift");
    send({ t: "combo", keys: [...held, k] });
    return true;
  }
  if (e.key.length === 1) {
    send(e.key === " " ? { t: "key", key: "space" } : { t: "text", text: e.key });
    return true;
  }
  return false;
}
document.addEventListener("keydown", (e) => {
  if ($("remote").classList.contains("hidden") || $("settings").open || $("clipDlg").open || $("filesDlg").open) return;
  if (e.target === kbd) {
    // Typing into the hidden box covers the on-screen keyboard; shortcuts still go here.
    if (!(e.ctrlKey || e.metaKey || e.altKey)) return;
  }
  if (onPhysicalKey(e)) e.preventDefault();
});

// ---------- Special keys bar ----------
const fkeys = document.querySelector("#keysBar .fkeys");
for (let i = 1; i <= 12; i++) {
  const b = document.createElement("button");
  b.className = "key"; b.dataset.key = `f${i}`; b.textContent = `F${i}`;
  fkeys.appendChild(b);
}
$("keysBtn").onclick = () => {
  $("keysBar").classList.toggle("hidden");
  $("keysBtn").classList.toggle("active", !$("keysBar").classList.contains("hidden"));
  setTimeout(resetView, 0);
};
const modTaps = {};
$("keysBar").addEventListener("pointerdown", (e) => e.preventDefault()); // keep soft keyboard open
$("keysBar").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.mod) {
    const m = b.dataset.mod, now = performance.now();
    if (lockedMods.has(m)) { lockedMods.delete(m); mods.delete(m); }
    else if (mods.has(m) && now - (modTaps[m] || 0) < 400) { mods.delete(m); lockedMods.add(m); }
    else if (mods.has(m)) mods.delete(m);
    else mods.add(m);
    modTaps[m] = now;
    renderMods();
  } else if (b.dataset.key) {
    sendKey(b.dataset.key);
  } else if (b.dataset.combo) {
    send({ t: "combo", keys: [...activeMods(), ...b.dataset.combo.split("+")] });
    clearOneShotMods();
  }
});
function renderMods() {
  document.querySelectorAll("#keysBar .mod").forEach((b) => {
    b.classList.toggle("on", mods.has(b.dataset.mod));
    b.classList.toggle("locked", lockedMods.has(b.dataset.mod));
  });
}

// ---------- Toolbar & settings ----------
function renderMode() {
  $("modeBtn").textContent = settings.mode === "touch" ? "Touch" : "Trackpad";
}
$("modeBtn").onclick = () => {
  settings.mode = settings.mode === "touch" ? "trackpad" : "touch";
  store.set("settings", settings);
  renderMode();
};
$("fitBtn").onclick = resetView;

const dlg = $("settings");
$("menuBtn").onclick = () => {
  $("quality").value = settings.quality;
  $("fps").value = settings.fps;
  $("res").value = settings.res;
  $("speed").value = settings.speed;
  $("follow").checked = settings.follow;
  $("adaptive").checked = settings.adaptive;
  $("cmdCtrl").checked = settings.cmdCtrl;
  $("priority").checked = settings.priority;
  $("edge").value = settings.edge;
  renderStats();
  dlg.showModal();
};
for (const id of ["quality", "fps", "res", "speed", "follow", "adaptive", "cmdCtrl", "priority", "edge"]) {
  $(id).addEventListener("change", () => {
    const el = $(id);
    settings[id] = el.type === "checkbox" ? el.checked : (id === "res" ? el.value : +el.value);
    store.set("settings", settings);
    sendConfig();
  });
}
$("fullscreenBtn").onclick = () => {
  const el = document.documentElement;
  if (document.fullscreenElement) document.exitFullscreen();
  else (el.requestFullscreen || el.webkitRequestFullscreen || (() => {})).call(el);
};
$("logoutBtn").onclick = () => { dlg.close(); store.del("token"); token = null; showLogin(); };

// ---------- Sound from the PC ----------
// The host sends "AU" + 20 ms of 16-bit stereo PCM. Packets are queued slightly ahead
// of time so small Wi-Fi hiccups don't cause gaps.
const AUDIO_RATE = 32000, AUDIO_AHEAD = 0.08;
let audioCtx = null, playHead = 0;
function isAudio(buf) {
  const b = new Uint8Array(buf, 0, 2);
  return b[0] === 0x41 && b[1] === 0x55; // "AU" (pictures start with 0xFF 0xD8)
}
function onAudio(buf) {
  if (!audioCtx || !settings.audio) return;
  const pcm = new Int16Array(buf, 2);
  const n = pcm.length >> 1;
  if (!n) return;
  const ab = audioCtx.createBuffer(2, n, AUDIO_RATE);
  const left = ab.getChannelData(0), right = ab.getChannelData(1);
  for (let i = 0; i < n; i++) { left[i] = pcm[2 * i] / 32768; right[i] = pcm[2 * i + 1] / 32768; }
  const now = audioCtx.currentTime;
  // Too close (would gap) or drifted too far behind: start fresh a little ahead.
  if (playHead < now + 0.01 || playHead > now + 0.4) playHead = now + AUDIO_AHEAD;
  const src = audioCtx.createBufferSource();
  src.buffer = ab;
  src.connect(audioCtx.destination);
  src.start(playHead);
  playHead += ab.duration;
}
function ensureAudio() {
  // Browsers only allow sound to start from a tap, so this runs inside one.
  try {
    if (navigator.audioSession) navigator.audioSession.type = "playback"; // play even with the iPhone silent switch on
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state !== "running") audioCtx.resume();
    return true;
  } catch { return false; }
}
function renderSound() {
  const on = !!(settings.audio && audioCtx);
  $("soundBtn").textContent = on ? "🔊" : "🔇";
  $("soundBtn").classList.toggle("active", on);
}
function setSound(on) {
  settings.audio = on && ensureAudio();
  store.set("settings", settings);
  if (!settings.audio && audioCtx) audioCtx.suspend();
  send({ t: "config", audio: !!settings.audio });
  renderSound();
}
$("soundBtn").onclick = () => setSound(!(settings.audio && audioCtx));
// Sound was on last time: turn it back on with the first tap anywhere.
document.addEventListener("pointerdown", () => {
  if (settings.audio && !audioCtx && !$("remote").classList.contains("hidden") && ensureAudio()) {
    send({ t: "config", audio: true });
    renderSound();
  }
}, true);

// ---------- Files ----------
const filesDlg = $("filesDlg");
let filesPath = store.get("filesPath", ""); // "" = the list of places (Desktop, Documents, ...)
let filesParent = null;
function filesMsg(text) { $("filesMsg").textContent = text; }
function fmtSize(n) {
  if (n == null) return "";
  if (n < 1024) return `${n} B`;
  const u = ["KB", "MB", "GB", "TB"];
  let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
  return `${n < 10 ? n.toFixed(1) : Math.round(n)} ${u[i]}`;
}
function fileRow(icon, name, extra) {
  const el = document.createElement(extra && extra.href ? "a" : "button");
  el.className = "fileRow";
  if (el.tagName === "BUTTON") el.type = "button";
  const i = document.createElement("span"); i.textContent = icon;
  const n = document.createElement("span"); n.className = "name"; n.textContent = name;
  el.append(i, n);
  if (extra && extra.size != null) {
    const z = document.createElement("span"); z.className = "size"; z.textContent = fmtSize(extra.size); el.append(z);
  }
  if (extra && extra.href) { el.href = extra.href; el.setAttribute("download", name); }
  return el;
}
function joinPath(dir, name) {
  const sep = dir.includes("\\") || /^[A-Za-z]:/.test(dir) ? "\\" : "/";
  return dir.endsWith(sep) ? dir + name : dir + sep + name;
}
async function loadFiles(path) {
  filesMsg("Loading…");
  let data;
  try {
    const r = await fetch(`api/files/list?path=${encodeURIComponent(path)}`, { headers: { "X-Token": token || "" }, cache: "no-store" });
    data = await r.json();
    if (!r.ok) throw new Error(data.error || r.statusText);
  } catch (e) {
    filesMsg(`Couldn't open that folder. ${e.message || ""}`);
    if (path) return loadFiles("");
    return;
  }
  filesPath = data.path; filesParent = data.parent;
  store.set("filesPath", filesPath);
  $("filesPath").textContent = filesPath ? `\u200E${filesPath}\u200E` : "Places"; // keep the end of long paths visible
  $("filesUp").disabled = !filesPath;
  $("filesUpload").textContent = filesPath ? "Send files to this folder" : "Send files to Downloads";
  const list = $("filesList");
  list.textContent = "";
  if (!filesPath) {
    for (const p of data.places) {
      const row = fileRow(p.name.startsWith("Drive") ? "💽" : "📁", p.name);
      row.onclick = () => loadFiles(p.path);
      list.append(row);
    }
  } else {
    for (const e of data.entries) {
      if (e.dir) {
        const row = fileRow("📁", e.name);
        row.onclick = () => loadFiles(joinPath(filesPath, e.name));
        list.append(row);
      } else {
        const href = `api/files/get?path=${encodeURIComponent(joinPath(filesPath, e.name))}&token=${encodeURIComponent(token || "")}`;
        list.append(fileRow("📄", e.name, { size: e.size, href }));
      }
    }
    if (!data.entries.length) {
      const empty = document.createElement("div"); empty.className = "filesEmpty"; empty.textContent = "This folder is empty.";
      list.append(empty);
    }
  }
  filesMsg(filesPath ? "Tap a file to save it on this device." : "");
}
$("filesBtn").onclick = () => { filesDlg.showModal(); loadFiles(filesPath); };
$("filesUp").onclick = () => loadFiles(filesParent || "");
$("filesUpload").onclick = () => $("filesInput").click();
$("filesInput").onchange = () => {
  const picked = [...$("filesInput").files];
  $("filesInput").value = "";
  if (!picked.length) return;
  const form = new FormData();
  for (const f of picked) form.append("file", f, f.name);
  const total = picked.reduce((a, f) => a + f.size, 0);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", `api/files/upload?dir=${encodeURIComponent(filesPath)}`);
  xhr.setRequestHeader("X-Token", token || "");
  xhr.upload.onprogress = (e) => {
    const pct = e.lengthComputable ? Math.round((e.loaded / e.total) * 100) : null;
    filesMsg(`Sending ${picked.length === 1 ? picked[0].name : picked.length + " files"} (${fmtSize(total)})… ${pct != null ? pct + "%" : ""}`);
  };
  xhr.onload = () => {
    let data = {};
    try { data = JSON.parse(xhr.responseText); } catch {}
    if (xhr.status === 200) {
      const where = data.dir || "the PC";
      loadFiles(filesPath).then(() => filesMsg(`Sent ${data.saved.length} file${data.saved.length === 1 ? "" : "s"} to ${where}.`));
    } else filesMsg(data.error || `Upload failed (${xhr.status}).`);
  };
  xhr.onerror = () => filesMsg("Upload failed. Check the connection and try again.");
  xhr.send(form);
};

// ---------- Clipboard ----------
let pcClip = null;
const clipDlg = $("clipDlg");
function clipMsg(text) { $("clipMsg").textContent = text; }
function setPcClip(text) {
  pcClip = text;
  const el = $("pcClip");
  el.textContent = text;
  el.classList.remove("muted");
  $("clipToDevice").disabled = false;
  if (!clipDlg.open) $("clipBtn").classList.add("new");
}
$("clipBtn").onclick = () => {
  $("clipBtn").classList.remove("new");
  clipMsg("");
  clipDlg.showModal();
};
async function copyToDevice(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch {}
  // Older browsers: copy from a temporary text box.
  const t = document.createElement("textarea");
  t.value = text; t.setAttribute("readonly", ""); t.style.position = "fixed"; t.style.opacity = "0";
  document.body.appendChild(t); t.select(); t.setSelectionRange(0, text.length);
  let ok = false;
  try { ok = document.execCommand("copy"); } catch {}
  t.remove();
  return ok;
}
$("clipToDevice").onclick = async () => {
  if (pcClip == null) return;
  clipMsg((await copyToDevice(pcClip)) ? "Copied. You can paste it in any app on this device." : "Couldn't copy automatically. Select the text above and copy it.");
};
$("clipFromDevice").onclick = async () => {
  try {
    const text = await navigator.clipboard.readText();
    if (text) { $("clipOut").value = text; clipMsg(""); } else clipMsg("This device's clipboard is empty.");
  } catch {
    $("clipOut").focus();
    clipMsg("Tap and hold in the box, then choose Paste.");
  }
};
function sendClip(paste) {
  const text = $("clipOut").value;
  if (!text) { clipMsg("Type or paste some text first."); return; }
  send({ t: "clip", text, paste });
  if (paste) clipDlg.close();
  else clipMsg("Sent. Press Ctrl+V on the PC to paste it.");
}
$("clipSend").onclick = () => sendClip(false);
$("clipSendPaste").onclick = () => sendClip(true);

window.addEventListener("resize", () => setTimeout(resetView, 50));
if (window.visualViewport) window.visualViewport.addEventListener("resize", () => setTimeout(resetView, 50));

// ---------- Wake lock (keeps the phone screen on while connected; needs HTTPS) ----------
let wakeLock = null;
async function requestWakeLock() {
  try { if ("wakeLock" in navigator) wakeLock = await navigator.wakeLock.request("screen"); } catch {}
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" || !token) return;
  requestWakeLock();
  if (!ws || ws.readyState > WebSocket.OPEN) connect();
});

// ---------- Boot ----------
renderMode();
renderSound();
$("remember").checked = store.get("remember", false);
// ---------- Other computers ----------
// Every PC with Remote Desktop serves this same app. The list below lets one home-screen
// icon reach all of them: PCs found on Tailscale, plus any address added by hand.
// Each PC asks for its own PIN once (tick "Remember this device" to skip it next time).
const pcsDlg = $("pcsDlg");
function savedPcs() { return store.get("computers", []); }
async function renderPcs() {
  const list = $("pcsList");
  const here = location.origin + "/";
  const rows = new Map();
  for (const pc of store.get("foundComputers", [])) rows.set(pc.url, pc);
  for (const pc of savedPcs()) rows.set(pc.url, Object.assign({ mine: true }, pc));
  const draw = (note) => {
    list.innerHTML = "";
    const add = (pc, current) => {
      const row = document.createElement("div");
      row.className = "pcRow";
      const b = document.createElement("button");
      b.type = "button";
      b.className = current ? "pc current" : "pc";
      b.innerHTML = `<b></b><small></small>`;
      b.querySelector("b").textContent = pc.name + (current ? " (this one)" : "");
      b.querySelector("small").textContent = pc.url.replace(/^https?:\/\//, "").replace(/\/$/, "");
      if (!current) b.onclick = () => { location.href = pc.url; };
      row.appendChild(b);
      if (pc.mine) {
        const x = document.createElement("button");
        x.type = "button"; x.className = "pcDel"; x.textContent = "✕"; x.title = "Remove";
        x.onclick = () => { store.set("computers", savedPcs().filter((p) => p.url !== pc.url)); rows.delete(pc.url); draw(); };
        row.appendChild(x);
      }
      list.appendChild(row);
    };
    add({ name: store.get("selfName", "This PC"), url: here }, true);
    for (const pc of rows.values()) if (pc.url !== here) add(pc, false);
    $("pcsMsg").textContent = note || "";
  };
  draw(token ? "Looking for your other computers on Tailscale…" : "");
  if (!token) return;
  try {
    const r = await fetch("api/computers", { headers: { "X-Token": token }, cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    const j = await r.json();
    store.set("selfName", j.self);
    store.set("foundComputers", j.computers);
    for (const pc of j.computers) rows.set(pc.url, Object.assign({}, rows.get(pc.url), pc));
    draw(j.computers.length ? "" : "No other computers found on Tailscale. Install Remote Desktop on them, or add one by its address.");
  } catch (e) {
    draw("Couldn't look for other computers right now.");
  }
}
function openPcs() { renderPcs(); pcsDlg.showModal(); }
$("pcsBtn").onclick = openPcs;
$("loginPcs").onclick = openPcs;
$("pcAdd").onclick = () => {
  let addr = $("pcAddr").value.trim();
  if (!addr) return;
  if (!/^https?:\/\//.test(addr)) addr = "https://" + addr;
  let u;
  try { u = new URL(addr); } catch (e) { $("pcsMsg").textContent = "That address doesn't look right."; return; }
  if (!u.port && u.protocol === "https:") u.port = "8443";
  const url = u.origin + "/";
  const name = $("pcName").value.trim() || u.hostname.split(".")[0];
  store.set("computers", savedPcs().filter((p) => p.url !== url).concat([{ name, url }]));
  $("pcAddr").value = ""; $("pcName").value = "";
  renderPcs();
};

if (token) showRemote(); else showLogin();
