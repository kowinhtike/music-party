# AGENTS.md — guide for AI coding agents

This file is the entry point for any AI agent (or new developer) working on this repo.
Read it before changing code. User-facing docs are in `README.md` (Burmese).

## 1. What this project is

A local Wi-Fi "party audio" system for macOS. It captures the Mac's system audio
through the **BlackHole 2ch** virtual loopback device, delays it by a global
`L` milliseconds, plays it on the Mac speaker **and** streams it to phones/tablets
on the same LAN (plain browser page, no app install). Every output plays the same
frame at `capture_time + L`, so the perceived offset between devices is ~0.

- Backend: Python 3.13, `sounddevice` (PortAudio/CoreAudio), `numpy`, `fastapi` + `uvicorn`, `gradio` 6.x.
- Frontend: vanilla HTML/CSS/JS (no build step), WebSocket binary PCM + Web Audio API.
- Platform: macOS only in practice (BlackHole, CoreAudio device names).
- License: MIT. User docs: `README.md` (English), `README.my.md` (Burmese).

## 2. Run / commands

```bash
cd music-party
./start.sh                         # production launcher: blackhole source, L=700, port 8080
.venv/bin/python -m music_party --source blackhole --delay-ms 700 --port 8080
.venv/bin/python -m music_party --source tone --delay-ms 400     # 440 Hz test tone, no BlackHole needed
.venv/bin/python -m music_party --list                           # list CoreAudio devices
.venv/bin/python -m music_party --no-admin                       # disable Gradio at /admin
.venv/bin/python -m unittest discover -s tests -v                 # unit tests (stdlib only, no audio device)
node --check web/app.js && node --check web/worklet.js            # syntax-check the browser client
```

Long-running server: start with the Bash tool `run_in_background: true`
(`cd "<project>" && ./start.sh`). Stop with `pkill -f "music_party --source blackhole"`
(exit code 143 on the old task is expected and harmless).

URLs (Mac LAN IP is discovered in `__main__.lan_ip()`, e.g. 192.168.1.6):
- `http://<mac-ip>:8080/` — phone page (`web/index.html` + `app.js`)
- `http://127.0.0.1:8080/admin` — Gradio control panel
- `http://127.0.0.1:8080/api/status` — JSON snapshot (engine + clients)
- `POST http://127.0.0.1:8080/api/volume` — scripted volume/mute/solo/master

Prereqs: venv at `.venv` (see `requirements.txt`), BlackHole 2ch installed and
loaded (after install: `sudo killall coreaudiod`), macOS output device set to
BlackHole 2ch and **not muted** (muting kills the loopback signal). The server
process itself plays to the physical speakers (`find_output` prefers a device
whose name contains "speaker" and skips virtual ones).

## 3. Timing model (the core invariant — do not break)

- Sample rate is fixed at **48000 Hz, stereo, block = 480 frames (10 ms)**.
- Capture (`AudioEngine._push`) stamps every block with host monotonic ms:
  `capture_ms = anchor_ms + total_written / 48000 * 1000`, `playout_ms = capture_ms + L`.
  This `playout_ms` goes into the chunk header and is the *only* clock browsers need.
- **Mac speaker path (wall-clock locked)**: the output callback reads the ring at
  a fractional `playhead` that is locked to the wall clock, not to the buffer
  fill: `target_ph = (now_ms() - anchor_ms)/1000*sr - target_fill`, where
  `target_fill = mac_delay_ms`, `mac_delay_ms = max(20, L - mac_latency_ms)`.
  The slow controller (`corr = clamp(err/(target_fill*20), ±0.01)`,
  `playhead += frames*(1+corr)`) only absorbs the tiny residual / clock drift.
  So the speaker plays `capture + L` exactly (minus its own output latency).
  - **Do not go back to a fill-based playhead** (`playhead = total_written - target_fill`):
    BlackHole delivers audio in ~85 ms bursts and can run up to ~130 ms *ahead*
    of the wall clock, so the fill-based playhead ran ahead too — and in Mix mode
    the monitor vocal read `q = playhead + (L - M_monitor)` overtook the
    microphone write position (`_mic_written`), masking the voice to silence
    ("mic အသံ speaker မှာ မကြားရ"). With the wall lock, `q ≈ wall - (mac_latency
    + 30 ms)` always stays behind the mic write (measured 13–47 ms margin).
  - **Snap on re-anchor (`_relock_pending`)**: whenever `_push` pins a new anchor
    (first block or resync), set `_relock_pending = True`; `_output_cb` then
    snaps `playhead` to the new wall target. Without the snap the playhead stays
    primed against the old anchor and runs ~200 ms ahead of the timeline (this
    was the actual bug behind the missing vocal). `_relock()` clears the flag.
  - **Priming waits on the wall clock**: while `playhead < 0` (and anchored),
    each callback recomputes `playhead` from `now_ms()`, because the output
    stream starts ~100–250 ms before the first captured block arrives; counting
    frames from stream start made the Mac play ~250 ms early.
  - In `_output_cb` the `fill < frames + 2*SINC_HALF` underrun guard still
    applies; healthy live mix: `underruns 0`, `fill_ms` ≈ `target_fill_ms`
    (+0..+90 ms from BlackHole burst lead), `resyncs` only increments at
    startup / source switch.
- **Mac read is transparent (windowed-sinc)**: the callback reads the ring at the
  fractional `playhead` with a 48-tap Blackman-windowed sinc
  (`SINC_HALF = 24`, `_read_resampled`). At integer playhead the weights collapse
  to a unit impulse → **bit-exact source samples**; for the tiny drift ratio
  (`|corr| ≤ 1 %`, typically ~0.15 % ≈ 2.5 cents) the response is flat within
  0.05 dB up to 16 kHz (unit test `test_resampler_is_flat_across_audible_band`).
  Do **not** go back to linear interpolation (audibly dulls highs: −2.6 dB @
  10 kHz, −7.7 dB @ 16 kHz) and do **not** use whole-sample drop/repeat slips
  (at 0.15 % drift that is ~70 clicks/s → gritty "radio" texture).
- **Timeline re-anchor**: `anchor_ms` is only valid while capture runs
  continuously. After an input switch, pause, or restart, wall time advances
  while `total_written` does not, so the stamped `playout_ms` drifts into the
  past and browsers drop every chunk as late. Rule: whenever
  `anchor_ms is None` (first block) or `|t - (anchor_ms + total_written/sr*1000)| > TIMELINE_RESYNC_MS (150 ms)`,
  reset `anchor_ms = t - total_written/sr*1000` inside `_push`; also re-anchor
  in `_start_input` (tone and stream). Each re-anchor increments
  `EngineStats.resyncs` (shown in `/admin` status). Do not remove this or
  "no sound after switching input" comes back.
- **Minimum delay is 100 ms**: the Mac speaker path needs
  `L - mac_latency_ms` (> ~35 ms) of ring fill; below that the output starves
  (underruns) and phones get a negative lead. `on_delay` clamps to
  `MIN_DELAY_MS = 100`; the slider minimum is 100. `mac_delay_ms` still has its
  own `max(20, …)` floor for the low-level API.
- Changing `L` at runtime (`set_delay_ms` → `_apply_delay_locked`) recomputes
  `mac_delay_ms` and shifts `playhead` so the new fill is reached immediately.
  Phones just receive the new `playout_ms` in subsequent chunks.
- **Client side**: `playAt = ctxTimeForHost(playout_ms) + calibMs/1000`, where
  `ctxTimeForHost` is a single affine mapping hostMs → AudioContext time built
  once from `getOutputTimestamp()` and only re-anchored when it drifts > 15 ms.
  Recomputing the mapping per chunk adds ms-level jitter → audible clicks.
- Sync offset slider (`calibMs`, ±100 ms, localStorage `mp.calib`) is a per-device
  trim; positive = play later.

## 4. File map

```
music_party/
  __main__.py     argparse CLI, prints URLs, uvicorn.run(create_app(...))
  devices.py      CoreAudio discovery: print_devices, input_names, output_names,
                  find_input(substr) (accepts mono devices, >=1 channel; raises
                  LookupError if BlackHole missing), find_output(substr|None)
                  (prefers "speaker", skips virtual)
  audio_engine.py AudioEngine: capture thread/stream -> 20 s ring buffer ->
                  delayed Mac output + broadcast queue; soft_limit(); EngineStats;
                  mono input devices are opened with 1 channel and duplicated to
                  stereo in _capture_cb (snapshot reports input_channels);
                  runtime controls set_delay_ms / set_gain / set_mute / set_output /
                  set_source / snapshot()
  server.py       FastAPI: Client (per-connection outboxes), Hub (fan-out, volume /
                  master / mute / solo, persistence, client_rows), create_app():
                  /api/status, POST /api/volume, /ws, /admin (Gradio), no-cache
                  middleware, static mount of web/
  admin_ui.py     build_admin(engine, hub, phone_url): Gradio Blocks control panel
web/
  index.html      phone page markup + inline CSS (ids used by app.js)
  app.js          WS client, ping/pong clock sync, scheduling (worklet + buffers
                  fallback), soft clip, telemetry, HUD, resume logic
  worklet.js      PartyPlayer AudioWorkletProcessor (sample-accurate queue)
data/
  volumes.json    persisted per-IP volume trims + "__master__" (written by Hub, git-ignored)
tests/
  test_engine.py  HEADER struct + soft_limit() unit tests
  test_hub.py     Hub volume model (trim × master, mute, solo, persistence) + HTTP API tests
  test_devices.py device discovery with mocked sounddevice (mono mics included)
start.sh          launcher (blackhole, delay 700, port 8080, passes extra args)
README.md         English user docs (open-source landing page)
README.my.md      Burmese user docs (setup, control panel, options, cautions)
CONTRIBUTING.md   dev setup, PR checklist, conventions
SECURITY.md       LAN-only / no-auth scope, private vulnerability reporting
LICENSE           MIT
pyproject.toml    package metadata + ruff config
.github/workflows/ci.yml   CI: unittest + node --check on Ubuntu (needs libportaudio2)
```

## 5. Wire protocol (`/ws`)

Server → client:
- **Binary chunk**: 16-byte header `struct "<IId"` = `seq:uint32, frames:uint32,
  playout_ms:float64` (little-endian), followed by `frames * 2` **float32 LE**
  samples (L,R interleaved) — raw lossless float, no quantisation. `frames` is
  normally 480. (v13+; older clients expected int16.)
- **Text JSON**:
  - `{"type":"pong","id":..,"t0":client perf ms,"t1":server recv ms,"t2":server send ms}`
  - `{"type":"volume","value":<0..1>}` — the **effective** multiplier the phone
    should apply (`gain = localVol * value`; 0 means muted). Server computes
    `effective = 0 if muted else min(1, trim * master)`; the phone does not know
    about trims, master or mute separately.

Client → server (text JSON):
- `{"type":"ping","id":n,"t0":performance.now()}` every 500 ms.
- `{"type":"stats", ...}` at most every 2 s: `ver, ctxState, sr, vis, err, gain,
  winMin, batches, gap, time, full, minLead, mode, played, late, chunks, rtt, lead`.
  `winMin` = minimum `lead` seen in the stats window, ignoring samples < -500 ms
  (tab hidden / stall); reset to none after each send. Used by "Auto-tune L".

`lead` (ms) = `playAt - ctx.currentTime` at arrival; `lead ≈ L - network/browser delay`.

## 6. HTTP API

- `GET /api/status` → engine snapshot (`source, input, output, samplerate, delay_ms,
  mac_latency_ms, target_fill_ms, fill_ms, xruns_in, xruns_out, underruns, chunks,
  gain, muted`) plus `clients` (count) and `client_rows` (list, sorted by IP):
  `ip, connected_s, pings, last_ping_age_s, browser, mode, ver, ctx, sr, vis, err,
  client_gain, played, late, rtt_ms, lead_ms, chunks, batches, gap, time, full,
  min_lead, win_min, volume (trim), muted, effective`.
- `POST /api/volume` body forms (first matching key wins):
  - `{"master": 0.8}` → `Hub.set_master` (0..1)
  - `{"solo": "<ip>"}` → `Hub.solo`
  - `{"mute": "<ip>"|"all", "muted": true|false}` → `Hub.set_muted`
  - `{"ip": "<ip>"|"all"|"mac"|"__mac__"|"speaker", "value": 0..1}` → device trim,
    or Mac speaker gain (`engine.set_gain`)

## 7. Volume model (important)

- Each connected device has a persisted **trim** `Client.volume` (0..1), keyed by
  client IP in `data/volumes.json`. Mutes are **not** persisted (reset on restart).
- `Hub.master` (0..1, persisted as `"__master__"` in the same file) scales every
  device equally, preserving relative balance: `effective = trim * master`.
- `Client.muted` (set by Mute / Solo / Mute all) forces `effective = 0`.
- On connect, `Hub.attach` restores the saved trim and pushes the effective value.
- The phone additionally multiplies by its own local slider (localStorage `mp.vol`,
  0..1; a stored 0 is reset to 1 on load). Total phone gain = `local * effective`.
- **Everything is capped at 1.0 — the system is bit-transparent by design.**
  `Hub.MAX_EFFECTIVE = 1.0`, trims/master/engine gain are clamped to 0..1
  (admin sliders are 0–100 %). The user's requirement: "the sound must be
  identical to the original". Do not raise these caps again — > 1.0 saturates
  the waveform and sounds like "radio fx" (harsh, compressed).
  - Phone: PCM is float32 end-to-end (no 16-bit quantisation), gain node = 1.0,
    WaveShaper bypassed (`curve = null` in `applyGain()`), contiguous batches
    have **no fades**. Samples reach the speaker unmodified.
  - Mac: `_output_cb` reads through the same windowed-sinc resampler as §3
    (bit-exact at integer playhead, flat to 16 kHz when fractional). The vocal
    (Mix/Mic) is summed in before the speaker gain. `soft_limit()`
    (`SOFT_KNEE = 0.95`) is a dormant safety net that only runs when
    `engine.gain != 1.0` (impossible for in-range input now that gain ≤ 1.0)
    or when music + vocal exceed 1.0.
  - To make a quiet device louder, use its hardware volume keys, not digital
    gain. Lowering a trim below 100 % is still linear (same sound, quieter).

## 7b. Mix mode (karaoke) and microphone FX

- `source = "mix"` captures **BlackHole + microphone simultaneously** and sums
  them 1:1 into the ring. `engine.input_index/input_name` = primary (BlackHole),
  `engine.mic_index/mic_name` = microphone (`None` = system default input).
  `set_source("mix", mic_name)` switches the mic; `set_source("mic", name)` uses
  the mic alone; `"tone"` disables it.
- **Two rings, two delays (`mic_ring`, `_mic_pos`, `_mic_written`)**: the
  microphone has its **own** delay `M = mic_delay_ms` (20..1500, default 60),
  independent of the music delay `L`. Vocal blocks (after FX) are written into
  `mic_ring` at their **timeline position** — and because the mic runs on its
  own device clock (tens–hundreds of ppm from BlackHole / wall clock), the
  vocal is **resampled onto the wall-clock timeline** in `_write_mic_locked`
  (48-tap windowed sinc, rate = `1 + clamp(err/(sr*2), ±MIC_DRIFT_MAX 0.005)`,
  `err = target_end - (_mic_pos + n)`, where `target_end = (t - anchor)/1000*sr
  - frames`). One block is held back in `_mic_buf` (with `_mic_tail` as left
  context) as right-hand interpolation context (~10 ms latency). The first
  block after `_mic_realign` only seeds `_mic_pos = target_end - frames`.
  **Do not write the mic 1:1 again**: a 1:1 write lets the vocal drift against
  the music timeline, so phone chunks (emitted when the vocal is available) fall
  later and later behind their `playout_ms`, the client lead collapses from
  ~250 ms to ~0 and Wi-Fi devices start dropping batches as late (stutter,
  "အသံထစ်"). With the resampling, live `phone_lead_ms` stays ~212–254 ms and
  client `lead_ms` ~180 ms, `late` frozen. `_mic_written` is the exclusive
  valid upper bound. The music ring is untouched by the mic; both outputs read
  the vocal from `mic_ring` at different offsets:
  - **Mac monitor**: `M_monitor = min(L, max(M, mac_latency_ms + 30))`
    (`MONITOR_MARGIN_MS = 30`; default M 60 → 64.4 ms). `_output_cb` reads the
    vocal at `_mon_pos`, a position locked **behind the mic write**, not relative
    to the music playhead: `target = _mic_written - M_monitor*sr/1000`,
    `_mon_pos += frames*(1+corr_m)` with `corr_m = clamp((target-_mon_pos)/sr,
    ±MONITOR_DRIFT_MAX 0.003)` (sinc-interpolated, no clicks). `_mon_pos` is
    re-seeded (`None`) on `_mic_realign` / `_start_input`. Because it follows the
    mic clock, the monitoring latency is constant (measured −62…−52 ms behind
    the write for 20 s, vocal read RMS exactly equals the injected tone) and the
    voice can never be lost to mic-vs-music clock drift (mic, BlackHole and the
    speakers are separate device clocks, ~hundreds of ppm apart).
  - **Phones**: `M_phone = min(L, max(M, PHONE_MIC_MIN_MS = 280))`. `_push`
    queues `(emit_at, seq, playout_ms, pos, block)` in `_pending` (`emit_at =
    capture_ms + (L - M_phone) + PHONE_MIC_MARGIN_MS 30`); `_emit_loop` emits a
    chunk when `_phone_vocal_ready(pos, frames)` (`pos + (L - M_phone)*sr/1000 +
    frames <= _mic_written`) — i.e. by vocal **availability**, not wall time
    (a fixed wall-time emit underran every chunk after a few minutes of clock
    drift: `mix_underruns` climbed 100/s and phones got music only). If the mic
    stalls, the chunk is emitted without vocal after `MAX_VOCAL_WAIT_MS = 600`.
    `_build_phone_payload` sums music with the vocal at `pos + (L - M_phone)*
    sr/1000` (zeros + `stats.mix_underruns` if still missing). `_emit_loop`
    records `stats.phone_lead_ms = playout_ms - now` at emission (shown in the
    admin status as `phone lead … ms`; healthy ≈ 230–255 ms — if it shrinks,
    the vocal write is drifting again).
  - The old burst-tolerant FIFO (`_sec_buf` / `_sec_target`) is **gone** — do
    not reintroduce a FIFO between BlackHole and mic: the two devices' burst
    patterns differ and any fixed target either underruns or drops samples.
    Source `"mic"` (vocal only) runs `_silence_loop`, which pushes zero music
    blocks at 100 blocks/s to drive the timeline/chunks exactly like mix mode.
  - Healthy live mix: `chunks` ≈ 100/s, `underruns 0`, `xruns 0`,
    `mix_underruns 0` (frozen), `mic_monitor_delay_ms 64.4`,
    `mic_phone_delay_ms 280`.
- **Mic FX chain (`_process_mic`, `engine.mic_fx`, `set_mic_fx(**kw)`)**:
  applied to the microphone signal in `mic` and `mix` modes (not to BlackHole):
  `gain` 0..2 → `bass_db` ±12 (first-order low shelf ~180 Hz) → `treble_db` ±12
  (high shelf ~3.5 kHz) → `echo_level` 0..1 wet, `echo_delay_ms` 60..400,
  `echo_feedback` 0..0.8 (feedback delay line `_echo_buf`). Neutral settings
  (gain 1, 0 dB, echo 0) return the block untouched. Mic peaks > 1.0 are
  soft-limited. Snapshot exposes `mic_fx`. Admin UI section "Microphone FX" has
  6 sliders + presets Flat / Karaoke echo / Deep echo / Bass boost
  (`on_fx_preset`); Gradio auto-names the slider endpoints `/lambda`…`/lambda_5`
  and presets `/lambda_6`..`/lambda_9` (order: flat, karaoke, deep, bass).
- **Mic low cut / Voice clarity**: `mic_fx["low_cut_hz"]` 0..200 Hz (default 0 =
  off) is a one-pole high-pass (`y[n] = a*(y[n-1] + x[n] - x[n-1])`,
  `a = exp(-2π fc/sr)`, state `_fx_hp_x/_fx_hp_y`) applied right after gain,
  before the shelves — removes rumble/handling noise while leaving the voice
  band untouched. Presets: Flat, **Voice clarity** (gain 1.1, low cut 90 Hz,
  bass −1 dB, treble +4 dB, no echo), Karaoke echo, Deep echo, Bass boost.
- **Music EQ (optional, Flat = bit-exact bypass)**: `engine.music_eq`
  (`bass_db`, `treble_db`, ±12 dB) + `set_music_eq(**kw)` applies RBJ biquad
  shelves (low shelf 120 Hz, high shelf 4 kHz, Q 0.707, transposed DF2 state
  `_eq_state`, coefficients cached in `_eq_coef`) to the captured music in
  `_push` (`_eq_music`) — so Mac speaker AND phones get the same tone. When both
  gains are 0 `_eq_music` returns the block untouched (bit-exact, the default).
  Peaks > 1.0 after a boost are soft-limited. Admin section "Music EQ" has two
  sliders + presets Flat / Bass +5 / Treble +3 / Warm / Party; status shows
  `Music EQ · Flat (bit-exact…)` or the gains. `snapshot()["music_eq"]`.
- Status shows `Mix (karaoke) · BlackHole 2ch + 🎤 <mic> · mic underruns … ·
  phone lead … ms`, the mic FX line and the Music EQ line.

## 8. Browser client (`web/app.js`) — what to know before editing

- `start()` is triggered by the join button click (required for AudioContext).
  If `ctx.audioWorklet` exists (secure context: `https` or `localhost`) it uses
  `worklet.js` (`mode = "worklet"`). On plain `http://<lan-ip>` the page is not a
  secure context, so it falls back to `AudioBufferSourceNode` batching
  (`mode = "buffers"`). Both paths must keep working — test both.
- Buffers mode: `queueBuffer()` accumulates into `state.batch` and flushes only
  when `frames >= BATCH_FRAMES (4800 = 100 ms)` or when the incoming `playoutHost`
  jumps by > 6 ms from the batch's expected continuation (a real source
  discontinuity). `flushBatch(broken)` drops the batch as `late` if its start
  already passed, otherwise creates one AudioBuffer (float32 samples copied
  verbatim), and starts it at `startAt` (with `skip` if slightly late).
  **Fades are conditional:** `state.lastBatchEnd` records where the previous
  batch ends; a batch whose `startAt` is within half a sample of it and has no
  `skip` is *contiguous* → **no fade in**; a normal full flush (`broken=false`)
  gets **no fade out**. A 1 ms (48-frame) fade is applied only at real
  discontinuities: fade-in when not contiguous (first batch, gap, late start),
  fade-out when `broken=true` (`flushBatch(true)` from a gap flush or
  `maybeFlush`). This keeps boundary clicks away AND the waveform untouched.
  `maybeFlush()` (every 50 ms) only flushes a stale partial batch once
  `ctx.currentTime > startAt + 0.2`. **Never** add time-based early flushes in
  `queueBuffer`: after a stall it turns into a cascade of tiny late batches
  (one click each).
- Telemetry counters: `batches` (≈ chunks/10), `gap` (discontinuity flushes),
  `time` (stale partial flushes), `full` (full batches), `minLead`, `winMin`.
  Healthy device: `b ≈ ch/10`, `gap ≈ 0`, `time = 0`, `late = 0`, `min > 0`.
- AudioContext may be suspended by Android/iOS when the tab is hidden or the
  screen locks. `ensureRunning()` is called on `visibilitychange`, `pointerdown`,
  `touchstart`, `pageshow`, `focus`, `ctx.onstatechange` and a 500 ms interval;
  when suspended the button becomes "Tap to resume audio".
- `sendStats()` is called from `updateHud()` (every 500 ms, throttled to 2 s).
- Version string `ver` in `sendStats()` and the `?v=N` query on `/app.js` in
  `index.html` are bumped together on every client change. The server also sends
  `Cache-Control: no-store` for `/`, `/index.html`, `*.js` (devices used to keep
  stale JS across reloads — that caused hours of phantom bugs).

## 9. Admin UI (`music_party/admin_ui.py`, Gradio 6.34)

- `build_admin(engine, hub, phone_url)` returns `gr.Blocks` mounted at `/admin`.
- Sections: Delay (slider `.release` → `on_delay`, "Auto-tune L" button + note),
  Speaker playback (checkbox → `on_play`), Routing (output device, source radio,
  input device), Device volume (Master slider `.input` → `on_master`, Mute all /
  Unmute all buttons, and a dynamic per-device list), Status markdown, Phones
  markdown table. A `gr.Timer(1.0)` ticks `refresh` → `[status, clients, dev_state]`.
- **Per-device list** uses `@gr.render(inputs=[dev_state], triggers=[dev_state.change])`.
  `dev_state` holds entries `"<ip>"` or `"<ip>*"` (muted) with `"__mac__"` first
  for the Mac speaker. `refresh()` returns the list every tick, but the list only
  changes when the device set or mute flags change, so sliders are not rebuilt
  while dragging (verified: DOM node identity persists across ticks).
- **Gotcha**: `gr.Slider` inside `@gr.render` renders **disabled** unless you pass
  `interactive=True` explicitly (Gradio's interactive inference fails in render
  scope). Always pass it.
- Each row: caption (`device_caption`), slider `.input` → `on_device_volume`
  (Mac → `engine.set_gain`, phone → `hub.set_volume`), and for phones a `Solo`
  button (`on_solo`) and `Mute`/`Unmute` button (`on_device_mute`). Handlers
  return nothing; the 1 s timer refresh propagates state changes back into
  `dev_state` and re-renders captions/buttons.
- **Auto-tune L** (`on_auto_tune`): per connected client take the median of
  `Client.leads` (deque of last 6 `winMin` samples), let the client with the
  smallest median decide, `target = clamp(round5(L + 250 - worst), 150, 1500)`,
  `engine.set_delay_ms(target)`, returns updated slider value + a note. No
  samples yet → returns a message and leaves L unchanged.
- Gradio handlers can be called from tests via `gradio_client.Client("http://127.0.0.1:8080/admin/")`
  with `api_name="/on_delay"`, `"/on_auto_tune"`, etc.

## 10. Conventions / checklist for changes

1. Edit code; run `node --check web/app.js` and
   `.venv/bin/python -c "import ast; ast.parse(open(f).read())"` on touched Python files.
2. If the browser client changed: bump `ver` in `sendStats()` **and** `?v=N` in
   `web/index.html`. If a new telemetry field is added, update all four places:
   `app.js sendStats()` → `server.py` stats dict → `Client`/`client_rows` →
   `admin_ui.py` Phones table. Keep field names in `client_rows` snake_case.
3. Restart the server (`pkill -f "music_party --source blackhole"` then
   `./start.sh` in background) and verify `/api/status` (underruns 0, clients,
   delay). Restarting resets L to `start.sh`'s default (700) and clears mutes;
   trims and master survive.
4. Do not commit/leave test artifacts in the repo; ad-hoc test scripts belong in `/tmp`.
5. Comments, identifiers, docs and this file are in English; `README.my.md` holds
   the Burmese user docs.
6. Run `.venv/bin/python -m unittest discover -s tests -v` — it must stay green.
   Tests never open audio devices: `Hub` is tested with a dummy engine and
   `create_app(..., admin=False)` with `FakeEngine` from `tests/test_hub.py`.

## 11. Testing & debugging recipes

```bash
curl -s http://127.0.0.1:8080/api/status | python3 -m json.tool        # live snapshot
curl -s -X POST http://127.0.0.1:8080/api/volume -H 'Content-Type: application/json' \
     -d '{"master":0.5}'                                               # master fader
# ... {"ip":"192.168.1.5","value":0.6} | {"ip":"mac","value":1.0} | {"mute":"all","muted":true} | {"solo":"192.168.1.5"}
```

- **Fake client** (no browser): connect to `ws://127.0.0.1:8080/ws` with the venv's
  `websockets`, send `ping` and `stats` JSON periodically (see the `stats` fields
  in §5) — useful to test Hub volume/mute/solo and Auto-tune (`winMin`).
- **Headless Chrome via CDP** (pattern used throughout this project): launch
  `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new
  --remote-debugging-port=93xx --user-data-dir=/tmp/chrome-xxx-profile --no-sandbox
  --disable-gpu --disable-dev-shm-usage --mute-audio
  --autoplay-policy=no-user-gesture-required about:blank`, then drive it with
  `websockets` + `Runtime.evaluate` / `Input.dispatch*`. Open
  `http://127.0.0.1:8080/` to exercise **worklet** mode and
  `http://<lan-ip>:8080/` to exercise **buffers** mode. Click `#startBtn`, wait
  ~14 s, read `state.late`, `state.played`, `state.lead`, `state.mode`.
  Note: headless Chrome's UA is `X11; Linux x86_64` — the same string a real
  Android tablet sends in Chrome "Desktop site" mode, so don't use UA alone to
  tell them apart (check `--user-data-dir` process or IP).
- Expected LAN/buffers result at L=700: `late 0`, `played ≈ chunks`, `lead ≈ 700-750 ms`.
- Real phones: `late` slowly creeping (≈0.2–0.5 % of chunks) is normal; large
  `min_lead` negatives or `vis=1` mean the tab was backgrounded/screen locked.

## 12. Known pitfalls & past bugs (don't re-introduce)

| Symptom | Cause | Fix already in code |
|---|---|---|
| Phone "Tap to join" silent | AudioWorklet unavailable on http LAN | buffers fallback mode |
| Stutter / clicks every ~100 ms | per-chunk AudioBufferSourceNode (100/s) | batching 4800 frames |
| "bick bick" ticks | `getOutputTimestamp()` read per chunk → jitter | single affine anchor |
| Cascade of late batches after a stall | time-based early flush | flush only on full batch or real gap; `maybeFlush` after startAt+0.2 |
| Batch boundary click | step between buffers | 1 ms fade only at non-contiguous starts / broken ends (`flushBatch`) |
| Mic choppy / dropped in Mix | A FIFO between BlackHole bursts and the mic (removed) | Mic has its own ring (`mic_ring`) and delay `M`; music and vocal are summed per output, no FIFO |
| Mic not heard on the Mac speaker in Mix | Fill-based playhead ran ahead of the mic write, or playhead primed against a stale anchor after the first-block resync | Wall-clock locked playhead + `_relock_pending` snap on re-anchor + wall-clock priming |
| Phone mix loses the vocal after a few minutes | Chunks emitted at a fixed wall time while the mic runs on its own clock (vocal not yet written) | Monitor reads behind `_mic_written`; phone chunks emitted when `_phone_vocal_ready` (mic write position), not wall time |
| Wi-Fi devices stutter / late chunks grow over minutes | Mic written 1:1 on its own clock → vocal drifts vs timeline → phone emission lead collapses | Resample mic onto the wall timeline (`_write_mic_locked`, ±0.5 % rate trim); watch `phone_lead_ms` stay ~250 ms; client buffers batch 50 ms (`BATCH_FRAMES = 2400`, v14) |
| "Radio fx" on phones | effective gain > 1.0 into tanh limiter | all gains capped at 1.0; limiter bypassed (`curve = null`) |
| "Muffled" Mac sound | linear interpolation resampling | 48-tap windowed-sinc `_read_resampled` |
| Devices keep running old JS after reload | browser cache | `no-store` headers + `?v=N` |
| Tablet silent | AudioContext suspended after backgrounding / local slider saved at 0 % | `ensureRunning()` + reset 0 % localVol |
| Gradio sliders greyed out | missing `interactive=True` inside `gr.render` | explicit `interactive=True` |
| `brew install switchaudio-osx` fails | sandbox (`sandbox-exec`) | user switches output manually in System Settings |
| `--source blackhole` → LookupError | BlackHole not loaded by coreaudiod | `sudo killall coreaudiod` |
| `timeout` command missing on macOS | — | use background tasks, not `timeout` |

## 13. Not implemented yet (candidate next steps)

- HTTPS (e.g. mkcert) so phones get AudioWorklet + `navigator.wakeLock` on LAN.
- `/dj` page: phone-friendly remote (master ±, mute all, per-device mute, delay ±, Mac on/off).
- Device names (IP → label), volume/delay presets, QR code on `/admin`.
- launchd auto-start; Opus encoding (PCM is ~1.5 Mbps per client); adaptive
  resampling (`soxr`) / Aggregate Device for long sessions; level meters.
