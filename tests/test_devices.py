"""Tests for CoreAudio device helpers (sounddevice is mocked — no hardware needed)."""

import unittest
from unittest import mock

from music_party import devices

FAKE_DEVICES = [
    {"name": "iPhone Microphone", "max_input_channels": 1, "max_output_channels": 0},
    {"name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2},
    {"name": "External Microphone", "max_input_channels": 1, "max_output_channels": 0},
    {"name": "MacBook Air Microphone", "max_input_channels": 1, "max_output_channels": 0},
    {"name": "MacBook Air Speakers", "max_input_channels": 0, "max_output_channels": 2},
    {"name": "Iriun Webcam Audio", "max_input_channels": 2, "max_output_channels": 0},
]


class DevicesTest(unittest.TestCase):
    def setUp(self):
        fake = mock.Mock()
        fake.query_devices.return_value = FAKE_DEVICES
        patcher = mock.patch.object(devices, "sd", fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_input_names_include_mono_microphones(self):
        names = devices.input_names()
        self.assertIn("External Microphone", names)
        self.assertIn("MacBook Air Microphone", names)
        self.assertIn("BlackHole 2ch", names)
        self.assertNotIn("MacBook Air Speakers", names)

    def test_find_input_matches_mono_device(self):
        self.assertEqual(devices.find_input("external microphone"), 2)
        self.assertEqual(devices.find_input("blackhole"), 1)
        self.assertEqual(devices.find_input("webcam"), 5)

    def test_find_input_raises_when_missing(self):
        with self.assertRaises(LookupError):
            devices.find_input("no such device")

    def test_find_output_prefers_physical_speaker(self):
        self.assertEqual(devices.find_output(None), 4)
        self.assertEqual(devices.find_output("speakers"), 4)


if __name__ == "__main__":
    unittest.main()
