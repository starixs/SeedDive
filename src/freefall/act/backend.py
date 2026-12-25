"""Choose the OS input backend: recording backend captures events offline, live posts them."""

from __future__ import annotations

import sys

from .quartz import RecordingBackend


def live_backend():
    if sys.platform == "win32":
        from .windows import WindowsBackend

        return WindowsBackend()
    from .quartz import QuartzBackend

    return QuartzBackend()


def make_input_backend(live: bool = True):
    return live_backend() if live else RecordingBackend()
