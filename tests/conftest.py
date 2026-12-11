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


@pytest.fixture(autouse=True)
def _restore_pillow_pixel_limit():
    """The app sets Pillow's global pixel limit from its settings; put it back after a test
    that used a small one, so later tests can open ordinary images."""
    from PIL import Image

    before = Image.MAX_IMAGE_PIXELS
    yield
    Image.MAX_IMAGE_PIXELS = before
