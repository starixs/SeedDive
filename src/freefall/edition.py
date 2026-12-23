"""Release packaging adds the marker to the staged service, never the source tree."""

import os
from pathlib import Path

try:
    _EDITION = Path(__file__).with_name("build-edition.txt").read_text(encoding="ascii").strip()
except FileNotFoundError:
    _EDITION = "opensource"


def is_official_build() -> bool:
    """An official client may tighten a source service, never the reverse."""
    return _EDITION != "opensource" or os.environ.get("STARDIVE_EDITION", "").strip().lower() == "official"
