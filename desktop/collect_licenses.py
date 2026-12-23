"""Copies the licence of every Python package in the Mac app, and of Python itself, into a folder.

    python desktop/collect_licenses.py <folder>

Run in the environment the app is built from. It fails if a package has no licence file: add the
text from the package's own repository to desktop/licenses/ and name it in MISSING.
"""

import shutil
import sys
from importlib.metadata import Distribution, PackageNotFoundError, distribution
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

HERE = Path(__file__).resolve().parent
OWN_NAME = "sheet-to-midi"
# PyInstaller's launcher and the setuptools modules it picks up are in the app too.
ROOTS = (f"{OWN_NAME}[desktop]", "pyinstaller", "setuptools")
# Packages published without their licence file.
MISSING = {
    "proxy-tools": "proxy_tools.txt",
    "pyobjc-core": "pyobjc.txt",
    "pyobjc-framework-security": "pyobjc.txt",
    "pyobjc-framework-uniformtypeidentifiers": "pyobjc.txt",
}


def packages(roots=ROOTS) -> dict[str, Distribution]:
    """The installed packages that `roots` need, themselves included, by normalised name."""
    found: dict[str, Distribution] = {}
    seen: set[tuple[str, str]] = set()
    waiting = [Requirement(root) for root in roots]
    while waiting:
        requirement = waiting.pop()
        name = canonicalize_name(requirement.name)
        for extra in ("", *requirement.extras):
            if (name, extra) in seen:
                continue
            seen.add((name, extra))
            try:
                found[name] = distribution(name)
            except PackageNotFoundError:
                raise SystemExit(f"{name} is needed by the app but isn't installed.") from None
            for needed in map(Requirement, found[name].requires or []):
                if needed.marker is None or needed.marker.evaluate({"extra": extra}):
                    waiting.append(needed)
    return found


def license_files(package: Distribution) -> list[tuple[Path, Path]]:
    """Each licence file of `package`, with its path inside the package's metadata folder."""
    files = []
    for file in package.files or []:
        if not file.parts[0].endswith(".dist-info"):
            continue
        inside = Path(*file.parts[1:])
        named = inside.name.lower().startswith(("licen", "copying", "notice", "authors"))
        if named or inside.parts[0] == "licenses":
            files.append((Path(package.locate_file(file)), inside))
    return files


def collect(target: Path, roots=ROOTS) -> None:
    without = []
    for name, package in sorted(packages(roots).items()):
        if name == OWN_NAME:
            continue
        folder = target / f"{name}-{package.version}"
        files = license_files(package)
        if not files and name in MISSING:
            files = [(HERE / "licenses" / MISSING[name], Path("LICENSE.txt"))]
        if not files:
            without.append(name)
        for source, inside in files:
            destination = folder / inside
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
    if without:
        raise SystemExit(f"No licence file for: {', '.join(without)}. See {Path(__file__).name}.")
    shutil.copytree(HERE / "licenses" / "python", target / "python", dirs_exist_ok=True)


if __name__ == "__main__":
    collect(Path(sys.argv[1]))
