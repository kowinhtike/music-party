"""Gradio control panel mounted at /admin.

Lets you, while the party is running:
  * play / mute the audio captured from BlackHole on the Mac speaker
  * drag the global delay L with a slider (live)
  * change speaker volume, output device and audio source
  * watch buffer fill, underruns and connected phones
"""

from __future__ import annotations

import gradio as gr

from . import devices
from .audio_engine import AudioEngine
from .server import Hub


def build_admin(engine: AudioEngine, hub: Hub, phone_url: str = "") -> gr.Blocks:
    def status_md() -> str:
        s = engine.snapshot()
        play_state = "muted" if s["muted"] else f"on · volume {int(round(s['gain'] * 100))}%"
        in_note = " (mono → stereo)" if s.get("input_channels") == 1 else ""
        return "\n".join(
            [
                "### Status",
                "",
                f"**Source** · `{s['source']}` → {s['input']}{in_note}",
                f"**Output** · {s['output']}",
                f"**Global delay L** · {s['delay_ms']:.0f} ms",
                f"**Mac path delay** · {s['target_fill_ms']:.1f} ms (output latency {s['mac_latency_ms']:.1f} ms)",
                f"**Buffer fill** · {s['fill_ms']:.1f} ms",
                f"**Speaker playback** · {play_state}",
                f"**xruns in / out / underruns** · {s['xruns_in']} / {s['xruns_out']} / {s['underruns']}"
                f"  ·  timeline resyncs {s.get('resyncs', 0)}",
                f"**Chunks captured** · {s['chunks']}",
                f"**Phones connected** · {len(hub.clients)}",
                f"**Master volume** · {hub.master * 100:.0f}%  ·  Mac speaker out {hub.mac_gain * 100:.0f}%"
                f"  ·  muted: {muted_names()}",
            ]
        )

    def muted_names() -> str:
        names = [c.ip for c in tuple(hub.clients) if c.muted]
        return ", ".join(sorted(names)) if names else "—"

    def clients_md() -> str:
        rows = hub.client_rows()
        if not rows:
            return f"### Phones\nNo devices connected yet. Open `{phone_url}` on a phone in the same Wi-Fi."
        out = [
            "### Phones",
            "",
            "| IP | volume trim → out | mode | js | ctx | played | late | rtt ms | lead ms | diag | browser |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for r in rows:
            def num(key: str) -> str:
                v = r.get(key)
                return "—" if v is None else f"{v:.1f}" if isinstance(v, float) else str(v)

            vol = r.get("volume")
            if r.get("muted"):
                vol_s = f"🔇 {vol * 100:.0f}%"
            elif vol is None:
                vol_s = "—"
            else:
                vol_s = f"{vol * 100:.0f}% → {r['effective'] * 100:.0f}%"
            diag = (
                f"g={num('client_gain')} w={num('win_min')} b={num('batches')} gap={num('gap')} time={num('time')} "
                f"full={num('full')} min={num('min_lead')} ch={num('chunks')}"
            )
            ctx_s = r.get("ctx") or "—"
            if r.get("ctx") and r.get("ctx") != "running":
                ctx_s = f"**{ctx_s}**"
            if r.get("vis"):
                ctx_s += " (bg)"
            if r.get("err"):
                ctx_s += f" err={r.get('err')}"
            out.append(
                f"| {r['ip']} | {vol_s} | {r.get('mode') or '—'} | {r.get('ver') or 'old'} | {ctx_s} | {num('played')} | {num('late')} | {num('rtt_ms')} "
                f"| {num('lead_ms')} | {diag} | {r['browser']} |"
            )
        return "\n".join(out)

    MAC_KEY = "__mac__"
    last_ips: list[str] = []

    def current_ips() -> list[str]:
        # "ip*" marks a muted device, so a mute change re-renders the list too.
        return [MAC_KEY] + [r["ip"] + ("*" if r.get("muted") else "") for r in hub.client_rows()]

    def device_volume(ip: str) -> float:
        if ip == MAC_KEY:
            return float(hub.mac_trim) * 100.0
        for c in tuple(hub.clients):
            if c.ip == ip:
                return float(c.volume) * 100.0
        return float(hub.volumes.get(ip, 1.0)) * 100.0

    def device_caption(ip: str, muted: bool = False) -> str:
        if ip == MAC_KEY:
            bits = ["🖥 **Mac speaker** · this Mac"]
            eff = hub.mac_gain
            if abs(eff - hub.mac_trim) > 1e-4:
                bits.append(f"{hub.mac_trim * 100:.0f}% → {eff * 100:.0f}%")
            if engine.muted:
                bits.append("muted")
            return " · ".join(bits)
        for r in hub.client_rows():
            if r["ip"] == ip:
                bits = [("🔇 " if muted else "📱 ") + f"**{ip}**"]
                if r.get("mode"):
                    bits.append(str(r["mode"]))
                ctx = r.get("ctx")
                if ctx and ctx != "running":
                    bits.append(f"ctx **{ctx}**")
                elif ctx:
                    bits.append("ctx running")
                if r.get("vis"):
                    bits.append("background")
                if muted:
                    bits.append("muted")
                return " · ".join(bits)
        return f"📱 **{ip}**"

    # Last values known to be shown by the controls. The 1 s refresh only pushes
    # an update when the server state drifted from them (another tab, the API),
    # so a page never displays a stale source / Master / delay, while a slider the
    # user is dragging is not yanked back by a tick.
    ui = {
        "master": float(hub.master),
        "delay": float(engine.delay_ms),
        "play": not engine.muted,
        "out": engine.output_name,
    }

    def _control_updates(force: bool = False):
        if force or abs(float(hub.master) - ui["master"]) > 1e-6:
            ui["master"] = float(hub.master)
            master_upd = gr.update(value=hub.master * 100.0)
        else:
            master_upd = gr.update()
        if force or abs(float(engine.delay_ms) - ui["delay"]) > 1e-6:
            ui["delay"] = float(engine.delay_ms)
            delay_upd = gr.update(value=engine.delay_ms)
        else:
            delay_upd = gr.update()
        playing = not engine.muted
        if force or playing != ui["play"]:
            ui["play"] = playing
            play_upd = gr.update(value=playing)
        else:
            play_upd = gr.update()
        if force or engine.output_name != ui["out"]:
            ui["out"] = engine.output_name
            out_upd = gr.update(value=engine.output_name)
        else:
            out_upd = gr.update()
        return master_upd, delay_upd, play_upd, out_upd

    # Every refresh pushes the engine's real source into the radio and syncs the
    # controls when needed, so a page can never display a stale state. The
    # handlers below ignore no-op events, so a programmatic update that happens
    # to fire change() never restarts the stream.
    def refresh(force: bool = False):
        ips = current_ips()
        if ips != last_ips:
            last_ips[:] = ips
        return (
            status_md(),
            clients_md(),
            list(last_ips),
            gr.update(value=engine.source),
            *_control_updates(force),
        )

    def on_load():
        # A freshly opened page starts from the build-time widget values; push the
        # real ones unconditionally.
        return refresh(force=True)

    # ------------------------------------------------------------------ handlers
    AUTO_MARGIN_MS = 250.0  # headroom kept below the earliest playout on every device

    MIN_DELAY_MS = 100.0  # below this the Mac path starves and phones drop every chunk

    def on_delay(v: float) -> str:
        engine.set_delay_ms(max(MIN_DELAY_MS, float(v)))
        ui["delay"] = float(engine.delay_ms)
        return status_md()

    def on_auto_tune():
        """Pick L from what the devices actually report.

        Each device sends the minimum lead it saw in the last 2 s window; the
        server keeps the last few. We take the median per device, let the
        tightest device decide, and move L so its lead equals AUTO_MARGIN_MS.
        """
        cur = float(engine.delay_ms)
        per: list[tuple[str, float]] = []
        for c in tuple(hub.clients):
            vals = sorted(c.leads)
            if vals:
                per.append((c.ip, vals[len(vals) // 2]))
        if not per:
            return (
                status_md(),
                gr.update(),
                "**Auto-tune:** no lead samples yet — keep devices connected for a few seconds, then press again.",
            )
        per.sort(key=lambda kv: kv[1])
        worst_ip, worst = per[0]
        target = max(150.0, min(1500.0, round((cur + (AUTO_MARGIN_MS - worst)) / 5.0) * 5.0))
        engine.set_delay_ms(target)
        ui["delay"] = float(engine.delay_ms)
        detail = ", ".join(f"{ip} {v:.0f}" for ip, v in per)
        note = (
            f"**Auto-tune:** L {cur:.0f} → **{target:.0f} ms** · tightest `{worst_ip}` lead {worst:.0f} ms "
            f"(margin {AUTO_MARGIN_MS:.0f} ms) · medians: {detail}"
        )
        return status_md(), gr.update(value=target), note

    def on_device_volume(ip: str, pct: float) -> None:
        if ip == MAC_KEY:
            hub.set_mac_trim(float(pct) / 100.0)
        else:
            hub.set_volume(ip, float(pct) / 100.0)

    def on_master(v: float) -> str:
        hub.set_master(float(v) / 100.0)
        ui["master"] = float(hub.master)
        return status_md()

    def on_mute_all(muted: bool) -> None:
        hub.set_muted(None, muted)

    def on_device_mute(ip: str, muted: bool) -> None:
        hub.set_muted(ip, muted)

    def on_solo(ip: str) -> None:
        hub.solo(ip)

    def on_play(on: bool) -> str:
        engine.set_mute(not bool(on))
        ui["play"] = not engine.muted
        return status_md()

    def on_output(name: str) -> str:
        try:
            engine.set_output(name)
        except Exception as exc:
            return f"**Output error:** {exc}\n\n" + status_md()
        ui["out"] = engine.output_name
        return status_md()

    def on_source(src: str) -> str:
        if src == engine.source:
            return status_md()  # no-op (e.g. refresh pushed the same value)
        try:
            engine.set_source(src)
        except Exception as exc:
            return f"**Source error:** {exc}\n\n" + status_md()
        return status_md()

    # ----------------------------------------------------------------------- ui
    with gr.Blocks(title="Music Party · Control") as demo:
        gr.Markdown(
            f"## Music Party · Control\nPhone page: `{phone_url}` — open it on any device in the same Wi-Fi."
        )

        with gr.Row():
            with gr.Column(scale=1):
                gr.Markdown("### Delay")
                delay = gr.Slider(
                    minimum=100,
                    maximum=1500,
                    value=float(engine.delay_ms),
                    step=5,
                    label="Global delay L (ms)",
                    info="Mac speaker and phones all play at capture time + L. Release to apply. Minimum 100 ms.",
                )
                auto_btn = gr.Button("Auto-tune L", variant="secondary")
                auto_note = gr.Markdown("")
                gr.Markdown("### Speaker playback")
                play = gr.Checkbox(
                    label="Play captured audio on the Mac speaker",
                    value=not engine.muted,
                )

            with gr.Column(scale=1):
                gr.Markdown("### Routing")
                out_dev = gr.Dropdown(
                    choices=devices.output_names(),
                    value=engine.output_name,
                    label="Output device",
                    allow_custom_value=True,
                )
                src = gr.Radio(
                    choices=[
                        ("BlackHole — system audio", "blackhole"),
                        ("Test tone", "tone"),
                    ],
                    value=engine.source,
                    label="Audio source",
                )

        gr.Markdown("### Device volume — one slider per device")
        with gr.Row():
            master = gr.Slider(
                minimum=0,
                maximum=100,
                value=hub.master * 100.0,
                step=5,
                label="Master volume (%)",
                info="Scales every device together, Mac speaker included (max 100% — above that would distort). "
                "Each device keeps its own slider as trim; balance is kept.",
                scale=3,
            )
            mute_all_btn = gr.Button("Mute all", variant="secondary", scale=1, min_width=110)
            unmute_all_btn = gr.Button("Unmute all", variant="primary", scale=1, min_width=110)

        dev_state = gr.State([])

        @gr.render(inputs=[dev_state], triggers=[dev_state.change])
        def render_devices(entries):
            if not entries:
                gr.Markdown("_No devices connected yet._")
                return
            for entry in entries:
                muted = entry.endswith("*")
                ip = entry.rstrip("*")
                with gr.Row(equal_height=True):
                    gr.Markdown(device_caption(ip, muted), scale=2, min_width=220)
                    sl = gr.Slider(
                        minimum=0,
                        maximum=100,
                        value=device_volume(ip),
                        step=5,
                        label=f"Volume % · {'Mac speaker' if ip == MAC_KEY else ip}",
                        show_label=False,
                        container=False,
                        interactive=True,
                        scale=3,
                    )
                    sl.input(lambda v, _ip=ip: on_device_volume(_ip, v), inputs=sl)
                    if ip != MAC_KEY:
                        solo_btn = gr.Button("Solo", size="sm", variant="secondary", scale=0, min_width=70)
                        mute_btn = gr.Button(
                            "Unmute" if muted else "Mute",
                            size="sm",
                            variant="primary" if muted else "secondary",
                            scale=0,
                            min_width=90,
                        )
                        solo_btn.click(lambda _ip=ip: on_solo(_ip))
                        mute_btn.click(lambda _m=not muted, _ip=ip: on_device_mute(_ip, _m))

        status = gr.Markdown(value=status_md())
        clients = gr.Markdown(value=clients_md())

        timer = gr.Timer(1.0)
        refresh_outputs = [status, clients, dev_state, src, master, delay, play, out_dev]
        timer.tick(refresh, outputs=refresh_outputs)
        demo.load(on_load, outputs=refresh_outputs)

        delay.release(on_delay, inputs=delay, outputs=status)
        auto_btn.click(on_auto_tune, outputs=[status, delay, auto_note])
        master.input(on_master, inputs=master, outputs=status)
        mute_all_btn.click(lambda: on_mute_all(True))
        unmute_all_btn.click(lambda: on_mute_all(False))
        play.change(on_play, inputs=play, outputs=status)
        out_dev.change(on_output, inputs=out_dev, outputs=status)
        src.change(on_source, inputs=src, outputs=status)

    return demo
