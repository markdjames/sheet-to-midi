import os
import shutil

import pytest


def audiveris_bin() -> str | None:
    return os.environ.get("AUDIVERIS_BIN") or shutil.which("Audiveris")


def pytest_collection_modifyitems(config, items):
    if audiveris_bin():
        return
    skip = pytest.mark.skip(reason="Audiveris not installed; run scripts/install-audiveris.sh")
    for item in items:
        if "audiveris" in item.keywords:
            item.add_marker(skip)
