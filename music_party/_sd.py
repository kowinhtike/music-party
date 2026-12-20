"""Lazy ``sounddevice`` proxy.

``import sounddevice`` initialises PortAudio immediately, which raises
``PortAudioError`` on a machine with no audio backend (a headless CI runner has
no PulseAudio server). The pure timing helpers and the unit tests never touch
real hardware, so PortAudio is only imported on the first attribute access.
"""

from __future__ import annotations

from typing import Any


class _LazySoundDevice:
    _module: Any = None

    def __getattr__(self, name: str) -> Any:
        module = _LazySoundDevice._module
        if module is None:
            import sounddevice as module  # first real use: initialises PortAudio
            _LazySoundDevice._module = module
        return getattr(module, name)


sd = _LazySoundDevice()
