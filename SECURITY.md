# Security Policy

## Design scope

Music Party is a **local-network** tool. It intentionally has:

- no authentication or user accounts,
- no transport encryption (plain HTTP/WebSocket on the LAN),
- a control API (`/api/status`, `/api/volume`) and a control panel (`/admin`) reachable by
  anyone who can reach port 8080.

Run it only on a trusted Wi-Fi network and **do not expose port 8080 to the internet**
(no port-forwarding, no public tunnels). If you need access from untrusted networks, put it
behind a reverse proxy with TLS and authentication — and note that phones then get the
`AudioWorklet` playback path instead of the buffered fallback.

Runtime state (`data/volumes.json`) stores per-device volume trims keyed by LAN IP address and
is git-ignored.

## Reporting a vulnerability

Please do not open a public issue for security problems. Report privately to the maintainers
(for example via GitHub's "Report a vulnerability" / Security Advisory feature on the repository)
with steps to reproduce and the affected version/commit. We aim to respond within a few days.
