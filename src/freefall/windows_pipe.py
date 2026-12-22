"""Newline frames from one Windows anonymous pipe with one consumer."""

import os
import sys
import time


def lines(stream, initial=b"", *, limit=131072):
    """Keep idle reads out of the CRT while other threads load native DLLs.

    The first request may already have pulled bytes into the Python buffer.
    Pass those as initial and then use the file descriptor without read-ahead.
    """
    if sys.platform != "win32" or not hasattr(stream, "fileno"):
        yield from stream
        return

    import ctypes
    import msvcrt
    from ctypes import wintypes

    try:
        fd = stream.fileno()
    except OSError:  # in-memory test stream
        yield from stream
        return
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    peek = ctypes.WinDLL("kernel32").PeekNamedPipe
    available = wintypes.DWORD()
    pending = bytearray(initial)
    while True:
        while (end := pending.find(b"\n")) >= 0:
            if end > limit:
                return
            yield bytes(pending[:end])
            del pending[: end + 1]
        if len(pending) > limit or not peek(handle, None, 0, None, ctypes.byref(available), None):
            return
        if not available.value:
            time.sleep(0.01)
            continue
        try:
            data = os.read(fd, min(16384, available.value))
        except OSError:
            return
        if not data:
            return
        pending.extend(data)
