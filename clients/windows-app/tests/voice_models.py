"""Offline byte progress and verified model reuse, run with the Windows bundled interpreter."""

import hashlib
import io
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
from freefall.audio import speaker_embedding as speaker


def exercise(root):
    events = []
    body = b"test" * 600000

    def download(url, timeout):
        response = io.BytesIO(body)
        response.length = len(body)
        return response

    status = dict(enrolled=False, enabled=False, broken=False, migrated=False)
    with (
        patch.object(bridge, "_voice_profile_status", return_value=status),
        patch.object(speaker, "default_speaker_models_root", return_value=root),
        patch.object(speaker, "firered_dir", return_value=root),
        patch.dict(speaker.MODELS, {speaker.SPEAKER: (hashlib.sha256(body).hexdigest(), "unused")}),
        patch.object(speaker, "urlopen", side_effect=download) as network,
        patch.object(bridge, "emit", side_effect=lambda event, **kw: events.append((event, kw))),
    ):

        def run(action):
            return bridge.run({"op": "voice_profile", "action": action})["modelReady"]

        assert not run("status") and not network.called
        assert run("prepare") and run("status")
        assert [m["received"] for _, m in events] == [1 << 20, 2 << 20, len(body)]
        assert all(e == "voice_model_progress" and m["total"] == len(body) for e, m in events)
        events.clear()
        assert run("prepare")
        bridge._ensure_windows_voice_models()
        assert not events and network.call_count == 1
        speaker.checked(root, speaker.SPEAKER).write_bytes(b"incomplete")
        assert not run("status") and network.call_count == 1
        assert run("prepare") and run("status") and network.call_count == 2
        print("PASS voice model status, byte progress, cache reuse, corrupt file recovery")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        exercise(Path(temp))
