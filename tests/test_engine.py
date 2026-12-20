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
        eng._relock_pending = False
        eng.music_eq = {"bass_db": 0.0, "treble_db": 0.0}
        eng._eq_state = np.zeros((4, eng.channels), dtype=np.float64)
        eng._eq_coef = None
        eng.delay_ms = 700.0
        eng.mic_delay_ms = 60.0
        eng.mac_latency_ms = 34.4
        eng.seq = 0
        eng.chunks = queue.Queue(maxsize=10)
        eng.source = "blackhole"
        eng._mic_active = False
        eng.mic_ring = np.zeros((eng.size, 2), dtype=np.float32)
        eng._mic_written = 0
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


class MicDelayTest(unittest.TestCase):
    """Karaoke: the microphone has its own delay M, independent of the music delay L.

    * Mac monitor hears the vocal M_monitor = max(M, mac_latency + 30 ms) after singing.
    * Phones get the vocal aligned with the music they play, which needs
      M_phone = max(M, 280 ms) of lead, so their chunks are emitted L - M_phone later.
    """

    def make(self, delay_ms=700.0, mic_delay_ms=60.0, mac_latency_ms=34.4):
        import queue
        import threading

        from music_party.audio_engine import SINC_HALF, EngineStats, now_ms

        eng = AudioEngine.__new__(AudioEngine)
        eng.sr = 48000
        eng.channels = 2
        eng.block = 480
        eng.size = 48000 * 2
        eng.ring = np.zeros((eng.size, 2), dtype=np.float32)
        eng.mic_ring = np.zeros((eng.size, 2), dtype=np.float32)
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
        eng.mic_delay_ms = mic_delay_ms
        eng.mac_latency_ms = mac_latency_ms
        eng._mic_active = True
        eng._mic_pos = 0.0
        eng._mic_written = 0
        eng._mic_realign = True
        eng._mon_pos = None
        eng._mic_buf = None
        eng._mic_tail = None
        eng.seq = 0
        eng.chunks = queue.Queue(maxsize=10)
        eng.source = "mix"
        return eng

    def test_monitor_delay_is_m_clamped_to_output_latency(self):
        eng = self.make(mic_delay_ms=60.0)
        self.assertAlmostEqual(eng._monitor_mic_delay_ms(), 64.4)  # mac latency 34.4 + 30 ms margin
        eng.set_mic_delay_ms(20.0)
        self.assertAlmostEqual(eng._monitor_mic_delay_ms(), 64.4)  # cannot go below mac latency + 30
        eng.set_mic_delay_ms(120.0)
        self.assertAlmostEqual(eng._monitor_mic_delay_ms(), 120.0)
        eng2 = self.make(delay_ms=40.0, mic_delay_ms=60.0)
        self.assertAlmostEqual(eng2._monitor_mic_delay_ms(), 40.0)  # never later than the music

    def test_phone_delay_keeps_lead_for_network(self):
        eng = self.make(mic_delay_ms=60.0)
        self.assertAlmostEqual(eng._phone_mic_delay_ms(), 280.0)
        eng.set_mic_delay_ms(400.0)
        self.assertAlmostEqual(eng._phone_mic_delay_ms(), 400.0)
        eng2 = self.make(delay_ms=150.0, mic_delay_ms=60.0)
        self.assertAlmostEqual(eng2._phone_mic_delay_ms(), 150.0)

    def test_set_mic_delay_ms_clamps(self):
        eng = self.make()
        self.assertEqual(eng.set_mic_delay_ms(1.0), 20.0)
        self.assertEqual(eng.set_mic_delay_ms(99999.0), 1500.0)

    def test_mic_write_places_samples_on_timeline(self):
        eng = self.make()
        eng._reanchor_locked = lambda t: setattr(eng, "anchor_ms", t - eng.total_written / eng.sr * 1000.0)
        eng.anchor_ms = 1000.0 - eng.total_written / eng.sr * 1000.0  # 900 ms: timeline pos = (t - 900) * 48
        block = np.full((480, 2), 0.25, dtype=np.float32)
        eng._write_mic_locked(block, 1000.0)  # first block is held as context (one-block lookahead)
        self.assertEqual(eng._mic_written, 0)
        eng._write_mic_locked(block, 1010.0)  # writes block 1: timeline pos 4320..4799
        self.assertEqual(eng._mic_written, 4800)
        np.testing.assert_allclose(eng.mic_ring[4320:4800], 0.25, atol=1e-4)
        eng._write_mic_locked(block, 1020.0)  # writes block 2: 4800..5279
        self.assertEqual(eng._mic_written, 5280)
        np.testing.assert_allclose(eng.mic_ring[4800:5280], 0.25, atol=1e-4)

    def test_mic_write_follows_timeline_despite_clock_drift(self):
        """Mic device clock 0.1 % slow: the resampled write position must stay on
        the wall-clock timeline (so phone chunks keep their lead)."""
        eng = self.make()
        eng.anchor_ms = 1000.0  # timeline pos = (t - 1000) * 48
        eng._mic_realign = True
        block = np.full((480, 2), 0.25, dtype=np.float32)
        n_blocks = 2000  # 20 s
        for i in range(n_blocks):
            # device delivers 480 frames every 10.01 ms (0.1 % slow)
            t = 1000.0 + (i + 1) * 10.01
            eng._write_mic_locked(block, t)
        wall_end = (1000.0 + n_blocks * 10.01 - 1000.0) / 1000.0 * eng.sr  # = 960960
        # written samples == timeline position (minus the held-back block and the
        # small proportional-controller lag ~2 ms at this extreme 1000 ppm drift)
        self.assertAlmostEqual(eng._mic_written, wall_end, delta=eng.block + 150)
        self.assertLess(abs(eng._mic_pos - wall_end), eng.block + 150.0)

    def test_phone_chunk_adds_vocal_at_l_minus_m_phone(self):
        eng = self.make(delay_ms=700.0, mic_delay_ms=60.0)
        ramp = (np.arange(eng.size, dtype=np.float32) / 100000.0)
        eng.mic_ring[:] = ramp[:, None]
        eng._mic_written = 10**9
        pos = 5000
        block = np.zeros((480, 2), dtype=np.float32)
        payload = eng._build_phone_payload(1, 12345.0, pos, block)
        seq, frames, playout = HEADER.unpack_from(payload, 0)
        self.assertEqual((seq, frames, playout), (1, 480, 12345.0))
        pcm = np.frombuffer(payload, dtype="<f4", offset=HEADER.size).reshape(-1, 2)
        q0 = pos + int(round((700.0 - 280.0) / 1000.0 * 48000))  # 20160 samples later
        np.testing.assert_allclose(pcm[:, 0], eng.mic_ring[q0 : q0 + 480, 0])
        self.assertEqual(eng.stats.mix_underruns, 0)

    def test_phone_chunk_before_vocal_exists_counts_underrun(self):
        eng = self.make()
        eng._mic_written = 0
        payload = eng._build_phone_payload(1, 1.0, 5000, np.zeros((480, 2), dtype=np.float32))
        pcm = np.frombuffer(payload, dtype="<f4", offset=HEADER.size)
        self.assertEqual(float(np.max(np.abs(pcm))), 0.0)
        self.assertEqual(eng.stats.mix_underruns, 1)

    def test_mac_output_sums_vocal_at_monitor_delay(self):
        eng = self.make(delay_ms=700.0, mic_delay_ms=60.0)
        eng.total_written = 4800
        music = np.full((eng.size, 2), 0.1, dtype=np.float32)
        vocal = np.full((eng.size, 2), 0.2, dtype=np.float32)
        eng.ring[:] = music
        eng.mic_ring[:] = vocal
        eng._mic_written = 10**9
        out = np.zeros((480, 2), dtype=np.float32)
        eng._output_cb(out, 480, None, None)
        # music at playhead 0 + vocal captured (700 - 60) ms = 30720 samples later
        q = int(round((700.0 - 60.0) / 1000.0 * 48000))
        self.assertGreater(q, 0)
        np.testing.assert_allclose(out, 0.3, atol=1e-6)

    def test_mac_output_without_vocal_yet_is_music_only(self):
        eng = self.make(delay_ms=700.0, mic_delay_ms=60.0)
        eng.total_written = 4800
        eng.ring[:] = 0.1
        eng._mic_written = 0
        out = np.zeros((480, 2), dtype=np.float32)
        eng._output_cb(out, 480, None, None)
        np.testing.assert_allclose(out, 0.1, atol=1e-6)
        self.assertEqual(eng.stats.mix_underruns, 0)

    def test_monitor_follows_mic_write_position_not_music_timeline(self):
        """Monitor vocal is read a fixed distance M_monitor behind _mic_written,
        independent of the music playhead / clock drift."""
        eng = self.make(delay_ms=700.0, mic_delay_ms=60.0)
        eng.total_written = 4800
        eng.ring[:] = 0.0
        eng.mic_ring[:] = 0.0
        # vocal ramp written by the mic: sample index i has value i / 1e6
        eng.mic_ring[:] = (np.arange(eng.size, dtype=np.float32) / 1e6)[:, None]
        margin = int(round(eng._monitor_mic_delay_ms() / 1000.0 * eng.sr))
        eng._mic_written = 48000
        eng._mon_pos = None
        out = np.zeros((480, 2), dtype=np.float32)
        eng._output_cb(out, 480, None, None)
        first = (eng._mic_written - margin) / 1e6
        np.testing.assert_allclose(out[:, 0], np.arange(480) / 1e6 + first, atol=1e-4)
        # mic stalls (no new blocks) while output keeps running: the reader keeps
        # advancing and, once it reaches the write position, the not-yet-written
        # samples are masked to zero (no stale audio is replayed).
        for _ in range(8):
            eng.total_written += 480
            eng._output_cb(out, 480, None, None)
        self.assertEqual(float(np.max(np.abs(out))), 0.0)

    def test_phone_vocal_ready_uses_mic_written(self):
        eng = self.make(delay_ms=700.0, mic_delay_ms=60.0)
        shift = int(round((700.0 - 280.0) / 1000.0 * 48000))  # 20160
        eng._mic_written = 5000 + shift + 480 - 1
        self.assertFalse(eng._phone_vocal_ready(5000, 480))
        eng._mic_written = 5000 + shift + 480
        self.assertTrue(eng._phone_vocal_ready(5000, 480))
        eng._mic_active = False
        eng._mic_written = 0
        self.assertTrue(eng._phone_vocal_ready(5000, 480))

    def test_resync_snaps_playhead_to_wall_clock(self):
        """After the capture timeline is re-pinned (first BlackHole block arrives
        ~200 ms after the input stream starts), the Mac playhead must snap to the
        new wall-clock target instead of running ~200 ms ahead of the timeline
        (which made the monitor vocal read outrun the microphone write)."""
        from music_party.audio_engine import now_ms

        eng = self.make(delay_ms=700.0, mic_delay_ms=60.0)
        eng.total_written = 48000
        eng._mic_active = False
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

        eng = self.make(delay_ms=700.0, mic_delay_ms=60.0)
        eng.total_written = 0
        eng._mic_active = False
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


class MicFxTest(unittest.TestCase):
    """Sound-card style microphone chain: gain, bass/treble shelves, echo."""

    def make(self):
        import threading

        eng = AudioEngine.__new__(AudioEngine)
        eng.sr = 48000
        eng.channels = 2
        eng._fx_lock = threading.Lock()
        eng.mic_fx = {
            "gain": 1.0,
            "low_cut_hz": 0.0,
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
        eng._fx_hp_x = np.zeros(eng.channels, dtype=np.float64)
        eng._fx_hp_y = np.zeros(eng.channels, dtype=np.float64)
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
        eng.set_mic_fx(gain=9.0, low_cut_hz=999.0, bass_db=-99.0, echo_level=3.0, echo_delay_ms=9999.0, echo_feedback=5.0)
        f = eng.mic_fx
        self.assertEqual(
            (f["gain"], f["low_cut_hz"], f["bass_db"], f["echo_level"], f["echo_delay_ms"], f["echo_feedback"]),
            (2.0, 200.0, -12.0, 1.0, 400.0, 0.8),
        )

    def test_low_cut_removes_rumble_but_keeps_voice(self):
        import math

        def gain_db(freq, low_cut):
            eng = self.make()
            eng.set_mic_fx(low_cut_hz=low_cut)
            n = np.arange(48000)
            tone = (0.2 * np.sin(2 * np.pi * freq * n / eng.sr)).astype(np.float32)
            tone = np.repeat(tone[:, None], 2, axis=1)
            y = np.concatenate([eng._process_mic(tone[i : i + 480]) for i in range(0, 48000, 480)])[:, 0]
            rms_in = math.sqrt(float(np.mean(tone[24000:, 0] ** 2)))
            rms_out = math.sqrt(float(np.mean(y[24000:] ** 2)))
            return 20 * math.log10(rms_out / rms_in)

        self.assertLess(gain_db(30.0, 90.0), -6.0)  # rumble strongly attenuated
        self.assertLess(abs(gain_db(1000.0, 90.0)), 1.0)  # voice band untouched
        self.assertLess(abs(gain_db(30.0, 0.0)), 1e-6)  # 0 Hz = bypass


class MusicEqTest(unittest.TestCase):
    """Optional music tone controls: Flat is a bit-exact bypass."""

    def make(self):
        import threading

        eng = AudioEngine.__new__(AudioEngine)
        eng.sr = 48000
        eng.channels = 2
        eng._fx_lock = threading.Lock()
        eng.music_eq = {"bass_db": 0.0, "treble_db": 0.0}
        eng._eq_state = np.zeros((4, eng.channels), dtype=np.float64)
        eng._eq_coef = None
        return eng

    def test_flat_is_bit_exact_bypass(self):
        eng = self.make()
        x = np.random.default_rng(3).uniform(-0.9, 0.9, (480, 2)).astype(np.float32)
        y = eng._eq_music(x)
        np.testing.assert_array_equal(y, x)
        self.assertIs(y, x)

    def _gain_db(self, eng, freq):
        import math

        n = np.arange(48000)
        tone = (0.2 * np.sin(2 * np.pi * freq * n / eng.sr)).astype(np.float32)
        tone = np.repeat(tone[:, None], 2, axis=1)
        y = np.concatenate([eng._eq_music(tone[i : i + 480]) for i in range(0, 48000, 480)])[:, 0]
        rms_in = math.sqrt(float(np.mean(tone[24000:, 0] ** 2)))
        rms_out = math.sqrt(float(np.mean(y[24000:] ** 2)))
        return 20 * math.log10(rms_out / rms_in)

    def test_bass_shelf_boosts_lows_only(self):
        eng = self.make()
        eng.set_music_eq(bass_db=5.0)
        self.assertGreater(self._gain_db(eng, 50.0), 3.5)
        self.assertLess(abs(self._gain_db(eng, 8000.0)), 0.5)

    def test_treble_shelf_boosts_highs_only(self):
        eng = self.make()
        eng.set_music_eq(treble_db=4.0)
        self.assertGreater(self._gain_db(eng, 10000.0), 2.0)
        self.assertLess(abs(self._gain_db(eng, 200.0)), 0.5)

    def test_clamps_and_flat_resets(self):
        eng = self.make()
        eng.set_music_eq(bass_db=99.0, treble_db=-99.0)
        self.assertEqual((eng.music_eq["bass_db"], eng.music_eq["treble_db"]), (12.0, -12.0))
        eng.set_music_eq(bass_db=0.0, treble_db=0.0)
        x = np.random.default_rng(4).uniform(-0.5, 0.5, (480, 2)).astype(np.float32)
        np.testing.assert_array_equal(eng._eq_music(x), x)
