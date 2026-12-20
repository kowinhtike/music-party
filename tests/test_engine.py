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


if __name__ == "__main__":
    unittest.main()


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
        eng.delay_ms = 700.0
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


class MixInTest(unittest.TestCase):
    """Karaoke mix: primary (BlackHole) + microphone FIFO are summed 1:1."""

    def make(self):
        import threading

        from music_party.audio_engine import EngineStats

        eng = AudioEngine.__new__(AudioEngine)
        eng.channels = 2
        eng.block = 480
        eng.sr = 48000
        eng._mix_lock = threading.Lock()
        eng._sec_buf = np.zeros((0, 2), dtype=np.float32)
        eng._sec_target = 480 * 10
        eng._sec_max_extra = 480 * 2
        eng.stats = EngineStats()
        return eng

    def test_sums_primary_and_mic(self):
        eng = self.make()
        eng._sec_buf = np.full((480 * 10, 2), 0.1, dtype=np.float32)
        primary = np.full((480, 2), 0.2, dtype=np.float32)
        out = eng._mix_in(primary)
        np.testing.assert_allclose(out, 0.3, atol=1e-6)
        self.assertEqual(len(eng._sec_buf), 480 * 9)  # target (10 blocks) minus the block just used
        self.assertEqual(eng.stats.mix_underruns, 0)
        self.assertEqual(eng.stats.mix_drops, 0)

    def test_short_fifo_pads_with_silence(self):
        eng = self.make()
        primary = np.full((480, 2), 0.2, dtype=np.float32)
        out = eng._mix_in(primary)
        np.testing.assert_allclose(out, 0.2, atol=1e-7)
        self.assertEqual(eng.stats.mix_underruns, 1)

    def test_large_surplus_is_discarded_from_the_front(self):
        eng = self.make()
        # 20 blocks buffered at startup -> trimmed back to target (10 blocks)
        eng._sec_buf = (np.arange(480 * 20, dtype=np.float32) / 20000.0).repeat(2).reshape(-1, 2)
        out = eng._mix_in(np.zeros((480, 2), dtype=np.float32))
        self.assertEqual(eng.stats.mix_drops, 480 * 10)
        np.testing.assert_allclose(out[:, 0], np.arange(480 * 10, 480 * 11, dtype=np.float32) / 20000.0, atol=1e-7)
        self.assertEqual(len(eng._sec_buf), 480 * 9)

    def test_small_drift_drops_only_the_excess_samples(self):
        eng = self.make()
        rng = np.random.default_rng(5)
        eng._sec_buf = rng.uniform(-0.2, 0.2, (480 * 10 + 3, 2)).astype(np.float32)
        out = eng._mix_in(np.zeros((480, 2), dtype=np.float32))
        self.assertEqual(out.shape, (480, 2))
        self.assertEqual(eng.stats.mix_drops, 3)
        self.assertEqual(len(eng._sec_buf), 480 * 9)

    def test_sum_above_full_scale_is_soft_limited(self):
        eng = self.make()
        eng._sec_buf = np.full((480 * 10, 2), 0.7, dtype=np.float32)
        out = eng._mix_in(np.full((480, 2), 0.7, dtype=np.float32))
        self.assertLessEqual(float(np.max(np.abs(out))), 1.0)
        self.assertGreater(float(np.min(out)), 0.9)


class MicFxTest(unittest.TestCase):
    """Sound-card style microphone chain: gain, bass/treble shelves, echo."""

    def make(self):
        import threading

        eng = AudioEngine.__new__(AudioEngine)
        eng.sr = 48000
        eng.channels = 2
        eng._mix_lock = threading.Lock()
        eng.mic_fx = {
            "gain": 1.0,
            "bass_db": 0.0,
            "treble_db": 0.0,
            "echo_level": 0.0,
            "echo_delay_ms": 180.0,
            "echo_feedback": 0.35,
        }
        eng._echo_len = int(eng.sr * 0.45)
        eng._echo_buf = np.zeros((eng._echo_len, eng.channels), dtype=np.float32)
        eng._echo_wp = 0
        eng._fx_lp_bass = np.zeros(eng.channels, dtype=np.float64)
        eng._fx_lp_treble = np.zeros(eng.channels, dtype=np.float64)
        return eng

    def test_neutral_is_bit_transparent(self):
        eng = self.make()
        x = np.random.default_rng(1).uniform(-0.5, 0.5, (480, 2)).astype(np.float32)
        np.testing.assert_array_equal(eng._process_mic(x), x)

    def test_gain_scales(self):
        eng = self.make()
        eng.set_mic_fx(gain=1.5)
        x = np.full((480, 2), 0.2, dtype=np.float32)
        np.testing.assert_allclose(eng._process_mic(x), 0.3, atol=1e-6)

    def test_echo_produces_delayed_repeats(self):
        eng = self.make()
        eng.set_mic_fx(echo_level=0.5, echo_delay_ms=60.0, echo_feedback=0.5)
        d = int(round(60.0 * eng.sr / 1000.0))
        silence = np.zeros((480, 2), dtype=np.float32)
        imp = np.zeros((480, 2), dtype=np.float32)
        imp[0] = 0.4
        out = np.concatenate([eng._process_mic(imp)] + [eng._process_mic(silence) for _ in range(40)], axis=0)
        self.assertAlmostEqual(float(out[0, 0]), 0.4, places=5)  # dry
        self.assertAlmostEqual(float(out[d, 0]), 0.4 * 0.5, places=4)  # first echo
        self.assertAlmostEqual(float(out[2 * d, 0]), 0.4 * 0.5 * 0.5, places=4)  # second echo (feedback)
        self.assertAlmostEqual(float(out[3 * d, 0]), 0.4 * 0.5 * 0.5 * 0.5, places=4)
        self.assertAlmostEqual(float(out[4 * d, 0]), 0.4 * 0.5 * 0.5**3, places=4)
        self.assertLess(float(np.max(np.abs(out[6 * d :]))), 0.01)

    def test_bass_boost_lifts_lows_more_than_highs(self):
        import math

        def gain_db(freq):
            eng = self.make()
            eng.set_mic_fx(bass_db=6.0)
            n = np.arange(48000)
            tone = (0.2 * np.sin(2 * np.pi * freq * n / eng.sr)).astype(np.float32)
            tone = np.repeat(tone[:, None], 2, axis=1)
            y = np.concatenate([eng._process_mic(tone[i : i + 480]) for i in range(0, 48000, 480)])[:, 0]
            rms_in = math.sqrt(float(np.mean(tone[24000:, 0] ** 2)))
            rms_out = math.sqrt(float(np.mean(y[24000:] ** 2)))
            return 20 * math.log10(rms_out / rms_in)

        self.assertGreater(gain_db(60.0), 4.0)
        self.assertLess(abs(gain_db(8000.0)), 0.5)

    def test_set_mic_fx_clamps(self):
        eng = self.make()
        eng.set_mic_fx(gain=9.0, bass_db=-99.0, echo_level=3.0, echo_delay_ms=9999.0, echo_feedback=5.0)
        f = eng.mic_fx
        self.assertEqual((f["gain"], f["bass_db"], f["echo_level"], f["echo_delay_ms"], f["echo_feedback"]), (2.0, -12.0, 1.0, 400.0, 0.8))
