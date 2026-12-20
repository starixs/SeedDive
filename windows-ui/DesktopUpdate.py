"""Windows GUI channel. Only a signed EXE for the requested version is eligible."""

import json
from pathlib import Path
import sys

from freefall import update

FEED = update.Feed.starixs_mirror(update.OFFICIAL_MIRROR_BASE + "/windows")
NAME = "StarDive-windows-x64.exe"
PUBLISHER = "Beijing Starixs Technology Co., Ltd"


def run(current, target=None, directory=None):
    feed = FEED
    try:
        result = update.check(current, "windows-x64", feed=feed)
    except update.UpdateError as exc:
        # Only retry transport failures. Never fall back on a bad signature.
        if not exc.recoverable:
            raise
        feed = update.Feed.starixs_mirror()
        result = update.check(current, "windows-x64", feed=feed)
        if not target and result["status"] == "up_to_date":
            return {"status": "mirror_only"}
    if not target and result["status"] == "up_to_date":
        return {"status": "current"}
    if result["status"] != "available":
        raise update.UpdateError("No verified desktop build")
    asset = result["asset"]
    if asset["name"] != NAME or asset["publisher"] != PUBLISHER:
        raise update.UpdateError("Unexpected installer or publisher")
    version = result["version"]
    if not target:
        return {"status": "available", "version": version}
    if target != version or directory is None:
        raise update.UpdateError("Release changed")
    directory = Path(directory)
    directory.mkdir(exist_ok=False, parents=True)
    saved = update.download(current, directory, "windows-x64", feed=feed, timeout=30)
    if saved["version"] != version or saved["asset"] != asset or Path(saved["path"]) != directory / NAME:
        raise update.UpdateError("Release changed while downloading")
    return {"status": "downloaded", "version": version, "sha256": asset["sha256"]}


if __name__ == "__main__":
    try:
        print(json.dumps(run(*sys.argv[1:])))
    except (update.UpdateError, OSError, ValueError):
        sys.exit(1)
