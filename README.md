# Music Party 🎵

**Turn a Mac and a handful of phones into one synchronized speaker system over local Wi-Fi.**

Music Party captures the Mac's system audio through [BlackHole](https://existential.audio/blackhole/),
delays it by a configurable amount `L`, plays it on the Mac speaker **and** streams it to every
phone/tablet on the same network through a plain browser page. Every device plays the same sample
at `capture_time + L`, so they sound in sync — no app to install, no internet required.

[မြန်မာဘာသာ ဖတ်ရန် →](README.my.md)

```
System audio ──▶ BlackHole 2ch ──▶ 48 kHz ring buffer ──▶ +L ms ──┬─▶ Mac speaker (delayed by L − output latency)
                                                                   └─▶ WebSocket PCM chunks ─▶ phones / tablets (browser)
```

## Features

- **Zero-install listeners** — open `http://<mac-ip>:8080/` on any phone, tap *Tap to join audio*.
- **Sample-timestamped sync** — NTP-style ping/pong clock sync + Web Audio scheduling.
  Works on plain HTTP LAN (buffered `AudioBufferSourceNode` mode) and upgrades to an
  `AudioWorklet` automatically on HTTPS/localhost.
- **Live control panel** at `/admin` (Gradio):
  - global delay slider + **Auto-tune L** (picks `L` from what devices actually report)
  - **Master volume** that scales all devices while keeping each device's balance
  - **one volume slider per device** (plus the Mac speaker), **Solo / Mute**, **Mute all**
  - Mac speaker on/off, volume, output device, audio source (`blackhole` / `mic` / `mix` / `tone`)
  - Microphone FX: mic volume, Bass, Treble, Echo level / delay / repeat + presets
  - live telemetry per device: audio-context state, played/late chunks, lead, RTT, mode
- **Bit-transparent audio path** — the source is carried as raw float32 with no gain, no limiter
  and no resampling on the phone, and whole-sample, unfiltered reads on the Mac speaker, so what
  you hear is the original track, not a processed copy. All gains are capped at 100 %.
- **Any input works** — BlackHole, a stereo interface, or a mono microphone (external USB mic, built-in mic): mono inputs are duplicated to stereo automatically.
- **Karaoke Mix** — capture **BlackHole (system audio) and a microphone at the same time** and sum them, so you can sing over the music on every phone. The vocal has its **own delay M** (`Mic delay M` slider, 20–1000 ms, default 60), independent of the music delay L: the Mac speaker monitors your voice in near real time (M, never less than Mac output latency + 30 ms → 64.4 ms at default), while phones receive the vocal ≥ 250 ms ahead so it stays in sync with the music they play. A healthy mix shows `mix underruns 0` and `underruns 0`.
- **Sound-card style Mic FX** — mic volume, Low cut / rumble filter (0–200 Hz), Bass (±12 dB), Treble (±12 dB), Echo level / delay / repeat, with one-click presets (Flat, Voice clarity, Karaoke echo, Deep echo, Bass boost).
- **Music EQ (optional)** — Bass / Treble shelves (±12 dB) for the captured system audio, applied to the Mac speaker and all phones alike, with presets (Flat, Bass +5, Treble +3, Warm, Party). **Flat is a hard bypass — the music stays bit-exact.**
- **Simple HTTP API** for scripting (`GET /api/status`, `POST /api/volume`).
- Single Python process, vanilla JS frontend, no build step.

## Requirements

- macOS (CoreAudio device handling is macOS-specific) with Python 3.11+
- [BlackHole 2ch](https://existential.audio/blackhole/) virtual audio device
- A Wi-Fi network where the Mac and phones can reach each other

## Install

```bash
git clone <your-fork-url> music-party
cd music-party
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Install BlackHole once, then make the driver visible to CoreAudio:

```bash
brew install --cask blackhole-2ch
sudo killall coreaudiod        # or simply reboot
```

Then set **System Settings → Sound → Output = BlackHole 2ch** and **do not mute it**
(muting kills the loopback signal). Music Party plays the delayed copy to your physical
speakers itself.

## Run

```bash
./start.sh                     # blackhole source, L = 700 ms, port 8080
# or
.venv/bin/python -m music_party --source blackhole --delay-ms 700 --port 8080
# no BlackHole yet? try the built-in test tone
.venv/bin/python -m music_party --source tone --delay-ms 400
```

The terminal prints the URLs:

| What | URL |
|---|---|
| Phones / tablets | `http://<mac-ip>:8080/` |
| Control panel | `http://127.0.0.1:8080/admin` |
| Status JSON | `http://127.0.0.1:8080/api/status` |

On each phone: open the page, tap **Tap to join audio**, keep the tab in the foreground and
the screen on. Use **Sync offset** (±100 ms) if a particular device is consistently early/late.

### Options

| Option | Default | Description |
|---|---|---|
| `--source` | `blackhole` | `blackhole` / `mic` / `tone` |
| `--input` | — | input device name (overrides `--source`) |
| `--output` | built-in speakers | speaker device name |
| `--delay-ms` | `400` | global delay `L` in ms |
| `--mac-latency-ms` | auto | override the Mac output-path latency |
| `--block` | `480` | frames per block (10 ms at 48 kHz) |
| `--host` / `--port` | `0.0.0.0` / `8080` | bind address / port |
| `--no-admin` | off | disable the Gradio control panel |
| `--list` | — | list CoreAudio devices and exit |

## Control panel

`/admin` (Gradio) changes everything live while the party is running:

| Control | What it does |
|---|---|
| **Global delay L (ms)** | 0–1500 ms; speaker and phones all move to `t + L` |
| **Auto-tune L** | picks `L` from the minimum playout lead each device reports over 2 s windows (250 ms headroom kept for the tightest device) |
| **Master volume (%)** | scales every device together — per-device balance is preserved |
| **Device volume — one slider per device** | Mac speaker + one slider per connected device (0–100 %), applied live, saved to `data/volumes.json` |
| **Mute all / Unmute all** | silence / restore every phone without touching trims |
| **Solo / Mute** per row | let only one device play, or mute one |
| **Play captured audio on the Mac speaker** | mute/unmute the Mac output |
| **Output device / Audio source / Input device** | re-route without restarting |

### HTTP API

```bash
curl http://127.0.0.1:8080/api/status

curl -X POST http://127.0.0.1:8080/api/volume -H 'Content-Type: application/json' \
     -d '{"ip":"192.168.1.50","value":0.6}'      # device trim (0..1), "all", or "mac"
     -d '{"master":0.8}'                          # master fader
     -d '{"mute":"all","muted":true}'             # mute all / one ip
     -d '{"solo":"192.168.1.50"}'                 # solo one device
```

## How it works

1. **Capture** — BlackHole is opened as a 48 kHz stereo input; every 10 ms block is stamped with a
   host monotonic timestamp and written to a 20 s ring buffer.
2. **Delay line** — the Mac output callback reads at a fractional playhead locked to the wall
   clock: `playhead = (now − anchor) − target_fill`, where `target_fill = L − mac_output_latency`;
   a slow PI controller only absorbs the residual clock drift. The speaker therefore plays at
   `t + L` as well.
3. **Broadcast** — each captured block becomes one binary WebSocket frame:
   `struct "<IId"` (`seq`, `frames`, `playout_ms`) followed by interleaved **float32** stereo PCM
   (lossless — no quantisation, no clipping).
4. **Playback** — the browser measures its clock offset with ping/pong (min-RTT filter), maps
   `playout_ms` through one stable affine host→AudioContext mapping and schedules the chunk.
   On HTTPS/localhost an `AudioWorklet` plays samples at the exact render time; on plain HTTP LAN
   the client batches 100 ms into `AudioBufferSourceNode`s; contiguous batches are butt-joined
   without fades (fades only at real discontinuities).
5. **Output** — device gain = local slider × server-sent effective value (`trim × master`, or 0
   when muted), capped at 100 %. At unity gain the chain is untouched; the WaveShaper limiter
   stays bypassed and only exists as a safety net.

## Project structure

```
music_party/        Python package: engine, server, Gradio admin UI, CLI
web/                Phone page (index.html, app.js, worklet.js)
tests/              Unit tests (stdlib unittest, no extra dependencies)
data/               Runtime state (volume trims + master) — git-ignored
AGENTS.md           Detailed guide for AI agents / contributors (protocol, invariants, pitfalls)
README.my.md        Burmese documentation
start.sh            Launcher script
```

## Development

```bash
.venv/bin/python -m unittest discover -s tests -v   # unit tests
node --check web/app.js && node --check web/worklet.js
```

Read [`AGENTS.md`](AGENTS.md) before changing timing or protocol code — it documents the
wire format, the volume model, the Gradio pitfalls and the testing recipes (including how to
drive the phone page with headless Chrome). Contributions are welcome: see
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## Troubleshooting

| Problem | Fix |
|---|---|
| `no input device matching 'blackhole'` | BlackHole not loaded: `sudo killall coreaudiod` or reboot; check with `--list` |
| No sound on the Mac | System output must be BlackHole 2ch and unmuted; pick speakers with `--output` |
| Phone can't open the page | Same Wi-Fi? Allow incoming connections for Python in the macOS firewall |
| Phone joins but stays silent | Check the page hint, the device's media volume, and the `ctx` column in `/admin`; reload to get the latest JS |
| External microphone missing from **Input device** | It must be connected before the page loads — reload `/admin`; mono microphones are listed and shown as `(mono → stereo)` in the status |
| Occasional stutter / clicks | Keep the tab in the foreground with the screen on; raise `L` or press **Auto-tune L** |
| `brew install switchaudio-osx` fails in a sandbox | Switch the output manually in System Settings |

## Security

Music Party is designed for a trusted local network: it has **no authentication**. Do not expose
port 8080 to the internet. See [`SECURITY.md`](SECURITY.md).

## License

[MIT](LICENSE)
