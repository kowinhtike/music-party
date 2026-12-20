# Music Party 🎵

Same Wi-Fi ပေါ်က Mac နဲ့ Android/iPhone တွေက သီချင်းကို တစ်ပြိုင်နက် နားထောင်နိုင်တဲ့ local party audio system။

[English README →](README.md)

**အနှစ်ချုပ်:** System sound → BlackHole 2ch → timestamped ring buffer → delay `L` → Mac speaker နဲ့ browser client အားလုံး `t + L` မှာ တူညီစွာ ထုတ်တယ်။ Mac speaker ကိုပါ delay ချထားတာကြောင့် device အားလုံးရဲ့ relative offset က ~0 ဖြစ်တယ်။

## အဓိက လုပ်ဆောင်ချက်များ

- **Sync playback** — Mac speaker နဲ့ ဖုန်း/tablet အားလုံး `t + L` မှာ တစ်ပြိုင်နက် ထွက် (delay L ကို 100–1500 ms ချိန်၊ Auto-tune L ပါ)
- **Bit-transparent အသံ** — float32 အတိုင်း ပို့၊ phone မှာ gain 1.0 / limiter ပိတ်၊ Mac ဘက်လည်း windowed-sinc နဲ့ မူရင်းအတိုင်း ဖွင့် — မူရင်းသီချင်းနဲ့ တူတယ်
- **Karaoke Mix** — BlackHole (system audio) နဲ့ microphone ကို **တစ်ပြိုင်နက်** ဖမ်းပြီး ပေါင်းထည့် (သီချင်းဆိုထည့်လို့ရ)
- **Microphone FX (sound-card style)** — Mic volume, Bass, Treble, Echo level/delay/repeat + preset များ
- **Device volume list** — Mac speaker + device တစ်ခုချင်းစီအတွက် slider (0–100%), Master volume, Mute all, Solo/Mute

## ဖွဲ့စည်းပုံ

```
AGENTS.md            AI agent / developer အတွက် အသေးစိတ်လမ်းညွှန် (protocol, invariants, pitfalls)
music_party/
  __main__.py        CLI entry point (python -m music_party)
  audio_engine.py    capture → ring buffer → delayed speaker output + broadcast chunks
  devices.py         CoreAudio device discovery
  admin_ui.py        Gradio control panel (mounted at /admin)
  server.py          FastAPI: static page, /ws (clock sync + audio), /api/status, /api/volume
web/
  index.html         phone UI
  app.js             clock sync (ping/pong), scheduling, calibration slider
  worklet.js         AudioWorklet player (plays chunks at exact AudioContext time)
tests/               unit tests (python -m unittest discover -s tests)
data/
  volumes.json       device volume trims + master volume (auto-created, git-ignored)
start.sh             launcher (blackhole, delay 700 ms, port 8080)
requirements.txt
LICENSE              MIT
```

> ဒီ project ကို ပြင်မယ့် AI agent / developer အတွက် အသေးစိတ် လမ်းညွှန်ချက် (protocol, timing model, သတိထားရမယ့်အချက်များ) ကို **`AGENTS.md`** မှာ ဖတ်ပါ။

## Setup

```bash
cd music-party
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

BlackHole (တစ်ခါပဲ လိုတယ်):

```bash
brew install --cask blackhole-2ch
sudo killall coreaudiod        # ဒါမှမဟုတ် Mac ကို restart
```

System Settings → Sound → **Output = BlackHole 2ch** ရွေးပါ။ Mute မလုပ်ပါနဲ့ (mute လုပ်ရင် loopback ထဲ အသံမဝင်ဘူး)။

## Run

```bash
./start.sh                     # blackhole, L = 700 ms, port 8080
# ဒါမှမဟုတ်
.venv/bin/python -m music_party --source blackhole --delay-ms 700 --port 8080

# BlackHole မရှိသေးရင် tone နဲ့ စမ်းလို့ရတယ် (440Hz sine)
.venv/bin/python -m music_party --source tone --delay-ms 400
```

Terminal မှာ ပြလာမယ့် `http://<mac-ip>:8080` ကို ဖုန်း (တူညီတဲ့ Wi-Fi) က browser နဲ့ ဖွင့်ပြီး **Tap to join audio** နှိပ်ပါ။

Mac ပေါ်က control panel က `http://127.0.0.1:8080/admin` (Gradio)။

## Control panel (Gradio)

`/admin` မှာ party လည်နေတုန်း live ပြောင်းလို့ရတယ်:

| control | လုပ်ဆောင်ချက် |
|---|---|
| **Global delay L (ms)** slider | 0–1500ms၊ လက်လွှတ်လိုက်တာနဲ့ Mac speaker နဲ့ ဖုန်းအားလုံး `t + L` ပြောင်းသွားတယ် |
| **Auto-tune L** button | device တွေဆီက lead (2s window အတွင်း အနည်းဆုံး lead) ကိုကြည့်ပြီး L ကို အလိုလိုချိန်တယ် — အနည်းဆုံး lead ရှိတဲ့ device ကို 250ms headroom ရအောင် L ရွှေ့တယ် |
| **Master volume (%)** | device အားလုံးကို တစ်ပြိုင်နက် အချိုးကျ ချိန် (trim × master) — device တစ်ခုစီရဲ့ balance မပျက် |
| **Device volume — one slider per device** | Mac speaker + ချိတ်ထားတဲ့ device တိုင်းအတွက် slider (0–100%)၊ ဆွဲတာနဲ့ ချက်ချင်းရောက်၊ တန်ဖိုးတွေ `data/volumes.json` မှာ သိမ်း |
| **Mute all / Unmute all** | device အားလုံး တိတ်/ပြန်လွှတ် (trim မပျက်) |
| **Solo / Mute** (row တစ်ခုစီ) | အဲဒီ device တစ်ခုကိုပဲ သီးသန့်ထွက်စေ / တိတ်စေ |
| **Play captured audio on the Mac speaker** | BlackHole ကနေ ဖမ်းထားတဲ့ အသံကို speaker ထဲ ထုတ်/တိတ် (mute) |
| **Output device** | speaker device ပြောင်း (stream ပြန်ဖွင့်တယ်) |
| **Audio source** | `blackhole` (system audio) / `mic` (mic တစ်ခုတည်း) / **`mix` (BlackHole + mic တစ်ပြိုင်နက် — karaoke 🎤)** / `tone` ပြောင်း |
| **Mic delay M** | mic အတွက် သီးသန့် delay (20–1000 ms, default 60) — သီချင်း delay `L` နဲ့ မသက်ဆိုင်ဘဲ ကိုယ်ပိုင်ရွှေ့။ Mac speaker က mic ကို realtime (M ms၊ အနည်းဆုံး Mac output latency + 30 ms = default 64.4 ms) ထုတ်ပြီး ဖုန်းတွေက vocal ကို ≥ 250 ms ကြိုပို့လို့ သီချင်းနဲ့ ကိုက်နေတယ် |
| **Microphone FX** | mic အတွက် sound-card style — Mic volume (0–200%), **Low cut / rumble filter (0–200 Hz)**, Bass (±12 dB), Treble (±12 dB), Echo level / Echo delay (60–400 ms) / Echo repeat (0–80%) slider ၇ ခု + preset ခလုတ်များ (Flat, **Voice clarity**, Karaoke echo, Deep echo, Bass boost) |
| **Music EQ** | BlackHole ကနေ ဖမ်းထားတဲ့ သီချင်းအတွက် Bass / Treble shelf (±12 dB) — Mac speaker ရော ဖုန်းအားလုံးပါ အတူတူရတယ်၊ preset များ (Flat, Bass +5, Treble +3, Warm, Party)။ **Flat ဆိုရင် လုံးဝ bypass — မူရင်းအသံ အတိအကျ** |
| **Input device** | BlackHole မဟုတ်တဲ့ input ရွေးချယ် — mono microphone (external USB mic, built-in mic) တွေလည်း ပါတယ်၊ stereo ဖြစ်အောင် အလိုလို ပွားပေးတယ် (status မှာ `mono → stereo`) |
| Status | delay, Mac path delay, buffer fill, xruns, chunks, connected phones, master volume — ၁ စက္ကန့်တစ်ခါ refresh |

**မူရင်းအသံအတိုင်း (bit-transparent) ဖွင့်တဲ့ပုံစံ:** အသံကို float32 အတိုင်း (16-bit ပြောင်းလဲမှုမရှိဘဲ) ပို့တယ်၊ phone မှာ gain = 1.0၊ limiter ကို ပိတ်ထားတယ် (WaveShaper curve = null)၊ ဆက်တိုက် batch တွေကို fade မပါဘဲ ဆက်စေတယ်။ Mac speaker ဘက်လည်း sample တစ်ခုချင်းစီကို ပြောင်းလဲမှုမရှိဘဲ (interpolation/filter မရှိဘဲ) ဖွင့်တယ်။ ဒါကြောင့် ကြားရတဲ့အသံက မူရင်းသီချင်းနဲ့ တူတယ်။

**Volume:** အားလုံး **အများဆုံး 100%** သာ ဖြစ်တယ် (trim, master, Mac gain အားလုံး 0–100%) — 100% ကျော် တင်လို့မရအောင် ကန့်သတ်ထားတယ်၊ ကျော်ရင် အသံ စုတ်ပြဲပြီး "radio fx" လို ဖြစ်လို့ပါ။ 100% အောက် (ဥပမာ 70%) ဆိုတာ မူရင်းအသံကို အေးဆေးချလိုက်တာပဲ (သံစဉ် မပြောင်းဘူး)။ device ကို ပိုကျယ်ချင်ရင် စက်ရဲ့ hardware volume ခလုတ်နဲ့ တင်ပါ။

**Script ကနေ ချိန်ချင်ရင်:** `POST /api/volume` — `{"ip":"192.168.1.50","value":0.6}`, `{"ip":"mac","value":1.0}`, `{"master":0.8}`, `{"mute":"all","muted":true}`, `{"solo":"192.168.1.50"}`

Gradio UI မလိုရင် `--no-admin` ထည့်ပြီး ပိတ်ထားလို့ရတယ်။

| option | default | ရှင်းလင်းချက် |
|---|---|---|
| `--source` | `blackhole` | `blackhole` / `mic` / `tone` |
| `--input` | — | input device နာမည် (source ကို override) |
| `--output` | built-in speakers | speaker device နာမည် |
| `--delay-ms` | `400` | global delay `L` |
| `--mac-latency-ms` | auto | Mac output path latency ကို ကိုယ်တိုင်သတ်မှတ် |
| `--block` | `480` | frames per block (10ms) |
| `--host` / `--port` | `0.0.0.0` / `8080` | bind address / port |
| `--no-admin` | off | Gradio control panel ကို ပိတ် |
| `--list` | — | audio device စာရင်း |

## ဘယ်လိုအလုပ်လုပ်လဲ

1. **Capture** — BlackHole ကို input အနေနဲ့ ဖွင့်ပြီး 48kHz stereo block တွေ ဖတ်တယ်။ block တစ်ခုချင်းစီကို host monotonic time နဲ့ stamp လုပ်တယ်။
2. **Ring buffer** — 20 စက္ကန့်စာ buffer၊ absolute sample index နဲ့ ရေးတယ်။
3. **Mac speaker** — output callback က wall clock နဲ့ ချိန်ထားတဲ့ playhead (`(now − anchor) − target_fill`, `target_fill = L − mac output latency`) နေရာကနေ ဖတ်တယ်။ Controller က ကျန်တဲ့ clock drift လေးကိုပဲ ညှိတာမို့ speaker က `t + L` မှာ တိတိကျကျထွက်တယ်။ Karaoke Mix မှာ mic ကို `mic_ring` ထဲ timeline အတိုင်း (mic ရဲ့ device clock drift ကို resample လုပ်ပြီး) ရေးတယ်၊ speaker က `M_monitor` (default 64.4 ms) နောက်က ဖတ်တာမို့ mic အသံကို speaker မှာ realtime ကြားရတယ်။ ဖုန်း chunk တွေကို vocal sample ရောက်လာမှ ထုတ်တာမို့ phone lead ~250 ms ငြိမ်နေပြီး Wi-Fi device တွေမှာ မထစ်တော့ဘူး။
4. **Browsers** — chunk တစ်ခုစီမှာ `seq`, `frames`, `playout_ms` header ပါတယ်။ Client က WS ping/pong (NTP-style, min-RTT filter) နဲ့ host clock ↔ `performance.now()` offset ကို ရှာပြီး `getOutputTimestamp()` နဲ့ AudioContext time ကို တွက်တယ်။ AudioWorklet (https/localhost) က `playAt` အချိန်တိတိမှာ ဖွင့်တယ်။ http LAN မှာ worklet မရလို့ 100ms batch တွေကို `AudioBufferSourceNode` နဲ့ ဖွင့်တယ်။
5. **Calibration** — browser ရဲ့ `outputLatency` က Android မှာ မတိကျတတ်လို့ UI ထဲက **Sync offset** slider (±100ms) နဲ့ device တစ်လုံးချင်း ညှိလို့ရတယ်။

## သတိထားရမယ်

- **BlackHole device မပေါ်ရင်** → `sudo killall coreaudiod` ဒါမှမဟုတ် restart။ `--list` နဲ့ စစ်ပါ။
- **Mac က အသံမထွက်ရင်** → System output က BlackHole ဖြစ်နေရမယ်၊ mute မဖြစ်ရ။ Speaker device ကို `--output` နဲ့ သတ်မှတ်နိုင်တယ်။
- **ဖုန်းက page မဖွင့်နိုင်ရင်** → တူညီတဲ့ Wi-Fi လား၊ macOS firewall က incoming connection ခွင့်ပြုထားလား စစ်ပါ။
- **ဖုန်း join လုပ်ပေမဲ့ အသံမထွက်ရင်** → page က hint၊ device media volume၊ `/admin` က `ctx` column ကို စစ်ပါ။ JS အသစ်ရအောင် page ကို reload လုပ်ပါ။
- **ကြာလာရင် Mac နောက်ကျလာရင်** → BlackHole နဲ့ speaker clock ကွဲတာ။ Aggregate Device (BlackHole + speaker) ဒါမှမဟုတ် `soxr` adaptive resampling ကို နောက်အဆင့်မှာ ထည့်ရမယ်။
- **ဖုန်း screen ပိတ်ရင်** → OEM ပေါ်မူတည်ပြီး ရပ်တတ်တယ်။ Tab ကို ဖွင့်ထားပြီး screen on ထားပါ။

## ဖွံ့ဖြိုးရေး / စမ်းသပ်မှု

```bash
.venv/bin/python -m unittest discover -s tests -v
node --check web/app.js && node --check web/worklet.js
```

## လုံခြုံရေး

ဒါက local Wi-Fi အတွက်ပဲ — authentication မရှိပါဘူး။ Port 8080 ကို internet ပေါ် မဖွင့်ပါနဲ့။

## လိုင်စင်

[MIT](LICENSE)
