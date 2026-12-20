"""Capture -> timestamped ring buffer -> delayed playout + broadcast chunks.

Model
-----
Every captured frame is stamped with a host monotonic time ``t`` (ms).
It becomes audible at ``t + delay_ms`` on every output:

* Mac speaker  — the output callback reads the ring buffer at a fractional
  playhead that is locked to the wall clock (a slow controller absorbs the
  residual clock drift).
* Browsers     — each chunk carries ``playout_ms`` and is scheduled client-side.

All outputs therefore agree on the same timeline, so the relative offset
between devices is ~0 even though the absolute latency is L.

Everything can be changed at runtime from the admin UI: delay, speaker playback
(mute/gain), output device and source.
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
        # source: "blackhole" (system audio via loopback) | "tone" (440 Hz test signal)
        self.input_index: int | None = None
        self.input_name = "tone generator"
        if source == "tone":
            pass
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
        self.ring = np.zeros((self.size, self.channels), dtype=np.float32)  # captured audio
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
        self._in_ch = self.channels  # channels actually opened on the primary input (1 for mono devices)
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
        frames = len(indata)
        t = now_ms()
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
        self._put_chunk(self._pack(seq, playout_ms, indata))

    # ------------------------------------------------------------------ capture
    def _capture_cb(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        if status:
            self.stats.xruns_in += 1
        block = indata
        if self._in_ch == 1 and block.ndim == 2:
            # mono device: duplicate to stereo
            block = np.repeat(block, self.channels, axis=1)
        self._push(np.array(block, dtype=np.float32, copy=True))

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
            if getattr(self, "_relock_pending", False) and self.anchor_ms is not None:
                # The capture timeline was just pinned to the wall clock: snap the
                # playhead to "elapsed - target_fill" so music stays at capture + L.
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
            outdata[:] = out

            # Lock the playhead to the WALL CLOCK (not to the bursty buffer fill):
            # nominal playhead = elapsed time - target_fill. Capture arrives in
            # ~85 ms bursts, so a fill-based error would sawtooth by ±40 ms and the
            # Mac would swing early/late; wall-locking keeps music at capture + L
            # exactly.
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
        """Channels to open for input device ``idx``: 1 for mono devices, else stereo."""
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
            self._reanchor_locked(now_ms())
        if self.source == "tone":
            stop = threading.Event()
            self._tone_stop = stop
            self._tone_thread = threading.Thread(target=self._tone_loop, args=(stop,), daemon=True, name="tone")
            self._tone_thread.start()
            self._relock()
            return
        # Mono devices are opened as 1 channel and duplicated to stereo in the
        # capture callback; stereo devices (BlackHole, interfaces) are opened as-is.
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
        """Switch the audio source: "blackhole" (system audio via loopback) or "tone".

        ``input_name`` selects the capture input device (for "blackhole"); ``None``
        means BlackHole."""
        if source not in ("blackhole", "tone"):
            raise ValueError(f"unknown source {source!r}")
        self._stop_input()
        self.source = source
        if source == "tone":
            self.input_index = None
            self.input_name = "tone generator"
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
