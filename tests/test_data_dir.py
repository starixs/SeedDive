"""~/.stardive holds the brain's control socket, so it must stay private (0700)."""

import ntpath
import os
import sys

import pytest

from freefall.server import socket_path
from freefall.tasks import TaskStore


def mode(path):
    return path.stat().st_mode & 0o777


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return tmp_path


def test_task_store_creates_a_private_data_dir(home):
    TaskStore(home / ".stardive" / "tasks.sqlite").close()
    assert mode(home / ".stardive") == 0o700


def test_cli_then_brain_works_on_a_fresh_home(home):
    # Check Windows home resolution even on POSIX runners.
    assert ntpath.expanduser("~") == str(home)
    TaskStore(home / ".stardive" / "tasks.sqlite").close()
    endpoint = "control-8765.json" if sys.platform == "win32" else "control-8765.sock"
    path = socket_path(8765)
    expected = home / ".stardive" / endpoint
    if sys.platform == "win32" or len(os.fsencode(expected)) <= 103:
        assert path == expected
    else:
        assert path.name == endpoint and len(os.fsencode(path)) <= 103
        assert mode(path.parent) == 0o700
        path.parent.rmdir()


def test_brain_tightens_a_dir_others_could_only_read(home):
    (home / ".stardive").mkdir(mode=0o755)
    (home / ".stardive").chmod(0o755)
    socket_path(8765)
    assert mode(home / ".stardive") == 0o700


@pytest.mark.parametrize("unsafe", [0o775, 0o777, 0o757])
def test_brain_still_refuses_a_dir_others_could_write(home, unsafe):
    (home / ".stardive").mkdir()
    (home / ".stardive").chmod(unsafe)
    with pytest.raises(PermissionError):
        socket_path(8765)
    assert mode(home / ".stardive") == unsafe


@pytest.mark.skipif(sys.platform == "win32", reason="Windows uses a protected endpoint file")
def test_long_multibyte_homes_use_distinct_private_unix_sockets(home, monkeypatch):
    import socket
    from freefall import mcp

    paths = []
    try:
        for suffix in ("one", "two"):
            folder = home / ("资料" * 25 + suffix)
            folder.mkdir()
            monkeypatch.setenv("HOME", str(folder))
            path = socket_path(9876)
            paths.append(path)
            assert path == mcp.socket_path(9876)
            assert len(os.fsencode(path)) <= 103 and mode(path.parent) == 0o700
            assert not path.parent.is_symlink()
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(path))
            path.unlink()
        assert paths[0].parent != paths[1].parent
        paths[0].parent.rmdir()
        paths[0].parent.symlink_to(paths[1].parent, target_is_directory=True)
        monkeypatch.setenv("HOME", str(home / ("资料" * 25 + "one")))
        with pytest.raises(PermissionError):
            socket_path(9876)
    finally:
        for path in paths:
            if path.parent.is_symlink():
                path.parent.unlink()
            elif path.parent.exists():
                path.unlink(missing_ok=True)
                path.parent.rmdir()
