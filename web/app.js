// Music Party — phone client.
//
// Flow: tap "Tap to join audio" -> start() creates the AudioContext (worklet
// mode on https/localhost, "buffers" batching fallback on plain http LAN),
// connects /ws, pings for the host clock offset, then onAudio() schedules each
// chunk at playout_ms (host capture time + global delay L) mapped through one
// stable affine anchor (setAnchor / ctxTimeForHost). Audio graph:
//   [worklet or AudioBufferSourceNode] -> gain (localVol * remoteVol)
//     -> WaveShaper soft limiter -> destination
// BIT-TRANSPARENT BY DESIGN: PCM arrives as float32 (no 16-bit quantisation),
// the gain node is 1.0, the WaveShaper limiter is BYPASSED (curve = null), and
// consecutive batches are scheduled without edge fades. The server caps every
// gain at 1.0, so the shaper is only a safety net if a curve is ever set.
// 1 ms fades are applied ONLY where a real discontinuity exists (first batch,
// gap flush, late start) so boundaries between contiguous batches stay exact.
// Telemetry goes back to the server via sendStats() (see AGENTS.md §5, §8).
// When changing anything here, bump `ver` below AND the ?v= query in index.html.
const $ = (id) => document.getElementById(id);

const state = {
  ws: null,
  ctx: null,
  node: null,
  gain: null,
  shaper: null,
  clipCurve: null,
  mode: "none", // "worklet" | "buffers"
  offset: null, // hostMs = performance.now() + offset
  rtt: null,
  samples: [],
  pending: new Map(),
  pingId: 0,
  pingTimer: null,
  calibMs: Number(localStorage.getItem("mp.calib") || 0),
  localVol: Number(localStorage.getItem("mp.vol") || 1),
  remoteVol: 1.0,
  chunks: 0,
  played: 0,
  late: 0,
  lead: 0,
  minLead: 1e9,
  winMinLead: 1e9, // min lead inside the current stats window (ignores stalls < -500 ms)
  batches: 0,
  gapFlushes: 0,
  timeFlushes: 0,
  fullFlushes: 0,
  anchor: null, // stable hostMs -> AudioContext-time mapping
  batch: null,
  lastBatchEnd: null, // ctx time where the last scheduled batch ends (null = discontinuity)
  lastChunkAt: 0,
  lastStatsAt: 0,
  error: "",
};

function setPill(text, cls) {
  const el = $("pill");
  el.textContent = text;
  el.className = "pill " + (cls || "");
}

function fmtMs(v) {
  return (v >= 0 ? "+" : "") + v.toFixed(1) + " ms";
}

function sendStats() {
  if (!state.ws || state.ws.readyState !== 1) return;
  const now = Date.now();
  if (now - state.lastStatsAt < 2000) return;
  state.lastStatsAt = now;
  try {
    state.ws.send(
      JSON.stringify({
        type: "stats",
        ver: "v14",
        ctxState: state.ctx ? state.ctx.state : "none",
        sr: state.ctx ? state.ctx.sampleRate : 0,
        vis: document.hidden ? 1 : 0,
        err: state.error || "",
        gain: Math.round(state.localVol * state.remoteVol * 100) / 100,
        winMin: state.winMinLead > 1e8 ? null : Math.round(state.winMinLead),
        batches: state.batches,
        gap: state.gapFlushes,
        time: state.timeFlushes,
        full: state.fullFlushes,
        minLead: state.minLead > 1e8 ? null : state.minLead,
        mode: state.mode,
        played: state.played,
        late: state.late,
        chunks: state.chunks,
        rtt: state.rtt,
        lead: state.lead,
      })
    );
    state.winMinLead = 1e9;
  } catch (e) {
    /* socket closing */
  }
}

function updateHud() {
  $("offset").textContent = state.offset === null ? "—" : fmtMs(state.offset);
  $("rtt").textContent = state.rtt === null ? "—" : state.rtt.toFixed(1) + " ms";
  $("chunks").textContent = String(state.chunks);
  $("played").textContent = String(state.played);
  $("late").textContent = String(state.late);
  $("lead").textContent = state.ctx ? state.lead + " ms" : "—";
  $("ctxstate").textContent = state.ctx ? state.ctx.state : "—";
  $("mode").textContent = state.mode === "none" ? "—" : state.mode;
  $("volNow").textContent = Math.round(state.localVol * state.remoteVol * 100) + "%";
  syncButton();

  let hint;
  if (state.error) {
    hint = "Error: " + state.error;
  } else if (!state.ctx) {
    hint = "Tap the button above to start audio.";
  } else if (state.ctx.state !== "running") {
    hint = "Audio is " + state.ctx.state + " — tap 'Tap to resume audio' (or any button) to turn it back on.";
  } else if (!state.ws || state.ws.readyState !== 1) {
    hint = "Connecting to the server…";
  } else if (state.offset === null) {
    hint = "Measuring clock offset…";
  } else if (state.chunks === 0) {
    hint = "Connected, waiting for audio from the server…";
  } else if (Date.now() - state.lastChunkAt > 2500) {
    hint = "No audio arriving from the server — is the server still running?";
  } else if (document.hidden) {
    hint = "Tab is in the background — audio may stop. Keep it open.";
  } else if (state.localVol * state.remoteVol <= 0.001) {
    hint = "Volume is 0% on this device — raise the Volume slider below (or in the control panel).";
  } else if (state.late > 0) {
    hint = "Playing, but " + state.late + " chunks were late — raise the delay L in the control panel.";
  } else {
    hint = "Playing. Keep this tab open and the screen on.";
  }
  $("hint").textContent = hint;
  sendStats();
}

async function ensureRunning() {
  const ctx = state.ctx;
  if (!ctx || ctx.state === "running" || ctx.state === "closed") return;
  try {
    await ctx.resume();
  } catch (e) {
    /* resume needs a user gesture; the next tap will retry */
  }
  syncButton();
  updateHud();
}

function syncButton() {
  const btn = $("startBtn");
  if (!state.ctx) return;
  const ok = state.ctx.state === "running";
  btn.disabled = ok;
  btn.textContent = ok ? "Joined" : "Tap to resume audio";
}

async function start() {
  if (state.ctx) {
    await ensureRunning();
    updateHud();
    return;
  }
  state.error = "";
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    let ctx;
    try {
      ctx = new AC({ sampleRate: 48000, latencyHint: "interactive" });
    } catch (e) {
      ctx = new AC({ latencyHint: "interactive" });
    }

    const gain = ctx.createGain();
    // Safety limiter, only active above 100% gain (see applyGain): linear below
    // 0.95, tanh knee up to 1.0 so boosted peaks don't hard-clip (no added
    // latency). At <= 100% the shaper is bypassed and the sound is untouched.
    const shaper = ctx.createWaveShaper();
    shaper.oversample = "2x";
    state.shaper = shaper;
    gain.connect(shaper);
    shaper.connect(ctx.destination);

    const useWorklet = !!(ctx.audioWorklet && ctx.audioWorklet.addModule);
    if (useWorklet) {
      await ctx.audioWorklet.addModule("/worklet.js?v=13");
      const node = new AudioWorkletNode(ctx, "party-player", {
        numberOfInputs: 0,
        numberOfOutputs: 1,
        outputChannelCount: [2],
      });
      node.connect(gain);
      node.port.onmessage = (e) => {
        const d = e.data;
        if (d && d.type === "stats") {
          state.played = d.played;
          state.late = d.late;
        }
      };
      state.node = node;
      state.mode = "worklet";
    } else {
      // Plain http:// on a LAN IP is not a secure context, so AudioWorklet is
      // unavailable. Fall back to scheduling AudioBufferSourceNodes instead.
      state.mode = "buffers";
    }

    state.ctx = ctx;
    state.gain = gain;
    applyGain();
    ctx.onstatechange = () => {
      updateHud();
      if (ctx.state !== "running") ensureRunning();
    };
    if (ctx.state === "suspended") await ctx.resume();

    $("startBtn").textContent = "Joined";
    $("startBtn").disabled = true;
    $("testBtn").hidden = false;
    connect();
  } catch (err) {
    state.error = String((err && err.message) || err);
    setPill("error", "warn");
  }
  updateHud();
}

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    setPill("connected", "ok");
    clearInterval(state.pingTimer);
    state.pingTimer = setInterval(ping, 500);
    ping();
    updateHud();
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data === "string") {
      try {
        onControl(JSON.parse(ev.data));
      } catch (e) {
        /* ignore malformed control frames */
      }
    } else {
      onAudio(ev.data);
    }
  };
  ws.onclose = () => {
    setPill("reconnecting", "warn");
    clearInterval(state.pingTimer);
    setTimeout(connect, 1000);
    updateHud();
  };
  ws.onerror = () => setPill("socket error", "warn");
  state.ws = ws;
}

function ping() {
  if (!state.ws || state.ws.readyState !== 1) return;
  const id = ++state.pingId;
  const t0 = performance.now();
  state.pending.set(id, t0);
  if (state.pending.size > 50) {
    const first = state.pending.keys().next().value;
    state.pending.delete(first);
  }
  state.ws.send(JSON.stringify({ type: "ping", id, t0 }));
}

function onControl(msg) {
  if (msg.type === "volume") {
    state.remoteVol = Math.max(0, Math.min(4, Number(msg.value) || 0));
    applyGain();
    updateHud();
    return;
  }
  if (msg.type !== "pong") return;
  const t3 = performance.now();
  const t0 = state.pending.get(msg.id);
  state.pending.delete(msg.id);
  if (t0 === undefined) return;

  const rtt = t3 - t0 - (msg.t2 - msg.t1);
  const offset = (msg.t1 - t0 + (msg.t2 - t3)) / 2;
  state.samples.push({ rtt, offset });
  if (state.samples.length > 15) state.samples.shift();

  let best = state.samples[0];
  for (const s of state.samples) if (s.rtt < best.rtt) best = s;
  state.offset = best.offset;
  state.rtt = best.rtt;
  setAnchor();
  updateHud();
}

// One affine mapping (hostMs -> AudioContext render time) is established once
// and reused for every chunk. Recomputing it per chunk adds a few ms of noise,
// which shows up as clicks at batch boundaries.
function setAnchor() {
  const ctx = state.ctx;
  if (!ctx || state.offset === null) return;
  const perfNow = performance.now();
  const ts = ctx.getOutputTimestamp ? ctx.getOutputTimestamp() : null;
  let ctxAtPerf;
  if (ts && ts.contextTime > 0 && ts.performanceTime > 0) {
    ctxAtPerf = ts.contextTime + (perfNow - ts.performanceTime) / 1000;
  } else {
    ctxAtPerf = ctx.currentTime - (ctx.outputLatency || 0);
  }
  const a = { hostMs: perfNow + state.offset, ctxTime: ctxAtPerf };
  if (!state.anchor) {
    state.anchor = a;
    return;
  }
  const predicted = state.anchor.ctxTime + (a.hostMs - state.anchor.hostMs) / 1000;
  if (Math.abs(predicted - a.ctxTime) > 0.015) state.anchor = a;
}

function ctxTimeForHost(hostMs) {
  const a = state.anchor;
  if (!a) return state.ctx.currentTime;
  return a.ctxTime + (hostMs - a.hostMs) / 1000;
}

// ---- buffers fallback: batch ~100 ms of PCM into one AudioBufferSourceNode ---
const BATCH_FRAMES = 2400;  // 50 ms: half the lead needed to complete a batch on jittery Wi-Fi

function queueBuffer(pcm, frames, playoutHost, playAt) {
  const ctx = state.ctx;
  const b = state.batch;
  if (b) {
    const expectHost = b.startHost + (b.frames / 48000) * 1000;
    // Only a real discontinuity in the source stream ends a batch early. Never
    // flush just because time is short: a burst after a stall would otherwise
    // turn into a cascade of tiny, already-late batches (one click each).
    if (Math.abs(playoutHost - expectHost) > 6) {
      state.gapFlushes++;
      flushBatch(true);
    }
  }
  if (!state.batch) state.batch = { startHost: playoutHost, startAt: playAt, frames: 0, parts: [] };
  state.batch.parts.push({ pcm: pcm.slice(), frames });
  state.batch.frames += frames;
  if (state.batch.frames >= BATCH_FRAMES) {
    state.fullFlushes++;
    flushBatch(false);
  }
}

// `broken` = the stream is known to stop/discontinue after this batch (gap or
// timeout flush) -> fade out. Normal full batches continue seamlessly into the
// next batch and get NO fades, so the samples reach the speakers untouched.
function flushBatch(broken) {
  const b = state.batch;
  state.batch = null;
  if (!b || !state.ctx) return;
  state.batches++;
  const ctx = state.ctx;
  const now = ctx.currentTime;
  const total = b.frames;
  const dur = total / 48000;
  if (b.startAt + dur < now) {
    state.late++;
    state.lastBatchEnd = null;
    return;
  }
  const buf = ctx.createBuffer(2, total, 48000);
  const l = buf.getChannelData(0);
  const r = buf.getChannelData(1);
  let off = 0;
  for (const part of b.parts) {
    const p = part.pcm;
    for (let i = 0; i < part.frames; i++) {
      l[off + i] = p[2 * i];
      r[off + i] = p[2 * i + 1];
    }
    off += part.frames;
  }
  const when = Math.max(b.startAt, now + 0.005);
  const skip = Math.min(Math.max(0, when - b.startAt), dur);
  // Contiguous with the previous batch (sample-accurate start, nothing skipped)?
  const contiguous =
    skip === 0 && state.lastBatchEnd !== null && Math.abs(b.startAt - state.lastBatchEnd) < 0.5 / 48000;
  // 1 ms fade only at real discontinuities, so boundaries between contiguous
  // batches never produce a step click ("bick") AND never dip the waveform.
  const FADE = 48;
  if (total > 2 * FADE) {
    if (!contiguous) {
      for (let i = 0; i < FADE; i++) {
        const g = i / FADE;
        l[i] *= g;
        r[i] *= g;
      }
    }
    if (broken) {
      for (let i = 0; i < FADE; i++) {
        const g = i / FADE;
        l[total - 1 - i] *= g;
        r[total - 1 - i] *= g;
      }
    }
  }
  const src = ctx.createBufferSource();
  src.buffer = buf;
  src.connect(state.gain);
  src.start(when, skip);
  src.onended = () => {
    try {
      src.disconnect();
    } catch (e) {
      /* already gone */
    }
  };
  state.lastBatchEnd = b.startAt + dur;
  state.played += Math.round(total / 480);
}

function maybeFlush() {
  const b = state.batch;
  // Flush a partial batch only once its start time has already passed, so the
  // remainder is dropped cleanly instead of piling up.
  if (b && state.ctx && state.ctx.currentTime > b.startAt + 0.2) {
    state.timeFlushes++;
    flushBatch(true);
  }
}

function onAudio(buf) {
  if (!state.ctx || state.offset === null) return;
  const dv = new DataView(buf);
  const frames = dv.getUint32(4, true);
  const playoutHost = dv.getFloat64(8, true);
  const pcm = new Float32Array(buf, 16, frames * 2); // lossless float32 stereo
  const playAt = ctxTimeForHost(playoutHost) + state.calibMs / 1000;
  state.chunks++;
  state.lastChunkAt = Date.now();
  state.lead = Math.round((playAt - state.ctx.currentTime) * 1000);
  if (state.lead < state.minLead) state.minLead = state.lead;
  // Windowed minimum used by the "Auto-tune L" button; stalls below -500 ms
  // (tab hidden, screen locked) are ignored so they don't inflate the delay.
  if (state.lead > -500 && state.lead < state.winMinLead) state.winMinLead = state.lead;
  if (state.mode === "worklet") {
    state.node.port.postMessage({ playAt, pcm }, [pcm.buffer]);
  } else {
    queueBuffer(pcm, frames, playoutHost, playAt);
  }
  if ((state.chunks & 15) === 0) updateHud();
}

function softClipCurve(n = 8192, knee = 0.95) {
  const c = new Float32Array(n);
  const span = 1 - knee;
  for (let i = 0; i < n; i++) {
    const x = (i / (n - 1)) * 2 - 1;
    const a = Math.abs(x);
    c[i] = a <= knee ? x : Math.sign(x) * (knee + span * Math.tanh((a - knee) / span));
  }
  return c;
}

// Total gain = local (this phone's slider) x remote (admin trim x master).
// <= 1.0 -> pure linear gain, limiter bypassed -> identical to the source.
// > 1.0  -> limiter catches only the peaks that would exceed full scale.
function applyGain() {
  const g = state.localVol * state.remoteVol;
  if (state.gain) state.gain.gain.value = g;
  if (state.shaper) {
    if (g > 1.0005) {
      if (!state.clipCurve) state.clipCurve = softClipCurve();
      state.shaper.curve = state.clipCurve;
    } else {
      state.shaper.curve = null;
    }
  }
}

function beep() {
  if (!state.ctx) {
    start().then(beep);
    return;
  }
  const ctx = state.ctx;
  if (ctx.state !== "running") ctx.resume();
  const osc = ctx.createOscillator();
  const g = ctx.createGain();
  osc.type = "sine";
  osc.frequency.value = 880;
  g.gain.value = 0.35;
  osc.connect(g);
  g.connect(ctx.destination);
  osc.start();
  osc.stop(ctx.currentTime + 0.5);
}

function initControls() {
  const calib = $("calib");
  calib.value = String(state.calibMs);
  $("calibVal").textContent = fmtMs(state.calibMs);
  calib.addEventListener("input", () => {
    state.calibMs = Number(calib.value);
    localStorage.setItem("mp.calib", String(state.calibMs));
    $("calibVal").textContent = fmtMs(state.calibMs);
  });

  const vol = $("vol");
  // A volume slider left at 0% in an earlier session makes the device silently
  // "play" forever — start at 100% instead.
  if (!(state.localVol > 0.01)) {
    state.localVol = 1;
    localStorage.setItem("mp.vol", "1");
  }
  vol.value = String(Math.round(state.localVol * 100));
  $("volVal").textContent = Math.round(state.localVol * 100) + "%";
  vol.addEventListener("input", () => {
    state.localVol = Number(vol.value) / 100;
    localStorage.setItem("mp.vol", String(state.localVol));
    $("volVal").textContent = Math.round(state.localVol * 100) + "%";
    applyGain();
  });

  $("startBtn").addEventListener("click", start);
  $("testBtn").addEventListener("click", beep);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) ensureRunning();
    updateHud();
  });
  // Android/iOS browsers may suspend the AudioContext when the tab is hidden or
  // the screen locks. Any touch, focus or page show brings it back.
  window.addEventListener("pointerdown", ensureRunning, { passive: true });
  window.addEventListener("touchstart", ensureRunning, { passive: true });
  window.addEventListener("pageshow", ensureRunning);
  window.addEventListener("focus", ensureRunning);
  setInterval(() => {
    ensureRunning();
    updateHud();
  }, 500);
  setInterval(maybeFlush, 50);
}

initControls();
