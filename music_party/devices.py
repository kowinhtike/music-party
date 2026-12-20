"""CoreAudio device discovery helpers."""

from __future__ import annotations

import sounddevice as sd

_VIRTUAL_HINTS = ("blackhole", "iriun", "loopback", "soundflower")


def _is_virtual(name: str) -> bool:
    n = name.lower()
    return any(h in n for h in _VIRTUAL_HINTS)


def print_devices() -> None:
    default_in, default_out = sd.default.device
    print(f"{'idx':>3}  {'name':<32} {'in':>3} {'out':>3} {'rate':>7}  flags")
    print("-" * 78)
    for i, d in enumerate(sd.query_devices()):
        flags = []
        if i == default_in:
            flags.append("default-in")
        if i == default_out:
            flags.append("default-out")
        if _is_virtual(d["name"]):
            flags.append("virtual")
        print(
            f"{i:>3}  {d['name'][:32]:<32} {d['max_input_channels']:>3} "
            f"{d['max_output_channels']:>3} {int(d['default_samplerate']):>7}  {', '.join(flags)}"
        )


def input_names() -> list[str]:
    # Mono devices (e.g. the built-in mic or an external USB microphone) are
    # valid inputs: AudioEngine opens them with 1 channel and duplicates to stereo.
    return [d["name"] for d in sd.query_devices() if d["max_input_channels"] >= 1]


def output_names() -> list[str]:
    return [d["name"] for d in sd.query_devices() if d["max_output_channels"] >= 2]


def find_input(name_substr: str) -> int:
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] >= 1 and name_substr.lower() in d["name"].lower():
            return i
    raise LookupError(
        f"no input device matching {name_substr!r}. "
        "Is BlackHole installed and loaded? Try: sudo killall coreaudiod"
    )


def find_output(name_substr: str | None) -> int:
    devs = sd.query_devices()
    if name_substr:
        for i, d in enumerate(devs):
            if d["max_output_channels"] >= 2 and name_substr.lower() in d["name"].lower():
                return i
        raise LookupError(f"no output device matching {name_substr!r}")

    fallback: int | None = None
    for i, d in enumerate(devs):
        if d["max_output_channels"] < 2 or _is_virtual(d["name"]):
            continue
        if "speaker" in d["name"].lower():
            return i
        if fallback is None:
            fallback = i
    if fallback is None:
        raise LookupError("no physical output device found; pass --output NAME")
    return fallback
