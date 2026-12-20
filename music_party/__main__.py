"""Entry point: python -m music_party"""

from __future__ import annotations

import argparse
import socket

import uvicorn

from . import devices
from .audio_engine import AudioEngine
from .server import create_app


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="music_party",
        description="Local Wi-Fi party audio: capture system sound, delay it, fan it out to browsers.",
    )
    p.add_argument("--list", action="store_true", help="list audio devices and exit")
    p.add_argument("--source", choices=["blackhole", "mic", "tone"], default="blackhole")
    p.add_argument("--input", default=None, help="input device name (overrides --source)")
    p.add_argument("--output", default=None, help="output device name (default: built-in speakers)")
    p.add_argument("--delay-ms", type=float, default=400.0, help="global delay L in milliseconds")
    p.add_argument("--mac-latency-ms", type=float, default=None, help="override Mac output-path latency")
    p.add_argument("--block", type=int, default=480, help="frames per block (480 = 10 ms)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--no-admin", action="store_true", help="disable the Gradio control panel at /admin")
    args = p.parse_args(argv)

    if args.list:
        devices.print_devices()
        return

    engine = AudioEngine(
        source=args.source,
        input_device=args.input,
        output_device=args.output,
        delay_ms=args.delay_ms,
        mac_latency_ms=args.mac_latency_ms,
        block=args.block,
    )
    engine.start()
    ip = lan_ip()
    phone_url = f"http://{ip}:{args.port}/"
    app = create_app(engine, phone_url=phone_url, admin=not args.no_admin)

    print("Music Party is running")
    print(f"  source     : {engine.input_name} ({engine.source})")
    print(f"  output     : {engine.output_name}")
    print(f"  delay L    : {engine.delay_ms:.0f} ms  (Mac path {engine.mac_delay_ms:.0f} ms)")
    print(f"  phones     : {phone_url}")
    if not args.no_admin:
        print(f"  control    : http://127.0.0.1:{args.port}/admin")
    print(f"  status     : http://127.0.0.1:{args.port}/api/status")
    print("Ctrl+C to stop.")

    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        engine.close()


if __name__ == "__main__":
    main()
