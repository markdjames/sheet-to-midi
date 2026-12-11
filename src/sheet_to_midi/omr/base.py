"""The contract every optical music recognition engine meets."""

from pathlib import Path
from typing import Protocol

NO_MUSIC = "No music was found in this file. Try a clearer scan of a printed score."
ENGINE_ERROR = "Music recognition failed on this file. Try a clearer scan, or another file."
TIMED_OUT = "Music recognition took too long on this file. Try fewer pages."


class RecognitionFailed(RuntimeError):
    """Recognition failed: no music, an engine error or a timeout.

    `str()` is safe to show the user; `log_tail` is for debugging and is not.
    """

    def __init__(self, message: str, log_tail: str = "") -> None:
        super().__init__(message)
        self.log_tail = log_tail


class OmrEngine(Protocol):
    def recognise(self, pages: list[Path], workdir: Path) -> list[Path]:
        """Recognise page images, in order, and return MusicXML files written into workdir.

        Engines recognise each page as its own score, so the result has one file per page that
        held music (more if a page holds several movements), in page order. Merging them into
        one piece is the MIDI step's job. Pages with no music are skipped; if no page has any,
        this raises RecognitionFailed.
        """
        ...
