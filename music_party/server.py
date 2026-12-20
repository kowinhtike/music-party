"""FastAPI app: static pages, clock-sync pings and binary audio fan-out.

Routes
------
GET  /                 phone page (web/index.html) — served by the StaticFiles mount
GET  /admin            Gradio control panel (optional, --no-admin disables it)
GET  /api/status       engine snapshot + per-client telemetry rows
POST /api/volume       device trim / master / mute / solo / Mac speaker gain
WS   /ws               binary PCM chunks + JSON ping/pong + stats/volume control

See AGENTS.md (project root) for the wire protocol, the volume model
(trim × master, mute) and the timing invariants.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .audio_engine import AudioEngine, now_ms

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
VOLUME_FILE = Path(__file__).resolve().parent.parent / "data" / "volumes.json"


class Client:
    """Per-connection outbox. Control frames jump ahead of queued audio so a
    pong never waits behind a backlog of chunks (keeps RTT honest)."""

    __slots__ = ("audio", "ctrl", "event", "ip", "ua", "connected_ms", "last_ping_ms", "pings", "stats", "volume", "leads", "muted")

    def __init__(self, ip: str = "?", ua: str = "") -> None:
        self.audio: deque[bytes] = deque(maxlen=60)
        self.ctrl: deque[str] = deque(maxlen=8)
        self.event = asyncio.Event()
        self.ip = ip
        self.ua = ua
        self.connected_ms = now_ms()
        self.last_ping_ms = 0.0
        self.pings = 0
        self.stats: dict = {}
        self.volume = 1.0
        self.leads: deque[float] = deque(maxlen=6)  # recent 2 s window min-lead samples (ms)
        self.muted = False

    def push_audio(self, payload: bytes) -> None:
        self.audio.append(payload)
        self.event.set()

    def push_text(self, text: str) -> None:
        self.ctrl.append(text)
        self.event.set()

    async def next_message(self) -> tuple[str, object]:
        while True:
            if self.ctrl:
                return ("text", self.ctrl.popleft())
            if self.audio:
                return ("bytes", self.audio.popleft())
            self.event.clear()
            await self.event.wait()


class Hub:
    # Never above 1.0: the phone must stay bit-transparent (gain 1.0 bypasses the
    # limiter). Anything > 1.0 only saturates the waveform ("radio fx").
    MAX_EFFECTIVE = 1.0

    def __init__(self, engine: AudioEngine) -> None:
        self.engine = engine
        self.clients: set[Client] = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self._started = False
        vols = self._load_volumes()
        self.master: float = max(0.0, min(1.0, float(vols.pop("__master__", 1.0))))
        # Mac speaker's own trim; like every phone its effective gain is trim × master.
        self.mac_trim: float = max(0.0, min(1.0, float(vols.pop("__mac__", 1.0))))
        self.volumes: dict[str, float] = vols
        self._apply_mac_gain()

    @staticmethod
    def _load_volumes() -> dict[str, float]:
        try:
            raw = json.loads(VOLUME_FILE.read_text())
            return {str(k): max(0.0, min(1.0, float(v))) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_volumes(self) -> None:
        try:
            VOLUME_FILE.parent.mkdir(parents=True, exist_ok=True)
            data = dict(self.volumes)
            data["__master__"] = round(self.master, 4)
            data["__mac__"] = round(self.mac_trim, 4)
            VOLUME_FILE.write_text(json.dumps(data, indent=2, sort_keys=True))
        except Exception:
            pass

    def _effective(self, c: Client) -> float:
        """What the device should actually play at: trim × master, 0 when muted."""
        if c.muted:
            return 0.0
        return round(min(self.MAX_EFFECTIVE, c.volume * self.master), 3)

    @property
    def mac_gain(self) -> float:
        """Effective Mac speaker gain: Mac trim × master (same rule as phones)."""
        return round(min(self.MAX_EFFECTIVE, self.mac_trim * self.master), 4)

    def _apply_mac_gain(self) -> None:
        setter = getattr(self.engine, "set_gain", None)
        if callable(setter):
            setter(self.mac_gain)

    def set_mac_trim(self, value: float) -> float:
        """Set the Mac speaker's own trim (0..1); its output is trim × master."""
        value = max(0.0, min(1.0, float(value)))
        self.mac_trim = value
        self._apply_mac_gain()
        self._save_volumes()
        return value

    def _push_volume(self, c: Client) -> None:
        c.push_text(json.dumps({"type": "volume", "value": self._effective(c)}))

    def _on_loop(self, fn) -> None:
        loop = self.loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(fn)
                return
            except RuntimeError:
                pass
        fn()

    def attach(self, client: Client) -> None:
        """Register a new connection and re-apply its saved trim × master."""
        saved = self.volumes.get(client.ip)
        if saved is not None:
            client.volume = saved
        self.clients.add(client)
        if saved is not None or self.master != 1.0:
            self._push_volume(client)

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._started:
            return
        self._started = True
        self.loop = loop
        threading.Thread(target=self._pump, daemon=True, name="chunk-pump").start()

    def _pump(self) -> None:
        while True:
            payload = self.engine.get_chunk(timeout=0.5)
            if payload is None:
                continue
            loop = self.loop
            if loop is None:
                continue
            try:
                loop.call_soon_threadsafe(self._distribute, payload)
            except RuntimeError:
                return

    def _distribute(self, payload: bytes) -> None:
        for client in tuple(self.clients):
            client.push_audio(payload)

    def set_volume(self, target: str | None, value: float) -> float:
        """Set one device's trim (by IP) or every device's trim when target is None."""
        value = max(0.0, min(1.0, float(value)))

        def _apply() -> None:
            changed = False
            for c in tuple(self.clients):
                if target is None or c.ip == target:
                    c.volume = value
                    self._push_volume(c)
                    self.volumes[c.ip] = value
                    changed = True
            if target is not None:
                self.volumes[target] = value
                changed = True
            if changed:
                self._save_volumes()

        self._on_loop(_apply)
        return value

    def set_master(self, value: float) -> float:
        """Scale every device together without touching their relative trims."""
        value = max(0.0, min(1.0, float(value)))
        self.master = value
        self._apply_mac_gain()  # the Mac speaker follows master too

        def _apply() -> None:
            self._save_volumes()
            for c in tuple(self.clients):
                self._push_volume(c)

        self._on_loop(_apply)
        return value

    def set_muted(self, target: str | None, muted: bool) -> None:
        """Mute/unmute one device (by IP) or all devices when target is None."""

        def _apply() -> None:
            for c in tuple(self.clients):
                if target is None or c.ip == target:
                    c.muted = bool(muted)
                    self._push_volume(c)

        self._on_loop(_apply)

    def solo(self, ip: str) -> None:
        """Only `ip` stays audible; every other device is muted (trim untouched)."""

        def _apply() -> None:
            for c in tuple(self.clients):
                c.muted = c.ip != ip
                self._push_volume(c)

        self._on_loop(_apply)

    def client_rows(self) -> list[dict]:
        now = now_ms()
        rows = []
        for c in tuple(self.clients):
            rows.append(
                {
                    "ip": c.ip,
                    "connected_s": round((now - c.connected_ms) / 1000.0, 1),
                    "pings": c.pings,
                    "last_ping_age_s": round((now - c.last_ping_ms) / 1000.0, 1) if c.last_ping_ms else None,
                    "browser": c.ua,
                    "mode": c.stats.get("mode"),
                    "ver": c.stats.get("ver"),
                    "ctx": c.stats.get("ctx"),
                    "sr": c.stats.get("sr"),
                    "vis": c.stats.get("vis"),
                    "err": c.stats.get("err"),
                    "client_gain": c.stats.get("gain"),
                    "played": c.stats.get("played"),
                    "late": c.stats.get("late"),
                    "rtt_ms": c.stats.get("rtt"),
                    "lead_ms": c.stats.get("lead"),
                    "chunks": c.stats.get("chunks"),
                    "batches": c.stats.get("batches"),
                    "gap": c.stats.get("gap"),
                    "time": c.stats.get("time"),
                    "full": c.stats.get("full"),
                    "min_lead": c.stats.get("min_lead"),
                    "win_min": round(c.leads[-1], 1) if c.leads else None,
                    "volume": c.volume,
                    "muted": c.muted,
                    "effective": self._effective(c),
                }
            )
        rows.sort(key=lambda r: r["ip"])
        return rows


def create_app(engine: AudioEngine, phone_url: str = "", admin: bool = True) -> FastAPI:
    hub = Hub(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ARG001
        hub.start(asyncio.get_running_loop())
        yield

    app = FastAPI(title="Music Party", lifespan=lifespan)
    app.state.hub = hub

    @app.get("/api/status")
    async def status() -> JSONResponse:
        snap = engine.snapshot()
        snap["clients"] = len(hub.clients)
        snap["client_rows"] = hub.client_rows()
        return JSONResponse(snap)

    @app.post("/api/volume")
    async def api_volume(payload: dict) -> JSONResponse:
        """Volume control for scripts.

        {"ip": "192.168.1.5", "value": 0.6}  → device trim (or "all")
        {"ip": "mac", "value": 1.0}          → Mac speaker trim (× master, like phones)
        {"master": 0.8}                      → master fader (balance preserved)
        {"mute": "192.168.1.5"} / {"mute": "all", "muted": true} / {"solo": "192.168.1.5"}
        """
        if "master" in payload:
            try:
                value = float(payload["master"])
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "master must be a number"}, status_code=400)
            return JSONResponse({"ok": True, "master": hub.set_master(value)})
        if "solo" in payload:
            hub.solo(str(payload["solo"]))
            return JSONResponse({"ok": True, "solo": str(payload["solo"])})
        if "mute" in payload:
            target = payload.get("mute")
            target = None if target in (None, "", "*", "all") else str(target)
            hub.set_muted(target, bool(payload.get("muted", True)))
            return JSONResponse({"ok": True, "mute": target or "all", "muted": bool(payload.get("muted", True))})
        target = payload.get("ip")
        try:
            value = float(payload.get("value"))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "value must be a number"}, status_code=400)
        if target in (None, "", "*", "all"):
            target = None
        if target in ("mac", "__mac__", "speaker"):
            applied = hub.set_mac_trim(value)
            return JSONResponse({"ok": True, "ip": "mac", "value": applied})
        applied = hub.set_volume(target, value)
        return JSONResponse({"ok": True, "ip": target or "all", "value": applied})

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        client = Client(
            ip=ws.client.host if ws.client else "?",
            ua=(ws.headers.get("user-agent") or "")[:120],
        )
        hub.attach(client)

        async def sender() -> None:
            while True:
                kind, data = await client.next_message()
                if kind == "bytes":
                    await ws.send_bytes(data)  # type: ignore[arg-type]
                else:
                    await ws.send_text(data)  # type: ignore[arg-type]

        task = asyncio.create_task(sender())
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                kind = msg.get("type")
                if kind == "stats":
                    client.stats = {
                        "ver": msg.get("ver"),
                        "mode": msg.get("mode"),
                        "ctx": msg.get("ctxState"),
                        "sr": msg.get("sr"),
                        "vis": msg.get("vis"),
                        "err": msg.get("err"),
                        "gain": msg.get("gain"),
                        "played": msg.get("played"),
                        "late": msg.get("late"),
                        "rtt": msg.get("rtt"),
                        "lead": msg.get("lead"),
                        "chunks": msg.get("chunks"),
                        "batches": msg.get("batches"),
                        "gap": msg.get("gap"),
                        "time": msg.get("time"),
                        "full": msg.get("full"),
                        "min_lead": msg.get("minLead"),
                    }
                    wm = msg.get("winMin")
                    if isinstance(wm, (int, float)):
                        client.leads.append(float(wm))
                elif kind == "ping":
                    t1 = now_ms()
                    client.last_ping_ms = t1
                    client.pings += 1
                    client.push_text(
                        json.dumps(
                            {
                                "type": "pong",
                                "id": msg.get("id"),
                                "t0": msg.get("t0"),
                                "t1": t1,
                                "t2": now_ms(),
                            }
                        )
                    )
        except WebSocketDisconnect:
            pass
        finally:
            hub.clients.discard(client)
            task.cancel()

    if admin:
        try:
            import gradio as gr
            from fastapi.responses import RedirectResponse

            from .admin_ui import build_admin

            @app.get("/admin", include_in_schema=False)
            async def admin_redirect() -> RedirectResponse:
                return RedirectResponse(url="/admin/")

            demo = build_admin(engine, hub, phone_url=phone_url)
            gr.mount_gradio_app(app, demo, path="/admin")
        except Exception as exc:  # pragma: no cover - UI is optional
            print(f"[admin] Gradio UI disabled: {exc!r}")

    @app.middleware("http")
    async def no_cache_web(request, call_next):
        resp = await call_next(request)
        path = request.url.path
        if path in ("/", "/index.html", "/app.js", "/worklet.js") or path.endswith(".js"):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            resp.headers["Pragma"] = "no-cache"
        return resp

    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
    return app
