"""Run the window check offline. No window server, desktop, or Swift tools needed."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

check = pytest.importorskip("app.scripts.check_window")


@pytest.mark.parametrize(
    "window_id, pixels, failure",
    [
        (b"0", None, "invalid_window_id"),
        (b"1 -R 0,0,10,10", None, "invalid_window_id"),
        (b"4294967296", None, "invalid_window_id"),
        (b"42", [(255, 0, 0, 0), (0, 0, 0, 0)], "blank_png"),
        (b"42", [(10, 10, 10, 255)] * 2, "blank_png"),
        (b"42", [(0, 0, 0, 255), (255, 255, 255, 255)], None),
    ],
)
def test_only_the_ready_sample_window_can_produce_a_report(tmp_path, monkeypatch, capsys, window_id, pixels, failure):
    binary = tmp_path / "FreefallApp"
    binary.write_bytes(b"fixture")
    proc = Mock()
    proc.poll.return_value = None
    captures = []

    def launch(cmd, env, **kwargs):
        assert cmd[:5] == [binary, "--shot", "island", "--theme", "light"]
        frame = Path(cmd[-1])
        assert frame.parent == Path(env["HOME"]) == Path(env["CFFIXED_USER_HOME"])
        frame.write_bytes(window_id)
        return proc

    def run(cmd, **kwargs):
        if cmd[0] == "swift":
            return
        captures.append(cmd[:-1])
        image = Image.new("RGBA", (2, 1))
        image.putdata(pixels)
        image.save(cmd[-1])

    monkeypatch.setattr(check, "ROOT", tmp_path)
    monkeypatch.setattr(check, "BINARY", binary)
    monkeypatch.setattr(check, "git", lambda *args: "fixture")
    monkeypatch.setattr(check, "sp", Mock(Popen=launch, run=run, CalledProcessError=check.sp.CalledProcessError))
    assert check.main([]) == int(failure is not None)
    path = tmp_path / capsys.readouterr().out.strip()
    report = json.loads(path.read_text())
    assert captures == ([] if pixels is None else [["/usr/sbin/screencapture", "-x", "-o", "-l", "42"]])
    proc.kill.assert_called_once()
    proc.wait.assert_called_once()
    if failure:
        assert report["result"] == "failed" and report["error"] == failure
        assert report["screenshot"] is None and not list(path.parent.glob("*.png"))
    else:
        assert report["result"] == "ok" and (path.parent / report["screenshot"]).is_file()
        assert (report["width"], report["height"]) == (2, 1)
