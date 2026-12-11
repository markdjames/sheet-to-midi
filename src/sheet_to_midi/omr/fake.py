"""A stand-in engine for tests: no Audiveris, the same contract."""

import shutil
from pathlib import Path

from sheet_to_midi.omr.base import NO_MUSIC, RecognitionFailed


class FakeEngine:
    """Answers every page with a copy of one MusicXML file, named as Audiveris would name it.

    With `source=None` it finds no music, as Audiveris does on blank pages.
    """

    def __init__(self, source: Path | None) -> None:
        self.source = source
        self.calls: list[list[Path]] = []

    def recognise(self, pages: list[Path], workdir: Path) -> list[Path]:
        if not pages:
            raise ValueError("No pages to recognise.")
        self.calls.append(list(pages))
        if self.source is None:
            raise RecognitionFailed(NO_MUSIC)
        workdir.mkdir(parents=True, exist_ok=True)
        outputs = []
        for page in pages:
            output = workdir / f"{page.stem}{self.source.suffix}"
            shutil.copyfile(self.source, output)
            outputs.append(output)
        return outputs
