# Contributing to Music Party

Thanks for wanting to help! This project is small on purpose: one Python process,
a vanilla JS frontend and no build step.

## Getting set up

```bash
git clone https://github.com/kowinhtike/music-party.git
cd music-party
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

- **No BlackHole?** Run `.venv/bin/python -m music_party --source tone --delay-ms 400`
  (built-in 440 Hz test tone) and open `http://127.0.0.1:8080/`.
- **No Mac?** The web/server parts run anywhere Python runs; only audio device
  discovery (`music_party/devices.py`) and the capture/output streams need macOS + BlackHole.

## Before you open a PR

```bash
.venv/bin/python -m unittest discover -s tests -v   # unit tests (stdlib only)
node --check web/app.js && node --check web/worklet.js
```

Then run the server and check `http://127.0.0.1:8080/api/status` — `underruns` should stay 0.
If you touched the browser client, also load the phone page over your LAN IP
(`buffers` mode) and via `http://127.0.0.1:8080/` (`worklet` mode) — both must play.

## Where to look first

Read [`AGENTS.md`](AGENTS.md). It documents the timing model, the `/ws` wire protocol,
the HTTP API, the volume model, the Gradio pitfalls and known bugs that must not come back.

## Coding conventions

- Python 3.11+, type hints on public functions, `from __future__ import annotations`.
- Comments and identifiers in English. User-facing text: English on the web page/panel,
  Burmese or English in `README.my.md`.
- No new runtime dependencies unless really needed — stdlib and the packages in
  `requirements.txt` go a long way.
- Keep `web/` build-free: plain HTML/CSS/JS, no bundler.

## Changing the phone client or telemetry

1. Bump `ver` in `sendStats()` in `web/app.js` **and** the `?v=N` query in `web/index.html`.
2. If you add a telemetry field, update all four places: `app.js sendStats()` →
   `server.py` stats dict → `Hub.client_rows()` → the Phones table in `admin_ui.py`.
3. Never add time-based early flushes in `queueBuffer()` — see AGENTS.md §8 for why.

## Commit messages & PRs

- Short imperative subject (`Fix click at batch boundary`), body explains *why* if not obvious.
- One logical change per PR; mention how you tested (unit tests, tone source, real phone, ...).
- By contributing you agree that your work is licensed under the MIT License.
