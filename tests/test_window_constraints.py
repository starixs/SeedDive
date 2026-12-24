import json
from pathlib import Path


def test_window_constraints_have_a_negotiated_schema():
    spec = json.loads(Path("protocol/freefall-protocol.v1.json").read_text(encoding="utf-8"))
    assert "ax.directory.window" in spec["x-capabilities"]
    assert '"directory_side"' in json.dumps(spec)
