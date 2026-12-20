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
        mix_line = ""
        if s["source"] == "mix":
            mix_line = (
                f"**Mix (karaoke)** · {s['input']} + 🎤 {s.get('mic_input', '')}"
                f"  ·  mic underruns {s.get('mix_underruns', 0)}"
                f"  ·  phone lead {s.get('phone_lead_ms', 0):.0f} ms"
            )
        mic_delay_line = ""
        if s.get("mic_input"):
            mic_delay_line = (
                f"**Mic delay M** · {s['mic_delay_ms']:.0f} ms  →  Mac monitor "
                f"{s['mic_monitor_delay_ms']:.0f} ms · phones {s['mic_phone_delay_ms']:.0f} ms"
            )
        else:
            mic_delay_line = "**Microphone** · off (source is not Mic / Mix — no mic audio is captured)"
        fx = s.get("mic_fx", {})
        fx_active = (
            abs(fx.get("gain", 1.0) - 1.0) > 1e-6
            or fx.get("low_cut_hz", 0.0) > 0.0
            or fx.get("bass_db", 0.0) != 0.0
            or fx.get("treble_db", 0.0) != 0.0
            or fx.get("echo_level", 0.0) > 0.0
        )
        fx_line = ""
        if fx_active:
            fx_line = (
                f"**Mic FX** · gain {fx['gain'] * 100:.0f}%"
                + (f" · low cut {fx.get('low_cut_hz', 0.0):.0f} Hz" if fx.get("low_cut_hz", 0.0) > 0 else "")
                + f" · bass {fx['bass_db']:+.0f} dB · treble {fx['treble_db']:+.0f} dB · "
                f"echo {fx['echo_level'] * 100:.0f}% @{fx['echo_delay_ms']:.0f} ms "
                f"(repeat {fx['echo_feedback'] * 100:.0f}%)"
            )
        meq = s.get("music_eq", {})
        meq_on = abs(meq.get("bass_db", 0.0)) > 1e-6 or abs(meq.get("treble_db", 0.0)) > 1e-6
        if meq_on:
            meq_line = (
                f"**Music EQ** · bass {meq.get('bass_db', 0.0):+.0f} dB · "
                f"treble {meq.get('treble_db', 0.0):+.0f} dB"
            )
        else:
            meq_line = "**Music EQ** · Flat (bit-exact, no processing)"
        return "\n".join(
            [
                "### Status",
                "",
                f"**Source** · `{s['source']}` → {s['input']}{in_note}",
                *([mix_line] if mix_line else []),
                *([mic_delay_line] if mic_delay_line else []),
                *([fx_line] if fx_line else []),
                meq_line,
                f"**Output** · {s['output']}",
                f"**Global delay L** · {s['delay_ms']:.0f} ms",
                f"**Mac path delay** · {s['target_fill_ms']:.1f} ms (output latency {s['mac_latency_ms']:.1f} ms)",
                f"**Buffer fill** · {s['fill_ms']:.1f} ms",
                f"**Speaker playback** · {play_state}",
                f"**xruns in / out / underruns** · {s['xruns_in']} / {s['xruns_out']} / {s['underruns']}"
                f"  ·  timeline resyncs {s.get('resyncs', 0)}",
                f"**Chunks captured** · {s['chunks']}",
                f"**Phones connected** · {len(hub.clients)}",
                f"**Master volume** · {hub.master * 100:.0f}%  ·  muted: {muted_names()}",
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
            return float(engine.gain) * 100.0
        for c in tuple(hub.clients):
            if c.ip == ip:
                return float(c.volume) * 100.0
        return float(hub.volumes.get(ip, 1.0)) * 100.0

    def device_caption(ip: str, muted: bool = False) -> str:
        if ip == MAC_KEY:
            return "🖥 **Mac speaker** · this Mac" + (" · muted" if engine.muted else "")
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

    def _inp_value():
        if engine.source == "tone":
            return None
        return engine.mic_name if engine.source == "mix" else engine.input_name

    # Every refresh pushes the engine's real source/input into the radio and the
    # dropdown, so a page can never display "blackhole" while the engine is
    # actually running "mix" (or stay stale after another tab/API switched it).
    # The handlers below ignore no-op events, so a programmatic update that
    # happens to fire change() never restarts the audio streams.
    def refresh():
        ips = current_ips()
        if ips != last_ips:
            last_ips[:] = ips
        return (
            status_md(),
            clients_md(),
            list(last_ips),
            gr.update(value=engine.source),
            gr.update(value=_inp_value(), interactive=engine.source != "tone"),
        )

    # ------------------------------------------------------------------ handlers
    AUTO_MARGIN_MS = 250.0  # headroom kept below the earliest playout on every device

    MIN_DELAY_MS = 100.0  # below this the Mac path starves and phones drop every chunk

    def on_delay(v: float) -> str:
        engine.set_delay_ms(max(MIN_DELAY_MS, float(v)))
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
        detail = ", ".join(f"{ip} {v:.0f}" for ip, v in per)
        note = (
            f"**Auto-tune:** L {cur:.0f} → **{target:.0f} ms** · tightest `{worst_ip}` lead {worst:.0f} ms "
            f"(margin {AUTO_MARGIN_MS:.0f} ms) · medians: {detail}"
        )
        return status_md(), gr.update(value=target), note

    def on_device_volume(ip: str, pct: float) -> None:
        if ip == MAC_KEY:
            engine.set_gain(float(pct) / 100.0)
        else:
            hub.set_volume(ip, float(pct) / 100.0)

    def on_master(v: float) -> str:
        hub.set_master(float(v) / 100.0)
        return status_md()

    def on_mute_all(muted: bool) -> None:
        hub.set_muted(None, muted)

    def on_device_mute(ip: str, muted: bool) -> None:
        hub.set_muted(ip, muted)

    def on_solo(ip: str) -> None:
        hub.solo(ip)

    def on_play(on: bool) -> str:
        engine.set_mute(not bool(on))
        return status_md()

    def on_mic_delay(v: float) -> str:
        engine.set_mic_delay_ms(float(v))
        return status_md()

    def on_output(name: str) -> str:
        try:
            engine.set_output(name)
        except Exception as exc:
            return f"**Output error:** {exc}\n\n" + status_md()
        return status_md()

    def on_source(src: str):
        if src == engine.source:
            return status_md(), gr.update()  # no-op (e.g. refresh pushed the same value)
        try:
            engine.set_source(src)
        except Exception as exc:
            return f"**Source error:** {exc}\n\n" + status_md(), gr.update()
        if src == "tone":
            return status_md(), gr.update(value=None, interactive=False)
        if src == "mix":
            return status_md(), gr.update(value=engine.mic_name, interactive=True)
        return status_md(), gr.update(value=engine.input_name, interactive=True)

    def on_input(name: str | None) -> str:
        if not name or engine.source == "tone":
            return status_md()
        current = engine.mic_name if engine.source == "mix" else engine.input_name
        if name == current:
            return status_md()  # no-op: do not restart the streams
        try:
            engine.set_source(engine.source, name)
        except Exception as exc:
            return f"**Input error:** {exc}\n\n" + status_md()
        return status_md()

    def on_fx(**kw):
        engine.set_mic_fx(**kw)
        return status_md()

    def on_music_eq(**kw):
        engine.set_music_eq(**kw)
        return status_md()

    MUSIC_EQ_PRESETS = {
        "flat": dict(bass_db=0.0, treble_db=0.0),
        "bass": dict(bass_db=5.0, treble_db=0.0),
        "treble": dict(bass_db=0.0, treble_db=3.0),
        "warm": dict(bass_db=3.0, treble_db=-1.0),
        "party": dict(bass_db=5.0, treble_db=3.0),
    }

    def on_music_eq_preset(name: str):
        engine.set_music_eq(**MUSIC_EQ_PRESETS[name])
        m = engine.music_eq
        return status_md(), gr.update(value=m["bass_db"]), gr.update(value=m["treble_db"])

    FX_PRESETS = {
        "flat": dict(gain=1.0, low_cut_hz=0.0, bass_db=0.0, treble_db=0.0, echo_level=0.0, echo_delay_ms=180.0, echo_feedback=0.35),
        "karaoke": dict(gain=1.1, low_cut_hz=80.0, bass_db=2.0, treble_db=1.0, echo_level=0.35, echo_delay_ms=160.0, echo_feedback=0.4),
        "deep": dict(gain=1.0, low_cut_hz=80.0, bass_db=0.0, treble_db=0.0, echo_level=0.55, echo_delay_ms=260.0, echo_feedback=0.55),
        "bass": dict(gain=1.0, low_cut_hz=0.0, bass_db=6.0, treble_db=1.0, echo_level=0.25, echo_delay_ms=180.0, echo_feedback=0.35),
        "clarity": dict(gain=1.1, low_cut_hz=90.0, bass_db=-1.0, treble_db=4.0, echo_level=0.0, echo_delay_ms=180.0, echo_feedback=0.35),
    }

    def on_fx_preset(name: str):
        engine.set_mic_fx(**FX_PRESETS[name])
        f = engine.mic_fx
        return (
            status_md(),
            gr.update(value=f["gain"] * 100.0),
            gr.update(value=f["bass_db"]),
            gr.update(value=f["treble_db"]),
            gr.update(value=f["echo_level"] * 100.0),
            gr.update(value=f["echo_delay_ms"]),
            gr.update(value=f["echo_feedback"] * 100.0),
            gr.update(value=f.get("low_cut_hz", 0.0)),
        )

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
                mic_delay = gr.Slider(
                    minimum=20,
                    maximum=1000,
                    value=float(engine.mic_delay_ms),
                    step=5,
                    label="Mic delay M (ms) — vocal latency (Mix / Mic)",
                    info="Mac speaker hears the voice M ms after it is sung (min ≈ output latency + 30 ms). "
                    "Phones always get ≥ 250 ms so the vocal stays aligned with the music they play.",
                )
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
                        ("BlackHole — system audio only", "blackhole"),
                        ("Microphone only", "mic"),
                        ("Mix — BlackHole + microphone (karaoke 🎤)", "mix"),
                        ("Test tone", "tone"),
                    ],
                    value=engine.source,
                    label="Audio source",
                )
                inp = gr.Dropdown(
                    choices=devices.input_names(),
                    value=(
                        None
                        if engine.source == "tone"
                        else engine.mic_name
                        if engine.source == "mix"
                        else engine.input_name
                    ),
                    label="Microphone / input device (used by Mic and Mix)",
                    interactive=engine.source != "tone",
                )

        gr.Markdown("### Device volume — one slider per device")
        with gr.Row():
            master = gr.Slider(
                minimum=0,
                maximum=100,
                value=hub.master * 100.0,
                step=5,
                label="Master volume (%)",
                info="Scales every device together (max 100% — above that would distort). Balance is kept.",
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

        fx0 = engine.mic_fx
        gr.Markdown("### Microphone FX — sound-card style (active in **Mic** and **Mix** mode)")
        with gr.Row():
            fx_gain = gr.Slider(0, 200, fx0["gain"] * 100.0, step=5, label="Mic volume (%)")
            fx_lowcut = gr.Slider(
                0, 200, fx0.get("low_cut_hz", 0.0), step=5,
                label="Low cut / rumble filter (Hz)",
                info="Removes rumble and handling noise below this frequency (0 = off). 80–100 Hz keeps the voice clean.",
            )
            fx_bass = gr.Slider(-12, 12, fx0["bass_db"], step=1, label="Bass (dB)")
            fx_treble = gr.Slider(-12, 12, fx0["treble_db"], step=1, label="Treble (dB)")
        with gr.Row():
            fx_echo = gr.Slider(0, 100, fx0["echo_level"] * 100.0, step=5, label="Echo level (%)")
            fx_delay = gr.Slider(60, 400, fx0["echo_delay_ms"], step=10, label="Echo delay (ms)")
            fx_fb = gr.Slider(0, 80, fx0["echo_feedback"] * 100.0, step=5, label="Echo repeat (%)")
        with gr.Row():
            fx_flat_btn = gr.Button("Flat (off)")
            fx_clarity_btn = gr.Button("Voice clarity", variant="primary")
            fx_karaoke_btn = gr.Button("Karaoke echo")
            fx_deep_btn = gr.Button("Deep echo")
            fx_bass_btn = gr.Button("Bass boost")
        fx_gain.input(lambda v: on_fx(gain=float(v) / 100.0), inputs=fx_gain, outputs=status)
        fx_lowcut.input(lambda v: on_fx(low_cut_hz=float(v)), inputs=fx_lowcut, outputs=status)
        fx_bass.input(lambda v: on_fx(bass_db=float(v)), inputs=fx_bass, outputs=status)
        fx_treble.input(lambda v: on_fx(treble_db=float(v)), inputs=fx_treble, outputs=status)
        fx_echo.input(lambda v: on_fx(echo_level=float(v) / 100.0), inputs=fx_echo, outputs=status)
        fx_delay.input(lambda v: on_fx(echo_delay_ms=float(v)), inputs=fx_delay, outputs=status)
        fx_fb.input(lambda v: on_fx(echo_feedback=float(v) / 100.0), inputs=fx_fb, outputs=status)
        fx_outputs = [status, fx_gain, fx_bass, fx_treble, fx_echo, fx_delay, fx_fb, fx_lowcut]
        fx_flat_btn.click(lambda: on_fx_preset("flat"), outputs=fx_outputs)
        fx_clarity_btn.click(lambda: on_fx_preset("clarity"), outputs=fx_outputs)
        fx_karaoke_btn.click(lambda: on_fx_preset("karaoke"), outputs=fx_outputs)
        fx_deep_btn.click(lambda: on_fx_preset("deep"), outputs=fx_outputs)
        fx_bass_btn.click(lambda: on_fx_preset("bass"), outputs=fx_outputs)

        meq0 = engine.music_eq
        gr.Markdown(
            "### Music EQ — BlackHole / system audio (all devices: Mac speaker + phones)"
        )
        with gr.Row():
            meq_bass = gr.Slider(
                -12, 12, meq0["bass_db"], step=1, label="Music bass (dB)",
                info="Low shelf ~120 Hz. 0 dB = Flat = bit-exact original sound.",
            )
            meq_treble = gr.Slider(
                -12, 12, meq0["treble_db"], step=1, label="Music treble (dB)",
                info="High shelf ~4 kHz. 0 dB = Flat = bit-exact original sound.",
            )
        with gr.Row():
            meq_flat_btn = gr.Button("Flat (bit-exact)", variant="primary")
            meq_bass_btn = gr.Button("Bass +5 dB")
            meq_treble_btn = gr.Button("Treble +3 dB")
            meq_warm_btn = gr.Button("Warm")
            meq_party_btn = gr.Button("Party (bass+treble)")
        meq_bass.input(lambda v: on_music_eq(bass_db=float(v)), inputs=meq_bass, outputs=status)
        meq_treble.input(lambda v: on_music_eq(treble_db=float(v)), inputs=meq_treble, outputs=status)
        meq_outputs = [status, meq_bass, meq_treble]
        meq_flat_btn.click(lambda: on_music_eq_preset("flat"), outputs=meq_outputs)
        meq_bass_btn.click(lambda: on_music_eq_preset("bass"), outputs=meq_outputs)
        meq_treble_btn.click(lambda: on_music_eq_preset("treble"), outputs=meq_outputs)
        meq_warm_btn.click(lambda: on_music_eq_preset("warm"), outputs=meq_outputs)
        meq_party_btn.click(lambda: on_music_eq_preset("party"), outputs=meq_outputs)

        timer = gr.Timer(1.0)
        timer.tick(refresh, outputs=[status, clients, dev_state, src, inp])
        demo.load(refresh, outputs=[status, clients, dev_state, src, inp])

        delay.release(on_delay, inputs=delay, outputs=status)
        mic_delay.release(on_mic_delay, inputs=mic_delay, outputs=status)
        auto_btn.click(on_auto_tune, outputs=[status, delay, auto_note])
        master.input(on_master, inputs=master, outputs=status)
        mute_all_btn.click(lambda: on_mute_all(True))
        unmute_all_btn.click(lambda: on_mute_all(False))
        play.change(on_play, inputs=play, outputs=status)
        out_dev.change(on_output, inputs=out_dev, outputs=status)
        src.change(on_source, inputs=src, outputs=[status, inp])
        inp.change(on_input, inputs=inp, outputs=status)

    return demo
