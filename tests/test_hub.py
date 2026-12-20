"""Tests for the Hub volume model (trim × master, mute, solo, persistence) and HTTP API."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from music_party import server as srv
from music_party.server import Client, Hub


class DummyEngine:
    """Stands in for AudioEngine in Hub tests (Hub only stores it)."""


class HubVolumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vol_file = Path(self.tmp.name) / "volumes.json"
        patcher = mock.patch.object(srv, "VOLUME_FILE", self.vol_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hub = Hub(DummyEngine())
        self.a = Client(ip="10.0.0.1")
        self.b = Client(ip="10.0.0.2")
        self.hub.attach(self.a)
        self.hub.attach(self.b)

    def last_volume(self, client: Client) -> float:
        return json.loads(client.ctrl[-1])["value"]

    def test_defaults(self):
        self.assertEqual(self.hub.master, 1.0)
        self.assertEqual(self.hub._effective(self.a), 1.0)
        self.assertEqual(list(self.a.ctrl), [])  # nothing pushed when no saved trim and master = 1

    def test_trim_is_sent_and_persisted(self):
        self.hub.set_volume("10.0.0.1", 0.75)
        self.assertEqual(self.a.volume, 0.75)
        self.assertEqual(self.last_volume(self.a), 0.75)
        self.assertEqual(list(self.b.ctrl), [])
        saved = json.loads(self.vol_file.read_text())
        self.assertEqual(saved["10.0.0.1"], 0.75)

    def test_trim_and_master_are_clamped_to_unity(self):
        # > 1.0 would drive the phone limiter and colour the sound ("radio fx"),
        # so trims, master and effective gain are capped at 100 %.
        self.hub.set_volume("10.0.0.1", 9.0)
        self.assertEqual(self.a.volume, 1.0)
        self.assertEqual(self.hub.set_master(2.0), 1.0)
        self.assertEqual(self.hub.master, 1.0)
        self.assertEqual(self.hub._effective(self.a), Hub.MAX_EFFECTIVE)
        self.assertEqual(Hub.MAX_EFFECTIVE, 1.0)

    def test_master_scales_all_and_keeps_balance(self):
        self.hub.set_volume("10.0.0.1", 1.0)
        self.hub.set_volume("10.0.0.2", 0.8)
        self.hub.set_master(0.5)
        self.assertEqual(self.a.volume, 1.0)  # trims untouched
        self.assertEqual(self.b.volume, 0.8)
        self.assertEqual(self.last_volume(self.a), 0.5)
        self.assertEqual(self.last_volume(self.b), 0.4)
        self.assertEqual(json.loads(self.vol_file.read_text())["__master__"], 0.5)

    def test_mute_one_and_all(self):
        self.hub.set_volume("10.0.0.1", 0.75)
        self.hub.set_muted("10.0.0.1", True)
        self.assertTrue(self.a.muted)
        self.assertEqual(self.last_volume(self.a), 0.0)
        self.assertFalse(self.b.muted)
        self.hub.set_muted(None, True)
        self.assertTrue(self.b.muted)
        self.hub.set_muted(None, False)
        self.assertFalse(self.a.muted)
        self.assertEqual(self.last_volume(self.a), 0.75)  # trim restored

    def test_solo_mutes_everyone_else(self):
        self.hub.set_volume("10.0.0.2", 0.8)
        self.hub.solo("10.0.0.2")
        self.assertTrue(self.a.muted)
        self.assertFalse(self.b.muted)
        self.assertEqual(self.last_volume(self.b), 0.8)
        self.assertEqual(self.last_volume(self.a), 0.0)

    def test_persistence_and_reattach(self):
        self.hub.set_volume("10.0.0.1", 0.8)
        self.hub.set_master(0.5)
        hub2 = Hub(DummyEngine())
        self.assertEqual(hub2.master, 0.5)
        self.assertEqual(hub2.volumes["10.0.0.1"], 0.8)
        c = Client(ip="10.0.0.1")
        hub2.attach(c)
        self.assertEqual(c.volume, 0.8)
        self.assertEqual(json.loads(c.ctrl[-1])["value"], 0.4)  # trim × master pushed on connect

    def test_master_scales_mac_speaker_too(self):
        class GainEngine:
            gain = 1.0

            def set_gain(self, gain):
                self.gain = gain
                return gain

        eng = GainEngine()
        hub = Hub(eng)
        self.assertEqual(hub.mac_gain, 1.0)
        self.assertEqual(eng.gain, 1.0)
        hub.set_mac_trim(0.8)
        self.assertEqual(eng.gain, 0.8)
        hub.set_master(0.5)
        self.assertEqual(hub.mac_gain, 0.4)  # Mac trim × master
        self.assertEqual(eng.gain, 0.4)
        hub.set_master(1.0)
        self.assertEqual(eng.gain, 0.8)
        hub.set_mac_trim(9.0)  # clamped to unity
        self.assertEqual(hub.mac_trim, 1.0)
        self.assertEqual(eng.gain, 1.0)
        saved = json.loads(self.vol_file.read_text())
        self.assertEqual(saved["__mac__"], 1.0)

    def test_client_rows_expose_volume_state(self):
        self.hub.set_volume("10.0.0.1", 1.0)
        self.hub.set_master(0.5)
        self.hub.set_muted("10.0.0.2", True)
        rows = {r["ip"]: r for r in self.hub.client_rows()}
        self.assertEqual(rows["10.0.0.1"]["volume"], 1.0)
        self.assertEqual(rows["10.0.0.1"]["effective"], 0.5)
        self.assertFalse(rows["10.0.0.1"]["muted"])
        self.assertTrue(rows["10.0.0.2"]["muted"])
        self.assertEqual(rows["10.0.0.2"]["effective"], 0.0)


class FakeEngine:
    """Minimal engine stand-in for create_app() API tests."""

    def __init__(self):
        self.gain = 1.0
        self.muted = False

    def snapshot(self):
        return {
            "source": "tone",
            "input": "tone generator",
            "output": "none",
            "samplerate": 48000,
            "delay_ms": 700.0,
            "mac_latency_ms": 30.0,
            "target_fill_ms": 670.0,
            "fill_ms": 670.0,
            "xruns_in": 0,
            "xruns_out": 0,
            "underruns": 0,
            "chunks": 0,
            "gain": self.gain,
            "muted": self.muted,
        }

    def set_gain(self, gain):
        self.gain = gain
        return gain

    def get_chunk(self, timeout=0.5):  # noqa: ARG002
        time.sleep(0.05)
        return None


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(srv, "VOLUME_FILE", Path(self.tmp.name) / "volumes.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine = FakeEngine()
        app = srv.create_app(self.engine, phone_url="http://127.0.0.1:8080/", admin=False)
        self.hub = app.state.hub
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_status_snapshot(self):
        r = self.client.get("/api/status")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["delay_ms"], 700.0)
        self.assertEqual(body["clients"], 0)
        self.assertEqual(body["client_rows"], [])

    def test_volume_endpoint_forms(self):
        c = Client(ip="10.0.0.9")
        self.hub.attach(c)
        r = self.client.post("/api/volume", json={"master": 0.5})
        self.assertEqual(r.json(), {"ok": True, "master": 0.5})
        r = self.client.post("/api/volume", json={"ip": "10.0.0.9", "value": 0.6})
        self.assertTrue(r.json()["ok"])
        self.assertEqual(json.loads(c.ctrl[-1])["value"], 0.3)  # 0.6 × 0.5
        self.client.post("/api/volume", json={"mute": "all", "muted": True})
        self.assertEqual(json.loads(c.ctrl[-1])["value"], 0.0)
        self.client.post("/api/volume", json={"solo": "10.0.0.9"})
        self.assertFalse(c.muted)
        self.client.post("/api/volume", json={"ip": "mac", "value": 1.5})
        self.assertEqual(self.hub.mac_trim, 1.0)  # clamped: never above unity
        self.assertEqual(self.engine.gain, 0.5)  # Mac follows master (0.5), like phones
        r = self.client.post("/api/volume", json={"ip": "10.0.0.9", "value": "loud"})
        self.assertEqual(r.status_code, 400)
        rows = self.client.get("/api/status").json()["client_rows"]
        self.assertEqual(rows[0]["ip"], "10.0.0.9")
        self.assertEqual(rows[0]["volume"], 0.6)


if __name__ == "__main__":
    unittest.main()
