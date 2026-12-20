"""Capture -> timestamped ring buffer -> delayed playout + broadcast chunks.

Model
-----
Every captured frame is stamped with a host monotonic time ``t`` (ms).
It becomes audible at ``t + delay_ms`` on every output:

* Mac speaker  — the output callback reads the ring buffer at
  ``write_pos - target_fill`` (a PI controller keeps the fill locked so the
  read pointer tracks the capture clock, absorbing slow clock drift).
* Browsers     — each chunk carries ``playout_ms`` and is scheduled client-side.

All outputs therefore agree on the same timeline, so the relative offset
between devices is ~0 even though the absolute latency is L.

Karaoke ("mix" / "mic" sources): the microphone has its **own** delay M
(``mic_delay_ms``), independent of the music delay L:

* Mac monitor: the voice is heard ``M_monitor = max(M, mac_latency + 30 ms)``
  after it was sung — near real-time, so the singer hears themselves while
  singing along to the (delayed) music. The monitor reads ``mic_ring`` at a
  fixed distance behind the microphone *write* position (following the mic
  clock with a tiny sinc-interpolated rate trim), so the latency stays
  constant and the voice can never be lost to clock drift.
* Phones: the voice is placed in the stream so it stays aligned with the music
  they play, which needs at least ``PHONE_MIC_MIN_MS`` of transmission lead:
  ``M_phone = max(M, 280 ms)``. Chunks are therefore emitted once the matching
  vocal samples exist (``_phone_vocal_ready``), not at a fixed wall time.
* Both read the same ``mic_ring`` (vocal indexed by timeline position) at
  different offsets, so one microphone feeds both mixes without a FIFO.

Everything can be changed at runtime from the admin UI: delay, mic delay,
speaker playback (mute/gain), output device, source and mic FX.
"""

from __future__ import annotations

import math
import queue
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass

import numpy as np
import sounddevice as sd

from . import devices

HEADER = struct.Struct("<IId")  # seq, frames, playout_ms (16 bytes)

MIN_MAC_DELAY_MS = 20.0
TIMELINE_RESYNC_MS = 150.0  # re-pin the capture timeline when it drifts this far from wall clock
SOFT_KNEE = 0.95  # only peaks above this are soft-limited (and only when speaker gain > 1.0; gain is capped at 1.0)
SINC_HALF = 24  # half-width of the windowed-sinc resampler (48 taps) used for clock-drift reads
PHONE_MIC_MIN_MS = 280.0  # phones need at least this much vocal lead (minus 30 ms margin -> 250 ms effective)
PHONE_MIC_MARGIN_MS = 30.0  # extra wait before emitting a chunk so the vocal samples are in mic_ring
MONITOR_MARGIN_MS = 30.0  # monitor vocal must be captured before the output callback reads it
MONITOR_DRIFT_MAX = 0.003  # max rate trim (±0.3 %) of the monitor vocal reader (follows the mic clock)
MAX_VOCAL_WAIT_MS = 600.0  # emit a phone chunk without vocal if the mic has not delivered it by then
MIC_DRIFT_MAX = 0.005  # max rate trim (±0.5 %) when resampling the mic onto the timeline


def soft_limit(x: np.ndarray, knee: float = SOFT_KNEE) -> np.ndarray:
    """Linear below ``knee``, smoothly saturating towards ±1 above it.

    Safety net only: with gain capped at 1.0 it never engages for normal
    in-range input, so the Mac path stays bit-transparent."""
    a = np.abs(x)
    over = a > knee
    if not over.any():
        return x
    y = np.array(x, dtype=np.float32, copy=True)
    span = 1.0 - knee
    y[over] = np.sign(x[over]) * (knee + span * np.tanh((a[over] - knee) / span))
    return y


def now_ms() -> float:
    return time.monotonic_ns() / 1_000_000.0


@dataclass
class EngineStats:
    fill_ms: float = 0.0
    target_ms: float = 0.0
    xruns_in: int = 0
    xruns_out: int = 0
    underruns: int = 0
    resyncs: int = 0
    mix_underruns: int = 0  # vocal samples not yet captured when a mix needed them
    mix_drops: int = 0  # unused (kept for API compatibility)
    phone_lead_ms: float = 0.0  # playout_ms - now at phone chunk emission (healthy ~230-260 ms)
    chunks: int = 0


class AudioEngine:
    def __init__(
        self,
        source: str = "blackhole",
        input_device: str | None = None,
        output_device: str | None = None,
        samplerate: int = 48000,
        channels: int = 2,
        delay_ms: float = 400.0,
        mac_latency_ms: float | None = None,
        block: int = 480,
        ring_seconds: float = 20.0,
        tone_hz: float = 440.0,
        tone_amp: float = 0.05,
        mic_delay_ms: float = 60.0,
    ) -> None:
        self.sr = int(samplerate)
        self.channels = int(channels)
        self.block = int(block)
        self.delay_ms = float(delay_ms)
        self.mic_delay_ms = float(mic_delay_ms)  # vocal delay M (monitor), independent of L
        self.source = source
        self._mic_active = source in ("mix", "mic")
        self.tone_hz = tone_hz
        self.tone_amp = tone_amp
        self.gain = 1.0
        self.muted = False

        # --- device resolution -------------------------------------------------
        # source: "blackhole" | "mic" (vocal only) | "mix" (BlackHole + mic, karaoke) | "tone"
        self.input_index: int | None = None
        self.input_name = "tone generator"
        self.mic_index: int | None = None
        self.mic_name = ""
        if source == "tone":
            pass
        elif source == "mix":
            self.input_index = devices.find_input("blackhole")
            self.input_name = sd.query_devices(self.input_index)["name"]
            if input_device:
                self.mic_index = devices.find_input(input_device)
                self.mic_name = sd.query_devices(self.mic_index)["name"]
            else:
                self.mic_name = sd.query_devices(kind="input")["name"]
        elif source == "mic":
            if input_device:
                self.mic_index = devices.find_input(input_device)
                self.mic_name = sd.query_devices(self.mic_index)["name"]
            else:
                self.mic_name = sd.query_devices(kind="input")["name"]
            self.input_name = self.mic_name
        elif input_device:
            self.input_index = devices.find_input(input_device)
            self.input_name = sd.query_devices(self.input_index)["name"]
        elif source == "blackhole":
            self.input_index = devices.find_input("blackhole")
            self.input_name = sd.query_devices(self.input_index)["name"]

        self.output_index = devices.find_output(output_device)
        self.output_name = sd.query_devices(self.output_index)["name"]
        self._mac_latency_override = mac_latency_ms
        if mac_latency_ms is None:
            mac_latency_ms = self._probe_mac_latency(self.output_index)
        self.mac_latency_ms = float(mac_latency_ms)
        self.mac_delay_ms = max(MIN_MAC_DELAY_MS, self.delay_ms - self.mac_latency_ms)

        self.size = int(self.sr * ring_seconds)
        self.ring = np.zeros((self.size, self.channels), dtype=np.float32)  # music (system audio)
        self.mic_ring = np.zeros((self.size, self.channels), dtype=np.float32)  # vocal, timeline-indexed
        self._ar = np.arange(self.block, dtype=np.int64)

        self._sinc_k = np.arange(-SINC_HALF + 1, SINC_HALF + 1, dtype=np.float64)

        self.lock = threading.Lock()
        self.total_written = 0          # absolute sample index of next write (system timeline)
        self.playhead = 0.0             # absolute (fractional) sample being played
        self.anchor_ms: float | None = None
        self._relock_pending = False    # timeline was re-pinned: snap playhead to wall clock
        self.seq = 0
        self.stats = EngineStats()
        self.chunks: queue.Queue[bytes] = queue.Queue(maxsize=300)

        self.target_fill = self.mac_delay_ms / 1000.0 * self.sr
        self.stats.target_ms = self.mac_delay_ms
        self.playhead = -self.target_fill

        self._out_stream: sd.OutputStream | None = None
        self._in_streams: list[sd.InputStream] = []
        self._in_ch = self.channels  # channels actually opened on the primary input (1 for mono mics)
        self._mic_ch = self.channels  # channels opened on the microphone stream
        # --- microphone timeline (mix / mic sources) ---------------------------
        self._mic_pos = 0.0       # fractional timeline sample of the next vocal write
        self._mic_written = 0     # exclusive upper bound of valid vocal samples
        self._mic_realign = True  # re-pin _mic_pos to wall clock on the next mic block
        self._mon_pos: float | None = None  # monitor vocal read position (locked to the mic write)
        self._mic_buf: np.ndarray | None = None  # previous mic block (right-hand context for resampling)
        self._mic_tail: np.ndarray | None = None  # last SINC_HALF samples before _mic_buf
        # --- delayed chunk emission (phones need L - M_phone ms for the vocal) --
        self._emit_cv = threading.Condition()
        self._pending: deque[tuple[float, int, float, int, np.ndarray]] = deque()
        self._emit_stop = threading.Event()
        self._emit_thread: threading.Thread | None = None
        # --- microphone FX chain (sound-card style: gain, bass, treble, echo) -----
        self.mic_fx: dict[str, float] = {
            "gain": 1.0,         # 0..2 linear
            "low_cut_hz": 0.0,   # 0..200 Hz high-pass (rumble / handling noise)
            "bass_db": 0.0,      # -12..+12 dB low shelf (~180 Hz)
            "treble_db": 0.0,    # -12..+12 dB high shelf (~3.5 kHz)
            "echo_level": 0.0,   # 0..1 wet level of the echo
            "echo_delay_ms": 180.0,  # 60..400 ms
            "echo_feedback": 0.35,   # 0..0.8 repeats
        }
        self._fx_lock = threading.Lock()
        self._echo_len = int(self.sr * 0.45)
        self._echo_buf = np.zeros((self._echo_len, self.channels), dtype=np.float32)
        self._echo_wp = 0
        self._fx_lp_bass = np.zeros(self.channels, dtype=np.float64)
        self._fx_lp_treble = np.zeros(self.channels, dtype=np.float64)
        self._fx_hp_x = np.zeros(self.channels, dtype=np.float64)
        self._fx_hp_y = np.zeros(self.channels, dtype=np.float64)
        # --- optional music EQ (tone controls on the captured music) --------------
        # Flat (both 0 dB) is a hard bypass -> the music stays bit-exact.
        self.music_eq: dict[str, float] = {"bass_db": 0.0, "treble_db": 0.0}
        self._eq_state = np.zeros((4, self.channels), dtype=np.float64)  # bass z1,z2 / treble z1,z2
        self._eq_coef: tuple | None = None
        self._tone_thread: threading.Thread | None = None
        self._tone_stop: threading.Event | None = None
        self._tone_t = 0.0

    # ------------------------------------------------------------------ helpers
    def _probe_mac_latency(self, output_index: int) -> float:
        dev = sd.query_devices(output_index)
        return 1000.0 * (self.block / self.sr + float(dev["default_low_output_latency"]))

    def _monitor_mic_delay_ms(self) -> float:
        """Vocal delay as heard on the Mac speaker: M, but never less than the
        output latency + margin (the voice must be captured before it is read)."""
        return min(self.delay_ms, max(self.mic_delay_ms, self.mac_latency_ms + MONITOR_MARGIN_MS))

    def _phone_mic_delay_ms(self) -> float:
        """Vocal delay as heard on phones: M, but at least the lead phones need."""
        return min(self.delay_ms, max(self.mic_delay_ms, PHONE_MIC_MIN_MS))

    def _apply_delay_locked(self) -> None:
        """Recompute the Mac-path delay and shift the playhead so the buffer
        fill matches the new target immediately. Caller holds ``self.lock``."""
        self.mac_delay_ms = max(MIN_MAC_DELAY_MS, self.delay_ms - self.mac_latency_ms)
        new_target = self.mac_delay_ms / 1000.0 * self.sr
        delta = new_target - self.target_fill
        self.target_fill = new_target
        self.playhead -= delta
        self.stats.target_ms = self.mac_delay_ms

    def _timeline_lag_ms(self, t: float) -> float:
        """How far the capture timeline (anchor + samples written) is behind wall clock ``t``."""
        if self.anchor_ms is None:
            return 0.0
        return t - (self.anchor_ms + self.total_written / self.sr * 1000.0)

    def _reanchor_locked(self, t: float) -> None:
        """Pin sample index ``total_written`` to wall time ``t``. Caller holds ``self.lock``."""
        self.anchor_ms = t - self.total_written / self.sr * 1000.0

    # ------------------------------------------------------------------ capture
    def _put_chunk(self, payload: bytes) -> None:
        try:
            self.chunks.put_nowait(payload)
        except queue.Full:
            try:
                self.chunks.get_nowait()
            except queue.Empty:
                pass
            try:
                self.chunks.put_nowait(payload)
            except queue.Full:
                pass

    @staticmethod
    def _pack(seq: int, playout_ms: float, block: np.ndarray) -> bytes:
        # Lossless: raw float32 stereo (no 16-bit quantisation, no clipping).
        pcm = np.ascontiguousarray(block, dtype="<f4").tobytes()
        return HEADER.pack(seq, len(block), playout_ms) + pcm

    def _push(self, indata: np.ndarray) -> None:
        indata = self._eq_music(indata)  # optional music tone controls (Flat = bypass)
        frames = len(indata)
        t = now_ms()
        pending_item = None
        with self.lock:
            pos = self.total_written
            if self.anchor_ms is None:
                self.anchor_ms = t - pos / self.sr * 1000.0
                self._relock_pending = True
            elif abs(self._timeline_lag_ms(t)) > TIMELINE_RESYNC_MS:
                # The input stalled or was restarted (source/device change, xrun):
                # total_written did not advance while wall time did, so playout_ms
                # would drift into the past and phones would drop every chunk.
                # Re-pin the timeline so playout is "now + L" again. The Mac
                # playhead is wall-clock locked, so it must be snapped to the new
                # anchor as well (otherwise it runs ahead of the timeline).
                self.anchor_ms = t - pos / self.sr * 1000.0
                self._mic_realign = True
                self._relock_pending = True
                self.stats.resyncs += 1
            start = pos % self.size
            end = start + frames
            if end <= self.size:
                self.ring[start:end] = indata
            else:
                k = self.size - start
                self.ring[start:] = indata[:k]
                self.ring[: end - self.size] = indata[k:]
            self.total_written = pos + frames
            capture_ms = self.anchor_ms + pos / self.sr * 1000.0
            playout_ms = capture_ms + self.delay_ms
            seq = self.seq
            self.seq += 1
            self.stats.chunks += 1
            if self._mic_active:
                # The vocal that belongs at this position is captured
                # (L - M_phone) ms later, so hold the chunk until then.
                emit_at = capture_ms + (self.delay_ms - self._phone_mic_delay_ms()) + PHONE_MIC_MARGIN_MS
                pending_item = (emit_at, seq, playout_ms, pos, np.array(indata, dtype=np.float32, copy=True))
        if pending_item is not None:
            with self._emit_cv:
                self._pending.append(pending_item)
                self._emit_cv.notify()
            return
        self._put_chunk(self._pack(seq, playout_ms, indata))

    def _emit_loop(self) -> None:
        """Emit phone chunks once the vocal that belongs to them is available.

        Availability is checked against ``_mic_written`` (microphone sample
        clock), NOT against wall time: the mic, BlackHole and the Mac speakers
        run on different device clocks (tens–hundreds of ppm apart), so a fixed
        wall-clock emit time eventually fires before the vocal is captured and
        the phone mix would silently lose the voice. Waiting for the samples
        keeps the vocal complete; the phone lead (~250 ms) barely changes."""
        while not self._emit_stop.is_set():
            with self._emit_cv:
                while not self._pending and not self._emit_stop.is_set():
                    self._emit_cv.wait(0.1)
                if self._emit_stop.is_set():
                    return
                emit_at, seq, playout_ms, pos, block = self._pending[0]
                if not self._phone_vocal_ready(pos, len(block)):
                    if now_ms() - emit_at < MAX_VOCAL_WAIT_MS:
                        self._emit_cv.wait(0.005)  # mic write wakes us within a block
                        continue
                self._pending.popleft()
            self.stats.phone_lead_ms = playout_ms - now_ms()
            payload = self._build_phone_payload(seq, playout_ms, pos, block)
            self._put_chunk(payload)

    def _phone_vocal_ready(self, pos: int, frames: int) -> bool:
        """True when the vocal for the phone chunk at ``pos`` is in ``mic_ring``."""
        if not self._mic_active:
            return True
        shift = int(round((self.delay_ms - self._phone_mic_delay_ms()) / 1000.0 * self.sr))
        return pos + shift + frames <= self._mic_written

    def _mic_ring_seg(self, start: int, length: int) -> np.ndarray:
        idx = (start + np.arange(length, dtype=np.int64)) % self.size
        return self.mic_ring[idx]

    def _build_phone_payload(self, seq: int, playout_ms: float, pos: int, block: np.ndarray) -> bytes:
        """Phone mix: music block at position ``pos`` + the vocal captured
        ``L - M_phone`` ms later (so it lines up with the music on the phone)."""
        frames = len(block)
        shift = int(round((self.delay_ms - self._phone_mic_delay_ms()) / 1000.0 * self.sr))
        q0 = pos + shift
        with self.lock:
            written = self._mic_written
            if q0 >= 0 and q0 + frames <= written:
                vocal = self._mic_ring_seg(q0, frames)
            else:
                vocal = np.zeros((frames, self.channels), dtype=np.float32)
                lo = max(q0, 0)
                hi = min(q0 + frames, written)
                if hi > lo:
                    vocal[lo - q0 : hi - q0] = self._mic_ring_seg(lo, hi - lo)
                if self._mic_active:
                    self.stats.mix_underruns += 1
        out = block + vocal
        if float(np.max(np.abs(out))) > 1.0:
            out = soft_limit(out, SOFT_KNEE)
        return self._pack(seq, playout_ms, out)

    # ------------------------------------------------------------ microphone FX
    def set_mic_fx(self, **kwargs: float) -> dict:
        """Update microphone FX parameters (any subset of ``self.mic_fx`` keys)."""
        limits = {
            "gain": (0.0, 2.0),
            "low_cut_hz": (0.0, 200.0),
            "bass_db": (-12.0, 12.0),
            "treble_db": (-12.0, 12.0),
            "echo_level": (0.0, 1.0),
            "echo_delay_ms": (60.0, 400.0),
            "echo_feedback": (0.0, 0.8),
        }
        with self._fx_lock:
            for k, v in kwargs.items():
                if k in limits:
                    lo, hi = limits[k]
                    self.mic_fx[k] = max(lo, min(hi, float(v)))
            return dict(self.mic_fx)

    def mic_fx_neutral(self) -> bool:
        f = self.mic_fx
        return (
            f["gain"] == 1.0
            and f.get("low_cut_hz", 0.0) == 0.0
            and f["bass_db"] == 0.0
            and f["treble_db"] == 0.0
            and f["echo_level"] == 0.0
        )

    # --------------------------------------------------------------- music EQ
    def set_music_eq(self, **kwargs: float) -> dict:
        """Optional tone controls for the music (bass / treble shelves, ±12 dB).

        Flat (0 / 0) is a hard bypass: captured music stays bit-exact."""
        with self._fx_lock:
            for k, v in kwargs.items():
                if k in self.music_eq:
                    self.music_eq[k] = max(-12.0, min(12.0, float(v)))
            self._eq_coef = None
            if self.music_eq["bass_db"] == 0.0 and self.music_eq["treble_db"] == 0.0:
                self._eq_state.fill(0.0)
            return dict(self.music_eq)

    def _eq_coefficients(self, bass_db: float, treble_db: float) -> tuple:
        """RBJ biquad shelf coefficients (normalised by a0) for bass and treble."""
        def shelf(f0: float, db: float, high: bool):
            A = 10.0 ** (db / 40.0)
            w0 = 2.0 * math.pi * f0 / self.sr
            cw, sw = math.cos(w0), math.sin(w0)
            alpha = sw / 2.0 * math.sqrt(2.0)
            sA = math.sqrt(A)
            if high:
                b0 = A * ((A + 1) + (A - 1) * cw + 2 * sA * alpha)
                b1 = -2 * A * ((A - 1) + (A + 1) * cw)
                b2 = A * ((A + 1) + (A - 1) * cw - 2 * sA * alpha)
                a0 = (A + 1) - (A - 1) * cw + 2 * sA * alpha
                a1 = 2 * ((A - 1) - (A + 1) * cw)
                a2 = (A + 1) - (A - 1) * cw - 2 * sA * alpha
            else:
                b0 = A * ((A + 1) - (A - 1) * cw + 2 * sA * alpha)
                b1 = 2 * A * ((A - 1) - (A + 1) * cw)
                b2 = A * ((A + 1) - (A - 1) * cw - 2 * sA * alpha)
                a0 = (A + 1) + (A - 1) * cw + 2 * sA * alpha
                a1 = -2 * ((A - 1) + (A + 1) * cw)
                a2 = (A + 1) + (A - 1) * cw - 2 * sA * alpha
            return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)

        return shelf(120.0, bass_db, False), shelf(4000.0, treble_db, True)

    def _eq_music(self, block: np.ndarray) -> np.ndarray:
        """Apply the music EQ to a captured block. Flat returns ``block`` untouched."""
        bass_db, treble_db = self.music_eq["bass_db"], self.music_eq["treble_db"]
        if bass_db == 0.0 and treble_db == 0.0:
            return block
        coef = self._eq_coef
        if coef is None:
            coef = self._eq_coefficients(bass_db, treble_db)
            self._eq_coef = coef
        b_bass, b_tre = coef
        bass_on = bass_db != 0.0
        tre_on = treble_db != 0.0
        y = np.empty_like(block)
        for c in range(block.shape[1]):
            z1b, z2b, z1t, z2t = (float(v) for v in self._eq_state[:, c])
            col = block[:, c]
            out = y[:, c]
            for n in range(len(col)):
                v = float(col[n])
                if bass_on:
                    o = b_bass[0] * v + z1b
                    z1b = b_bass[1] * v - b_bass[3] * o + z2b
                    z2b = b_bass[2] * v - b_bass[4] * o
                    v = o
                if tre_on:
                    o = b_tre[0] * v + z1t
                    z1t = b_tre[1] * v - b_tre[3] * o + z2t
                    z2t = b_tre[2] * v - b_tre[4] * o
                    v = o
                out[n] = v
            self._eq_state[:, c] = (z1b, z2b, z1t, z2t)
        if len(y) and float(np.max(np.abs(y))) > 1.0:
            y = soft_limit(y, SOFT_KNEE)
        return np.ascontiguousarray(y, dtype=np.float32)

    def _process_mic(self, block: np.ndarray) -> np.ndarray:
        """Sound-card style mic chain: gain -> bass/treble shelves -> echo.

        Neutral settings (gain 1, 0 dB, no echo) return the block untouched.
        The shelves are first-order splits (bass below ~180 Hz, treble above
        ~3.5 kHz); the echo is a feedback delay line. Caller is the single
        capture thread that owns the mic, so no lock is needed here."""
        f = self.mic_fx
        if self.mic_fx_neutral():
            return block
        x = block
        gain = f["gain"]
        if gain != 1.0:
            x = x * np.float32(gain)
        hp_hz = f.get("low_cut_hz", 0.0)
        if hp_hz > 0.0:
            # one-pole high-pass: y[n] = a * (y[n-1] + x[n] - x[n-1])
            a = math.exp(-2.0 * math.pi * hp_hz / self.sr)
            y = np.empty_like(x)
            for c in range(x.shape[1]):
                px = float(self._fx_hp_x[c])
                py = float(self._fx_hp_y[c])
                col = x[:, c]
                out = y[:, c]
                for n in range(len(col)):
                    v = float(col[n])
                    py = a * (py + v - px)
                    px = v
                    out[n] = py
                self._fx_hp_x[c] = px
                self._fx_hp_y[c] = py
            x = y
        bass_db, treble_db = f["bass_db"], f["treble_db"]
        if bass_db != 0.0 or treble_db != 0.0:
            a_b = 1.0 - math.exp(-2.0 * math.pi * 180.0 / self.sr)
            a_t = 1.0 - math.exp(-2.0 * math.pi * 3500.0 / self.sr)
            gb = 10.0 ** (bass_db / 20.0) - 1.0
            gt = 10.0 ** (treble_db / 20.0) - 1.0
            y = np.empty_like(x)
            for c in range(x.shape[1]):
                sb = float(self._fx_lp_bass[c])
                st = float(self._fx_lp_treble[c])
                col = x[:, c]
                out = y[:, c]
                for n in range(len(col)):
                    v = float(col[n])
                    sb += a_b * (v - sb)
                    st += a_t * (v - st)
                    out[n] = v + gb * sb + gt * (v - st)
                self._fx_lp_bass[c] = sb
                self._fx_lp_treble[c] = st
            x = y
        level = f["echo_level"]
        if level > 0.0:
            n = len(x)
            L = self._echo_len
            d = int(round(f["echo_delay_ms"] * self.sr / 1000.0))
            d = max(1, min(d, L - 1))
            rd = (self._echo_wp + np.arange(n) - d) % L
            wr = (self._echo_wp + np.arange(n)) % L
            delayed = self._echo_buf[rd]
            self._echo_buf[wr] = x + delayed * np.float32(f["echo_feedback"])
            self._echo_wp = (self._echo_wp + n) % L
            x = x + delayed * np.float32(level)
        peak = float(np.max(np.abs(x))) if len(x) else 0.0
        if peak > 1.0:
            x = soft_limit(x, SOFT_KNEE)
        return np.ascontiguousarray(x, dtype=np.float32)

    # ------------------------------------------------------------------ capture
    def _capture_cb(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        if status:
            self.stats.xruns_in += 1
        block = indata
        if self._in_ch == 1 and block.ndim == 2:
            # mono device: duplicate to stereo
            block = np.repeat(block, self.channels, axis=1)
        self._push(np.array(block, dtype=np.float32, copy=True))

    def _write_mic_locked(self, block: np.ndarray, t: float) -> None:
        """Store a vocal block in ``mic_ring`` at its timeline position. Caller holds ``self.lock``.

        The microphone runs on its own device clock (tens–hundreds of ppm away
        from BlackHole / the wall clock). Writing it 1:1 would let the vocal
        drift against the music timeline: the phone chunks (emitted when the
        vocal is available) would then fall later and later behind their
        playout time and start being dropped as late on Wi-Fi devices. So the
        vocal is resampled onto the wall-clock timeline (48-tap windowed sinc,
        rate trimmed by ±0.5 % at most — flat response, no audible change), and
        one block is held back as right-hand interpolation context (~10 ms).
        """
        if self.anchor_ms is None:
            return
        frames = len(block)
        if self._mic_realign or self._mic_buf is None or self._mic_tail is None:
            # Pin the first block's end to the wall-clock timeline position.
            target_end = (t - self.anchor_ms) / 1000.0 * self.sr
            self._mic_pos = target_end - frames
            self._mic_buf = np.array(block, dtype=np.float32, copy=True)
            self._mic_tail = np.zeros((SINC_HALF, self.channels), dtype=np.float32)
            self._mic_realign = False
            self._mon_pos = None  # re-seed the monitor reader behind the new write position
            return
        prev = self._mic_buf
        n = len(prev)
        # Timeline end this block should have (the current block is `frames` later).
        target_end = (t - self.anchor_ms) / 1000.0 * self.sr - frames
        err = target_end - (self._mic_pos + n)
        corr = max(-MIC_DRIFT_MAX, min(MIC_DRIFT_MAX, err / (self.sr * 2.0)))
        rate = 1.0 + corr
        q0 = int(round(self._mic_pos))
        end_pos = self._mic_pos + n * rate
        q1 = int(round(end_pos))
        m = q1 - q0
        if m > 0:
            u = (q0 + np.arange(m, dtype=np.float64) - self._mic_pos) * rate
            ctx = np.concatenate([self._mic_tail, prev, block[:SINC_HALF]], axis=0)
            i0 = np.floor(u).astype(np.int64)
            frac = u - i0
            k = self._sinc_k
            x = frac[:, None] - k[None, :]
            w = np.sinc(x) * (0.42 + 0.5 * np.cos(np.pi * x / SINC_HALF) + 0.08 * np.cos(2.0 * np.pi * x / SINC_HALF))
            w /= w.sum(axis=1, keepdims=True)
            idx = i0[:, None] + k[None, :].astype(np.int64) + SINC_HALF
            np.clip(idx, 0, len(ctx) - 1, out=idx)
            out = np.einsum("ft,ftc->fc", w, ctx[idx]).astype(np.float32)
            start = q0 % self.size
            end = start + m
            if end <= self.size:
                self.mic_ring[start:end] = out
            else:
                kk = self.size - start
                self.mic_ring[start:] = out[:kk]
                self.mic_ring[: end - self.size] = out[kk:]
            if q1 > self._mic_written:
                self._mic_written = q1
        self._mic_pos = end_pos
        self._mic_tail = np.array(prev[-SINC_HALF:], dtype=np.float32, copy=True)
        self._mic_buf = np.array(block, dtype=np.float32, copy=True)

    def _capture_mic_cb(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        """Microphone stream ("mix" and "mic" sources): FX chain -> mic_ring."""
        if status:
            self.stats.xruns_in += 1
        block = indata
        if self._mic_ch == 1 and block.ndim == 2:
            block = np.repeat(block, self.channels, axis=1)
        block = self._process_mic(np.ascontiguousarray(block, dtype=np.float32))
        t = now_ms()
        with self.lock:
            self._write_mic_locked(block, t)

    def _tone_loop(self, stop: threading.Event) -> None:
        step = self.block / self.sr
        ar = np.arange(self.block, dtype=np.float64) / self.sr
        next_t = time.perf_counter()
        while not stop.is_set():
            sig = (self.tone_amp * np.sin(2.0 * np.pi * self.tone_hz * (self._tone_t + ar))).astype(np.float32)
            self._push(np.repeat(sig[:, None], self.channels, axis=1))
            self._tone_t += step
            next_t += step
            dt = next_t - time.perf_counter()
            if dt > 0:
                time.sleep(dt)
            else:
                next_t = time.perf_counter()

    def _silence_loop(self, stop: threading.Event) -> None:
        """Timeline ticker for the vocal-only ("mic") source: pushes silence into
        the music ring at 100 blocks/s so chunks, playout and the Mac path run
        exactly as in mix mode."""
        zero = np.zeros((self.block, self.channels), dtype=np.float32)
        step = self.block / self.sr
        next_t = time.perf_counter()
        while not stop.is_set():
            self._push(zero)
            next_t += step
            dt = next_t - time.perf_counter()
            if dt > 0:
                time.sleep(dt)
            else:
                next_t = time.perf_counter()

    # ------------------------------------------------------------------- output
    def _read_resampled(self, pos: np.ndarray, ring: np.ndarray | None = None, valid_to: int | None = None) -> np.ndarray:
        """Band-limited read at fractional absolute positions ``pos`` (Blackman-
        windowed sinc, ``SINC_HALF`` taps each side). At integer positions the
        weights collapse to a unit impulse, so the source samples come out
        bit-exact; for the tiny drift ratio (|corr| <= 1 %) the response stays
        flat across the audible band (no high-frequency loss).

        ``valid_to`` (optional) masks out samples at/after that absolute index
        (and before 0) — used for the vocal ring, which fills up as it goes."""
        buf = self.ring if ring is None else ring
        i0 = np.floor(pos).astype(np.int64)
        frac = pos - i0
        k = self._sinc_k
        x = frac[:, None] - k[None, :]  # (frames, taps) distance in samples
        w = np.sinc(x) * (0.42 + 0.5 * np.cos(np.pi * x / SINC_HALF) + 0.08 * np.cos(2.0 * np.pi * x / SINC_HALF))
        w /= w.sum(axis=1, keepdims=True)
        idx = (i0[:, None] + k[None, :].astype(np.int64)) % self.size
        res = np.einsum("ft,ftc->fc", w, buf[idx])
        if valid_to is not None:
            ok = (pos + SINC_HALF < valid_to) & (pos - SINC_HALF >= 0)
            res[~ok] = 0.0
        return res

    def _output_cb(self, outdata, frames, time_info, status) -> None:  # noqa: ARG002
        if status:
            self.stats.xruns_out += 1
        with self.lock:
            if getattr(self, "_relock_pending", False) and self.anchor_ms is not None:
                # The capture timeline was just pinned to the wall clock: snap the
                # playhead to "elapsed - target_fill" so music stays at capture + L
                # and the monitor vocal read stays behind the microphone write.
                self.playhead = (now_ms() - self.anchor_ms) / 1000.0 * self.sr - self.target_fill
                self._relock_pending = False
            playhead = self.playhead
            if playhead < 0:
                # still priming the delay line: wait on the wall clock once the
                # timeline is anchored (the output stream may have started well
                # before the first captured block arrived)
                if self.anchor_ms is not None:
                    self.playhead = (now_ms() - self.anchor_ms) / 1000.0 * self.sr - self.target_fill
                    playhead = self.playhead
                else:
                    self.playhead = playhead + frames
                if playhead < 0:
                    outdata.fill(0.0)
                    return
                fill = self.total_written - playhead
                if fill < frames + 2 * SINC_HALF:
                    outdata.fill(0.0)
                    return

            fill = self.total_written - playhead
            if fill < frames + 2 * SINC_HALF:
                self.stats.underruns += 1
                self.playhead = playhead + frames
                outdata.fill(0.0)
                return

            # Transparent read: windowed-sinc interpolation. Integer playhead ->
            # exact source samples; fractional -> band-limited reconstruction.
            pos = playhead + self._ar
            out = self._read_resampled(pos)
            if self._mic_active:
                # Monitor vocal: read from mic_ring a fixed distance M_monitor
                # behind the microphone WRITE position (not relative to the music
                # playhead). The read position follows the mic clock with a tiny
                # rate trim (sinc-interpolated, so no clicks), which makes the
                # monitoring latency constant (M_monitor + device latency) even
                # though mic and music run on different device clocks — the voice
                # can never be masked by drift, and it is heard in real time.
                m = self._monitor_mic_delay_ms()
                target = self._mic_written - m / 1000.0 * self.sr
                if self._mon_pos is None:
                    self._mon_pos = target
                err_m = target - self._mon_pos
                corr_m = max(-MONITOR_DRIFT_MAX, min(MONITOR_DRIFT_MAX, err_m / self.sr))
                vpos = self._mon_pos + self._ar
                vocal = self._read_resampled(vpos, ring=self.mic_ring, valid_to=self._mic_written)
                self._mon_pos += frames * (1.0 + corr_m)
                out = out + vocal
                if float(np.max(np.abs(out))) > 1.0:
                    out = soft_limit(out, SOFT_KNEE)
            outdata[:] = out

            # Lock the playhead to the WALL CLOCK (not to the bursty buffer fill):
            # nominal playhead = elapsed time - target_fill. Capture arrives in
            # ~85 ms bursts, so a fill-based error would sawtooth by ±40 ms and the
            # Mac would swing early/late; wall-locking keeps music at capture + L
            # exactly and lets the monitor vocal read just behind the mic write
            # position (low latency, no dropouts).
            if self.anchor_ms is not None:
                target_ph = (now_ms() - self.anchor_ms) / 1000.0 * self.sr - self.target_fill
                err = target_ph - playhead
            else:
                err = self.target_fill - fill
            corr = err / (self.target_fill * 20.0) if self.target_fill > 0 else 0.0
            corr = max(-0.01, min(0.01, corr))
            self.playhead = playhead + frames * (1.0 + corr)
            self.stats.fill_ms = (self.total_written - self.playhead) / self.sr * 1000.0

        if self.muted:
            outdata.fill(0.0)
        elif self.gain != 1.0:
            outdata *= self.gain
            if float(np.max(np.abs(outdata))) > SOFT_KNEE:
                outdata[:] = soft_limit(outdata)

    # --------------------------------------------------------------- lifecycle
    def _relock(self) -> None:
        """Snap the playhead so the buffer fill equals the target again.
        Used after a stream restart, when the gap would otherwise leave a
        permanent fill error for the slow controller to chase."""
        with self.lock:
            if self.anchor_ms is not None:
                self.playhead = (now_ms() - self.anchor_ms) / 1000.0 * self.sr - self.target_fill
            else:
                self.playhead = self.total_written - self.target_fill
            self._relock_pending = False

    def _start_output(self) -> None:
        self._out_stream = sd.OutputStream(
            device=self.output_index,
            samplerate=self.sr,
            channels=self.channels,
            dtype="float32",
            blocksize=self.block,
            callback=self._output_cb,
        )
        self._out_stream.start()
        self._relock()

    def _stop_output(self) -> None:
        stream, self._out_stream = self._out_stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _open_channels(self, idx: int) -> int:
        """Channels to open for input device ``idx``: 1 for mono mics, else stereo."""
        try:
            return 1 if int(sd.query_devices(idx)["max_input_channels"]) < 2 else self.channels
        except Exception:
            return self.channels

    def _open_input(self, index: int | None, channels: int, callback) -> sd.InputStream:
        stream = sd.InputStream(
            device=index,
            samplerate=self.sr,
            channels=channels,
            dtype="float32",
            blocksize=self.block,
            callback=callback,
        )
        stream.start()
        return stream

    def _start_input(self) -> None:
        self._in_streams = []
        with self.lock:
            self._mic_written = 0
            self._mic_pos = 0.0
            self._mic_realign = True
            self._mon_pos = None
            self._mic_buf = None
            self._mic_tail = None
            self.mic_ring.fill(0.0)
            self._reanchor_locked(now_ms())
        with self._emit_cv:
            self._pending.clear()
        if self.source == "tone":
            stop = threading.Event()
            self._tone_stop = stop
            self._tone_thread = threading.Thread(target=self._tone_loop, args=(stop,), daemon=True, name="tone")
            self._tone_thread.start()
            self._relock()
            return
        # Mono devices (external USB mic, built-in mic, ...) are opened as 1 channel
        # and duplicated to stereo in the capture callback; stereo devices
        # (BlackHole, Iriun) are opened as-is.
        if self.source == "mic":
            # Vocal only: the microphone feeds mic_ring; a silence ticker drives
            # the music timeline so the vocal gets its own delay M.
            mic_dev = self.mic_index if self.mic_index is not None else sd.default.device[0]
            self._mic_ch = self._open_channels(mic_dev)
            self._in_ch = self._mic_ch
            self._in_streams.append(self._open_input(self.mic_index, self._mic_ch, self._capture_mic_cb))
            stop = threading.Event()
            self._tone_stop = stop
            self._tone_thread = threading.Thread(target=self._silence_loop, args=(stop,), daemon=True, name="silence")
            self._tone_thread.start()
            self._relock()
            return
        if self.source == "mix":
            mic_dev = self.mic_index if self.mic_index is not None else sd.default.device[0]
            self._mic_ch = self._open_channels(mic_dev)
            self._in_streams.append(self._open_input(self.mic_index, self._mic_ch, self._capture_mic_cb))
        primary_dev = self.input_index if self.input_index is not None else sd.default.device[0]
        self._in_ch = self._open_channels(primary_dev)
        self._in_streams.append(self._open_input(self.input_index, self._in_ch, self._capture_cb))
        self._relock()

    def _stop_input(self) -> None:
        stop, self._tone_stop = self._tone_stop, None
        if stop is not None:
            stop.set()
        streams, self._in_streams = self._in_streams, []
        for stream in streams:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def start(self) -> None:
        self._emit_stop.clear()
        self._emit_thread = threading.Thread(target=self._emit_loop, daemon=True, name="chunk-emit")
        self._emit_thread.start()
        self._start_output()
        self._start_input()

    def close(self) -> None:
        self._stop_input()
        self._stop_output()
        self._emit_stop.set()
        with self._emit_cv:
            self._emit_cv.notify_all()

    # --------------------------------------------------------- runtime controls
    def set_delay_ms(self, delay_ms: float) -> float:
        with self.lock:
            self.delay_ms = max(20.0, float(delay_ms))
            self._apply_delay_locked()
            return self.delay_ms

    def set_mic_delay_ms(self, mic_delay_ms: float) -> float:
        """Vocal delay M, independent of the music delay L (Mix / Mic sources)."""
        self.mic_delay_ms = max(20.0, min(1500.0, float(mic_delay_ms)))
        return self.mic_delay_ms

    def set_gain(self, gain: float) -> float:
        # Capped at 1.0: above unity the speaker path would only clip/distort.
        self.gain = max(0.0, min(1.0, float(gain)))
        return self.gain

    def set_mute(self, muted: bool) -> bool:
        self.muted = bool(muted)
        return self.muted

    def set_output(self, output_name: str) -> str:
        idx = devices.find_output(output_name)
        name = sd.query_devices(idx)["name"]
        self._stop_output()
        self.output_index = idx
        self.output_name = name
        with self.lock:
            if self._mac_latency_override is None:
                self.mac_latency_ms = self._probe_mac_latency(idx)
            self._apply_delay_locked()
        self._start_output()
        return name

    def set_source(self, source: str, input_name: str | None = None) -> str:
        """Switch the audio source: "blackhole" | "mic" (vocal only) | "mix"
        (BlackHole + microphone) | "tone".

        ``input_name`` selects the microphone (for "mic"/"mix") or the input device
        (for "blackhole"); ``None`` means the system default input."""
        if source not in ("blackhole", "mic", "tone", "mix"):
            raise ValueError(f"unknown source {source!r}")
        self._stop_input()
        self.source = source
        self._mic_active = source in ("mix", "mic")
        self.mic_index = None
        self.mic_name = ""
        if source == "tone":
            self.input_index = None
            self.input_name = "tone generator"
        elif source == "mix":
            self.input_index = devices.find_input("blackhole")
            self.input_name = sd.query_devices(self.input_index)["name"]
            if input_name:
                self.mic_index = devices.find_input(input_name)
                self.mic_name = sd.query_devices(self.mic_index)["name"]
            else:
                self.mic_name = sd.query_devices(kind="input")["name"]
        elif source == "mic":
            self.input_index = None
            if input_name:
                self.mic_index = devices.find_input(input_name)
                self.mic_name = sd.query_devices(self.mic_index)["name"]
            else:
                self.mic_name = sd.query_devices(kind="input")["name"]
            self.input_name = self.mic_name
        elif input_name:
            self.input_index = devices.find_input(input_name)
            self.input_name = sd.query_devices(self.input_index)["name"]
        else:
            self.input_index = devices.find_input("blackhole")
            self.input_name = sd.query_devices(self.input_index)["name"]
        self._start_input()
        return self.input_name

    # -------------------------------------------------------------------- api
    def get_chunk(self, timeout: float = 0.5) -> bytes | None:
        try:
            return self.chunks.get(timeout=timeout)
        except queue.Empty:
            return None

    def snapshot(self) -> dict:
        return {
            "source": self.source,
            "input": self.input_name,
            "input_channels": self._in_ch,
            "mic_input": self.mic_name if self._mic_active else "",
            "mic_fx": dict(self.mic_fx),
            "music_eq": dict(self.music_eq),
            "mic_delay_ms": self.mic_delay_ms,
            "mic_monitor_delay_ms": round(self._monitor_mic_delay_ms(), 1),
            "mic_phone_delay_ms": round(self._phone_mic_delay_ms(), 1),
            "mix_underruns": self.stats.mix_underruns,
            "mix_drops": self.stats.mix_drops,
            "phone_lead_ms": round(self.stats.phone_lead_ms, 1),
            "output": self.output_name,
            "samplerate": self.sr,
            "delay_ms": self.delay_ms,
            "mac_latency_ms": round(self.mac_latency_ms, 2),
            "target_fill_ms": round(self.mac_delay_ms, 2),
            "fill_ms": round(self.stats.fill_ms, 2),
            "xruns_in": self.stats.xruns_in,
            "xruns_out": self.stats.xruns_out,
            "underruns": self.stats.underruns,
            "resyncs": self.stats.resyncs,
            "chunks": self.stats.chunks,
            "gain": self.gain,
            "muted": self.muted,
        }
