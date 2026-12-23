"""Stamp only the staged Python package, before byte compilation and signing."""

import os
import sys
from pathlib import Path


def main(package: Path) -> None:
    edition = os.environ.pop("STARDIVE_EDITION", "") or "opensource"
    if edition not in {"opensource", "official"}:
        raise SystemExit("STARDIVE_EDITION must be opensource or official")
    package = package.resolve(strict=True)
    if package.name != "freefall" or package.parent.name != "site-packages":
        raise SystemExit("Expected a staged site-packages/freefall directory")
    # The Windows installer replaces only files listed in the new payload.
    # Both editions must own this path when installed over one another.
    with (package / "build-edition.txt").open("x", encoding="ascii") as out:
        out.write(edition + "\n")

    # Check the installed package with no build-time setting in the environment.
    from freefall import raixis_auth

    official = edition == "official"
    if Path(raixis_auth.__file__).resolve().parent != package or raixis_auth.is_official_build() != official:
        raise SystemExit("The bundled interpreter loaded the wrong package or edition")
    print(f"Bundled brain edition: {edition}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
