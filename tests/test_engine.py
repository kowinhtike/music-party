"""Unit tests for pure engine helpers (no audio device needed)."""

import unittest

import numpy as np

from music_party.audio_engine import HEADER, SOFT_KNEE, TIMELINE_RESYNC_MS, AudioEngine, soft_limit


class ChunkHeaderTest(unittest.TestCase):
    def test_header_is_16_bytes(self):
        self.assertEqual(HEADER.size, 16)

    def test_roundtrip(self):
        raw = HEADER.pack(7, 480, 1234.5)
        seq, frames, playout_ms = HEADER.unpack(raw)
        self.assertEqual(seq, 7)
        self.assertEqual(frames, 480)
        self.assertAlmostEqual(playout_ms, 1234.5)


class SoftLimitTest(unittest.TestCase):
    def test_linear_below_knee(self):
        x = np.linspace(-SOFT_KNEE, SOFT_KNEE, 101, dtype=np.float32)
        y = soft_limit(x)
        np.testing.assert_allclose(y, x, atol=1e-6)

    def test_bounded_and_monotonic(self):
        x = np.linspace(-4.0, 4.0, 4001, dtype=np.float32)
        y = soft_limit(x)
        self.assertTrue(np.all(np.abs(y) <= 1.0))
        self.assertTrue(np.all(np.diff(y) >= -1e-6))

    def test_odd_symmetry(self):
        x = np.array([-3.0, -1.1, -0.9, 0.9, 1.1, 3.0], dtype=np.float32)
        np.testing.assert_allclose(soft_limit(x), -soft_limit(-x), atol=1e-6)

    def test_keeps_shape_for_stereo_blocks(self):
        x = np.full((480, 2), 1.5, dtype=np.float32)
        y = soft_limit(x)
        self.assertEqual(y.shape, x.shape)
        self.assertTrue(np.all(y <= 1.0))
        self.assertTrue(np.all(y > SOFT_KNEE))


class TimelineAnchorTest(unittest.TestCase):
    """The capture timeline (anchor + samples written) must track wall clock; after an
    input stall/restart it is re-pinned so playout_ms stays "now + L"."""

    def make_engine(self):
        eng = AudioEngine.__new__(AudioEngine)  # no audio devices needed
        eng.sr = 48000
        eng.anchor_ms = 10_000.0
        eng.total_written = 48000 * 3  # 3 s of audio written since the anchor
        return eng

    def test_lag_is_zero_when_on_time(self):
        eng = self.make_engine()
        self.assertAlmostEqual(eng._timeline_lag_ms(13_000.0), 0.0, places=6)

    def test_lag_detects_stall(self):
        eng = self.make_engine()
        self.assertAlmostEqual(eng._timeline_lag_ms(14_500.0), 1_500.0, places=6)
        self.assertGreater(eng._timeline_lag_ms(14_500.0), TIMELINE_RESYNC_MS)

    def test_reanchor_pins_current_sample_to_now(self):
        eng = self.make_engine()
        eng._reanchor_locked(14_500.0)
        self.assertAlmostEqual(eng.anchor_ms, 14_500.0 - 3_000.0, places=6)
        self.assertAlmostEqual(eng._timeline_lag_ms(14_500.0), 0.0, places=6)


class SourceOptionsTest(unittest.TestCase):
    def test_only_blackhole_and_tone_sources_exist(self):
        eng = AudioEngine.__new__(AudioEngine)
        for bad in ("mic", "mix", "anything"):
            with self.assertRaises(ValueError):
                eng.set_source(bad)


class TransparentPathTest(unittest.TestCase):
    """The Mac speaker path and the wire format must carry the source untouched."""

    def make_engine(self, fill_frames=4800):
        import queue
        import threading

        from music_party.audio_engine import SINC_HALF, EngineStats

        eng = AudioEngine.__new__(AudioEngine)
        eng.sr = 48000
        eng.channels = 2
        eng.block = 480
        eng.size = 48000 * 2
        eng.ring = np.zeros((eng.size, 2), dtype=np.float32)
        eng.lock = threading.Lock()
        eng.total_written = fill_frames
        eng.playhead = 0.0
        eng.target_fill = float(fill_frames)
        eng.stats = EngineStats()
        eng.muted = False
        eng.gain = 1.0
        eng._ar = np.arange(eng.block, dtype=np.int64)
        eng._sinc_k = np.arange(-SINC_HALF + 1, SINC_HALF + 1, dtype=np.float64)
        eng.anchor_ms = None
        eng._relock_pending = False
        eng.delay_ms = 700.0
        eng.mac_latency_ms = 34.4
        eng.seq = 0
        eng.chunks = queue.Queue(maxsize=10)
        eng.source = "blackhole"
        return eng

    def test_chunk_payload_is_lossless_float32(self):
        eng = self.make_engine()
        rng = np.random.default_rng(7)
        block = (rng.uniform(-0.98, 0.98, (480, 2))).astype(np.float32)
        eng._push(block)
        payload = eng.chunks.get_nowait()
        seq, frames, _playout = HEADER.unpack_from(payload, 0)
        self.assertEqual((seq, frames), (0, 480))
        pcm = np.frombuffer(payload, dtype="<f4", offset=HEADER.size).reshape(-1, 2)
        np.testing.assert_array_equal(pcm, block)

    def test_mac_output_is_bit_exact_at_integer_playhead(self):
        eng = self.make_engine(fill_frames=4800)
        rng = np.random.default_rng(11)
        eng.ring[:4800] = rng.uniform(-0.9, 0.9, (4800, 2)).astype(np.float32)
        outs = []
        for _ in range(3):
            out = np.zeros((480, 2), dtype=np.float32)
            eng._output_cb(out, 480, None, None)
            outs.append(out.copy())
            eng.total_written += 480  # capture keeps running at the same rate
        np.testing.assert_array_equal(outs[0], eng.ring[0:480])
        np.testing.assert_array_equal(outs[1], eng.ring[480:960])
        np.testing.assert_array_equal(outs[2], eng.ring[960:1440])

    def _tone_gain_db(self, freq, frac):
        import math

        eng = self.make_engine(fill_frames=0)
        n = np.arange(eng.size)
        tone = (0.5 * np.sin(2 * np.pi * freq * n / eng.sr + 0.3)).astype(np.float32)
        eng.ring[:] = tone[:, None]
        frames = 480
        pos = 1000 + frac + np.arange(frames, dtype=np.float64)
        y = eng._read_resampled(pos)
        ref = 0.5 * np.sin(2 * np.pi * freq * pos / eng.sr + 0.3)
        # compare RMS over the block (skip edge transients by using whole block)
        rms_y = math.sqrt(float(np.mean(y[:, 0] ** 2)))
        rms_ref = math.sqrt(float(np.mean(ref**2)))
        return 20.0 * math.log10(rms_y / rms_ref)

    def test_resampler_is_flat_across_audible_band(self):
        for frac in (0.0, 0.25, 0.5, 0.75):
            for freq in (1000.0, 10000.0, 16000.0):
                db = self._tone_gain_db(freq, frac)
                self.assertLess(abs(db), 0.05, f"{freq} Hz frac {frac}: {db:.3f} dB")

    def test_resampler_dc_gain_is_unity(self):
        eng = self.make_engine(fill_frames=0)
        eng.ring[:] = 0.5
        pos = 2000.37 + np.arange(480, dtype=np.float64)
        y = eng._read_resampled(pos)
        np.testing.assert_allclose(y, 0.5, atol=1e-6)


class MacOutputTimingTest(unittest.TestCase):
    """Wall-clock locked Mac playhead: snap on re-anchor and wall-clock priming."""

    def make(self, delay_ms=700.0, mac_latency_ms=34.4):
        import queue
        import threading

        from music_party.audio_engine import SINC_HALF, EngineStats, now_ms

        eng = AudioEngine.__new__(AudioEngine)
        eng.sr = 48000
        eng.channels = 2
        eng.block = 480
        eng.size = 48000 * 2
        eng.ring = np.zeros((eng.size, 2), dtype=np.float32)
        eng.lock = threading.Lock()
        eng.total_written = 4800
        eng.playhead = 0.0
        eng.target_fill = 4800.0
        eng.stats = EngineStats()
        eng.muted = False
        eng.gain = 1.0
        eng._ar = np.arange(eng.block, dtype=np.int64)
        eng._sinc_k = np.arange(-SINC_HALF + 1, SINC_HALF + 1, dtype=np.float64)
        # wall clock locked: playhead 0 corresponds to (now - anchor) = target_fill
        eng.anchor_ms = now_ms() - (eng.playhead + eng.target_fill) / eng.sr * 1000.0
        eng._relock_pending = False
        eng.delay_ms = delay_ms
        eng.mac_latency_ms = mac_latency_ms
        eng.seq = 0
        eng.chunks = queue.Queue(maxsize=10)
        eng.source = "blackhole"
        return eng

    def test_resync_snaps_playhead_to_wall_clock(self):
        """After the capture timeline is re-pinned (first BlackHole block arrives
        ~200 ms after the input stream starts), the Mac playhead must snap to the
        new wall-clock target instead of running ~200 ms ahead of the timeline."""
        from music_party.audio_engine import now_ms

        eng = self.make(delay_ms=700.0)
        eng.total_written = 48000
        eng.ring[:] = 0.1
        eng.playhead = 0.0  # stale: primed against the old anchor
        eng._relock_pending = True
        # new anchor: capture is 30 ms ahead of wall clock
        eng.anchor_ms = now_ms() - (eng.total_written / eng.sr * 1000.0 - 30.0)
        out = np.zeros((480, 2), dtype=np.float32)
        eng._output_cb(out, 480, None, None)
        self.assertFalse(eng._relock_pending)
        target = (now_ms() - eng.anchor_ms) / 1000.0 * eng.sr - eng.target_fill
        self.assertAlmostEqual(eng.playhead, target + 480.0, delta=200.0)
        self.assertAlmostEqual(eng.total_written - eng.playhead, eng.target_fill + 1440.0 - 480.0, delta=400.0)
        self.assertEqual(eng.stats.underruns, 0)

    def test_priming_waits_for_wall_clock(self):
        """The output stream may start hundreds of ms before the first captured
        block; priming must wait target_fill after the anchor, not after the
        output stream start."""
        from music_party.audio_engine import now_ms

        eng = self.make(delay_ms=700.0)
        eng.total_written = 0
        eng.playhead = -eng.target_fill
        eng.anchor_ms = now_ms()  # first block just arrived
        out = np.zeros((480, 2), dtype=np.float32)
        eng._output_cb(out, 480, None, None)
        self.assertLess(eng.playhead, -eng.target_fill + 960.0)
        self.assertEqual(float(np.max(np.abs(out))), 0.0)
        # 100 ms before playout is due: still silent, playhead tracks the wall clock
        eng.anchor_ms = now_ms() - (eng.target_fill / eng.sr * 1000.0 - 100.0)
        eng._output_cb(out, 480, None, None)
        self.assertAlmostEqual(eng.playhead, -4800.0, delta=960.0)
        self.assertEqual(float(np.max(np.abs(out))), 0.0)


if __name__ == "__main__":
    unittest.main()
