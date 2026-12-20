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

Everything can be changed at runtime from the admin UI: delay, speaker
playback (mute/gain), output device and source.
"""

from __future__ import annotations

import queue
import struct
import threading
import time
from dataclasses import dataclass

import numpy as np
import sounddevice as sd

from . import devices

HEADER = struct.Struct("<IId")  # seq, frames, playout_ms (16 bytes)

MIN_MAC_DELAY_MS = 20.0
TIMELINE_RESYNC_MS = 150.0  # re-pin the capture timeline when it drifts this far from wall clock
SOFT_KNEE = 0.95  # only peaks above this are soft-limited (and only when speaker gain > 1.0; gain is capped at 1.0)
SINC_HALF = 24  # half-width of the windowed-sinc resampler (48 taps) used for clock-drift reads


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
    mix_underruns: int = 0  # mix mode: primary blocks that found the mic FIFO short
    mix_drops: int = 0  # mix mode: mic samples dropped to absorb mic/primary clock drift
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
    ) -> None:
        self.sr = int(samplerate)
        self.channels = int(channels)
        self.block = int(block)
        self.delay_ms = float(delay_ms)
        self.source = source
        self.tone_hz = tone_hz
        self.tone_amp = tone_amp
        self.gain = 1.0
        self.muted = False

        # --- device resolution -------------------------------------------------
        # source: "blackhole" | "mic" | "mix" (BlackHole + microphone, karaoke) | "tone"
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
        elif input_device:
            self.input_index = devices.find_input(input_device)
            self.input_name = sd.query_devices(self.input_index)["name"]
        elif source == "blackhole":
            self.input_index = devices.find_input("blackhole")
            self.input_name = sd.query_devices(self.input_index)["name"]
        elif source == "mic":
            self.input_index = None
            self.input_name = sd.query_devices(kind="input")["name"]

        self.output_index = devices.find_output(output_device)
        self.output_name = sd.query_devices(self.output_index)["name"]
        self._mac_latency_override = mac_latency_ms
        if mac_latency_ms is None:
            mac_latency_ms = self._probe_mac_latency(self.output_index)
        self.mac_latency_ms = float(mac_latency_ms)
        self.mac_delay_ms = max(MIN_MAC_DELAY_MS, self.delay_ms - self.mac_latency_ms)

        self.size = int(self.sr * ring_seconds)
        self.ring = np.zeros((self.size, self.channels), dtype=np.float32)
        self._ar = np.arange(self.block, dtype=np.int64)

        self._sinc_k = np.arange(-SINC_HALF + 1, SINC_HALF + 1, dtype=np.float64)

        self.lock = threading.Lock()
        self.total_written = 0          # absolute sample index of next write
        self.playhead = 0.0             # absolute (fractional) sample being played
        self.anchor_ms: float | None = None
        self.seq = 0
        self.stats = EngineStats()
        self.chunks: queue.Queue[bytes] = queue.Queue(maxsize=300)

        self.target_fill = self.mac_delay_ms / 1000.0 * self.sr
        self.stats.target_ms = self.mac_delay_ms
        self.playhead = -self.target_fill

        self._out_stream: sd.OutputStream | None = None
        self._in_streams: list[sd.InputStream] = []
        self._in_ch = self.channels  # channels actually opened on the primary input (1 for mono mics)
        self._mic_ch = self.channels  # channels opened on the microphone in "mix" mode
        self._mix_lock = threading.Lock()
        self._sec_buf = np.zeros((0, self.channels), dtype=np.float32)  # mic FIFO (mix mode)
        # BlackHole delivers its audio in ~85 ms bursts (4096-frame device buffer, 8-9
        # blocks at once), so the mic FIFO must hold a full burst plus margin BEFORE
        # each burst: 10 blocks (100 ms). A burst then drains it down to ~1-2 blocks
        # and the smoothly arriving mic refills it before the next burst. Occupancy
        # above the target is clock drift and gets trimmed a sample at a time.
        self._sec_target = self.block * 10
        self._sec_max_extra = self.block * 2
        # --- microphone FX chain (sound-card style: gain, bass, treble, echo) -----
        self.mic_fx: dict[str, float] = {
            "gain": 1.0,         # 0..2 linear
            "bass_db": 0.0,      # -12..+12 dB low shelf (~180 Hz)
            "treble_db": 0.0,    # -12..+12 dB high shelf (~3.5 kHz)
            "echo_level": 0.0,   # 0..1 wet level of the echo
            "echo_delay_ms": 180.0,  # 60..400 ms
            "echo_feedback": 0.35,   # 0..0.8 repeats
        }
        self._echo_len = int(self.sr * 0.45)
        self._echo_buf = np.zeros((self._echo_len, self.channels), dtype=np.float32)
        self._echo_wp = 0
        self._fx_lp_bass = np.zeros(self.channels, dtype=np.float64)
        self._fx_lp_treble = np.zeros(self.channels, dtype=np.float64)
        self._tone_thread: threading.Thread | None = None
        self._tone_stop: threading.Event | None = None
        self._tone_t = 0.0

    # ------------------------------------------------------------------ helpers
    def _probe_mac_latency(self, output_index: int) -> float:
        dev = sd.query_devices(output_index)
        return 1000.0 * (self.block / self.sr + float(dev["default_low_output_latency"]))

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
    def _push(self, indata: np.ndarray) -> None:
        frames = len(indata)
        t = now_ms()
        with self.lock:
            pos = self.total_written
            if self.anchor_ms is None:
                self.anchor_ms = t - pos / self.sr * 1000.0
            elif abs(self._timeline_lag_ms(t)) > TIMELINE_RESYNC_MS:
                # The input stalled or was restarted (source/device change, xrun):
                # total_written did not advance while wall time did, so playout_ms
                # would drift into the past and phones would drop every chunk.
                # Re-pin the timeline so playout is "now + L" again.
                self.anchor_ms = t - pos / self.sr * 1000.0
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

        # Lossless: raw float32 stereo (no 16-bit quantisation, no clipping).
        pcm = np.ascontiguousarray(indata, dtype="<f4").tobytes()
        payload = HEADER.pack(seq, frames, playout_ms) + pcm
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

    # ------------------------------------------------------------ microphone FX
    def set_mic_fx(self, **kwargs: float) -> dict:
        """Update microphone FX parameters (any subset of ``self.mic_fx`` keys)."""
        limits = {
            "gain": (0.0, 2.0),
            "bass_db": (-12.0, 12.0),
            "treble_db": (-12.0, 12.0),
            "echo_level": (0.0, 1.0),
            "echo_delay_ms": (60.0, 400.0),
            "echo_feedback": (0.0, 0.8),
        }
        with self._mix_lock:
            for k, v in kwargs.items():
                if k in limits:
                    lo, hi = limits[k]
                    self.mic_fx[k] = max(lo, min(hi, float(v)))
            return dict(self.mic_fx)

    def mic_fx_neutral(self) -> bool:
        f = self.mic_fx
        return f["gain"] == 1.0 and f["bass_db"] == 0.0 and f["treble_db"] == 0.0 and f["echo_level"] == 0.0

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
        bass_db, treble_db = f["bass_db"], f["treble_db"]
        if bass_db != 0.0 or treble_db != 0.0:
            import math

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
            # mono microphone (external USB mic, built-in mic, ...): duplicate to stereo
            block = np.repeat(block, self.channels, axis=1)
        block = np.array(block, dtype=np.float32, copy=True)
        if self.source == "mic":
            block = self._process_mic(block)
        elif self.source == "mix":
            block = self._mix_in(block)
        self._push(block)

    def _capture_mic_cb(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        """Secondary input in "mix" mode: run the mic FX chain and append the
        block to the FIFO that the primary (BlackHole) callback drains and sums."""
        if status:
            self.stats.xruns_in += 1
        block = indata
        if self._mic_ch == 1 and block.ndim == 2:
            block = np.repeat(block, self.channels, axis=1)
        block = self._process_mic(np.ascontiguousarray(block, dtype=np.float32))
        with self._mix_lock:
            buf = self._sec_buf
            if len(buf) > self.sr * 2:  # primary stalled: keep only the newest 2 s
                buf = buf[-self.sr :]
            self._sec_buf = np.concatenate((buf, block), axis=0)

    def _mix_in(self, primary: np.ndarray) -> np.ndarray:
        """Sum the primary (system audio) block with the next mic block.

        The mic runs on its own device clock and arrives smoothly while the
        primary arrives in bursts, so mic samples wait in ``_sec_buf`` (target
        ~80 ms = one primary burst). Occupancy above target + 20 ms is clock
        drift: the excess is removed at the quietest point of the block (or, for
        a big startup surplus, the oldest samples are discarded). If the FIFO
        ever runs short the missing part is silence."""
        frames = len(primary)
        with self._mix_lock:
            buf = self._sec_buf
            avail = len(buf)
            excess = max(0, avail - self._sec_target)
            if excess > 480:
                # startup / stall surplus: discard the oldest samples in one go
                buf = buf[excess:]
                avail -= excess
                self.stats.mix_drops += excess
                excess = 0
            if avail >= frames + excess:
                if excess > 0:
                    seg = buf[: frames + excess]
                    diffs = np.abs(np.diff(seg, axis=0)).sum(axis=1)
                    j = int(np.argmin(diffs[:frames]))
                    mic = np.concatenate((seg[: j + 1], seg[j + 1 + excess :]), axis=0)
                    self._sec_buf = buf[frames + excess :]
                    self.stats.mix_drops += excess
                else:
                    mic = buf[:frames]
                    self._sec_buf = buf[frames:]
            else:
                mic = np.zeros((frames, self.channels), dtype=np.float32)
                if avail:
                    mic[:avail] = buf
                    self._sec_buf = buf[avail:]
                self.stats.mix_underruns += 1
        out = primary + mic
        if float(np.max(np.abs(out))) > 1.0:
            # the sum of system audio + voice exceeded full scale: gentle limit
            out = soft_limit(out, SOFT_KNEE)
        return out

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

    # ------------------------------------------------------------------- output
    def _ring_seg(self, start: int, length: int) -> np.ndarray:
        """Copy ``length`` frames from the ring starting at absolute index ``start``."""
        idx = (start + np.arange(length, dtype=np.int64)) % self.size
        return self.ring[idx]

    def _read_resampled(self, pos: np.ndarray) -> np.ndarray:
        """Band-limited read at fractional absolute positions ``pos`` (Blackman-
        windowed sinc, ``SINC_HALF`` taps each side). At integer positions the
        weights collapse to a unit impulse, so the source samples come out
        bit-exact; for the tiny drift ratio (|corr| <= 1 %) the response stays
        flat across the audible band (no high-frequency loss)."""
        i0 = np.floor(pos).astype(np.int64)
        frac = pos - i0
        k = self._sinc_k
        x = frac[:, None] - k[None, :]  # (frames, taps) distance in samples
        w = np.sinc(x) * (0.42 + 0.5 * np.cos(np.pi * x / SINC_HALF) + 0.08 * np.cos(2.0 * np.pi * x / SINC_HALF))
        w /= w.sum(axis=1, keepdims=True)
        idx = (i0[:, None] + k[None, :].astype(np.int64)) % self.size
        return np.einsum("ft,ftc->fc", w, self.ring[idx])

    def _output_cb(self, outdata, frames, time_info, status) -> None:  # noqa: ARG002
        if status:
            self.stats.xruns_out += 1
        with self.lock:
            playhead = self.playhead
            if playhead < 0:
                # still priming the delay line
                self.playhead = playhead + frames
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
            outdata[:] = self._read_resampled(playhead + self._ar)

            err = fill - self.target_fill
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
            self.playhead = self.total_written - self.target_fill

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
        with self._mix_lock:
            self._sec_buf = np.zeros((0, self.channels), dtype=np.float32)
        if self.source == "tone":
            stop = threading.Event()
            self._tone_stop = stop
            self._tone_thread = threading.Thread(target=self._tone_loop, args=(stop,), daemon=True, name="tone")
            self._tone_thread.start()
            with self.lock:
                self._reanchor_locked(now_ms())
            self._relock()
            return
        # Mono devices (external USB mic, built-in mic, ...) are opened as 1 channel
        # and duplicated to stereo in the capture callback; stereo devices
        # (BlackHole, Iriun) are opened as-is.
        if self.source == "mix":
            # Start the microphone first and let it pre-fill the FIFO to its target
            # (~150 ms of mic) so the very first BlackHole burst finds a full buffer.
            mic_dev = self.mic_index if self.mic_index is not None else sd.default.device[0]
            self._mic_ch = self._open_channels(mic_dev)
            self._in_streams.append(self._open_input(self.mic_index, self._mic_ch, self._capture_mic_cb))
            time.sleep(0.15)
        primary_dev = self.input_index if self.input_index is not None else sd.default.device[0]
        self._in_ch = self._open_channels(primary_dev)
        self._in_streams.append(self._open_input(self.input_index, self._in_ch, self._capture_cb))
        with self.lock:
            self._reanchor_locked(now_ms())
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
        self._start_output()
        self._start_input()

    def close(self) -> None:
        self._stop_input()
        self._stop_output()

    # --------------------------------------------------------- runtime controls
    def set_delay_ms(self, delay_ms: float) -> float:
        with self.lock:
            self.delay_ms = max(20.0, float(delay_ms))
            self._apply_delay_locked()
            return self.delay_ms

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
        """Switch the audio source: "blackhole" | "mic" | "mix" (BlackHole + mic) | "tone".

        ``input_name`` selects the microphone (for "mic"/"mix") or the input device
        (for "blackhole"); ``None`` means the system default input."""
        if source not in ("blackhole", "mic", "tone", "mix"):
            raise ValueError(f"unknown source {source!r}")
        self._stop_input()
        self.source = source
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
        elif source == "blackhole":
            self.input_index = devices.find_input(input_name or "blackhole")
            self.input_name = sd.query_devices(self.input_index)["name"]
        elif input_name:
            self.input_index = devices.find_input(input_name)
            self.input_name = sd.query_devices(self.input_index)["name"]
        else:
            self.input_index = None
            self.input_name = sd.query_devices(kind="input")["name"]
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
            "mic_input": self.mic_name if self.source == "mix" else "",
            "mic_fx": dict(self.mic_fx),
            "mix_underruns": self.stats.mix_underruns,
            "mix_drops": self.stats.mix_drops,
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
