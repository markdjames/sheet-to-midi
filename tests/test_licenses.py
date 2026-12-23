import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

spec = importlib.util.spec_from_file_location(
    "collect_licenses", ROOT / "desktop/collect_licenses.py"
)
collect_licenses = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collect_licenses)


def test_collects_a_licence_for_every_package_the_server_needs(tmp_path):
    collect_licenses.collect(tmp_path, roots=["sheet-to-midi"])
    folders = {folder.name.rsplit("-", 1)[0] for folder in tmp_path.iterdir()}
    assert {"music21", "fastapi", "pillow", "pypdfium2", "starlette", "numpy"} <= folders
    assert (tmp_path / "python/cpython.txt").exists()
    assert all(any(f.is_file() for f in folder.rglob("*")) for folder in tmp_path.iterdir())


def test_a_package_without_a_licence_file_stops_the_build(tmp_path, monkeypatch):
    monkeypatch.setattr(collect_licenses, "license_files", lambda package: [])
    with pytest.raises(SystemExit, match="fastapi"):
        collect_licenses.collect(tmp_path, roots=["fastapi"])


def test_the_texts_for_packages_without_one_exist():
    for name in collect_licenses.MISSING.values():
        assert (ROOT / "desktop/licenses" / name).read_text().strip()
