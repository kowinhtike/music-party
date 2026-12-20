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
