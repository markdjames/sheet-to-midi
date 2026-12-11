"""Optical music recognition: page images in, MusicXML out."""

from sheet_to_midi.config import OMR_ENGINES, Settings
from sheet_to_midi.omr.audiveris import AudiverisEngine
from sheet_to_midi.omr.base import OmrEngine, RecognitionFailed
from sheet_to_midi.omr.fake import FakeEngine

__all__ = [
    "AudiverisEngine",
    "FakeEngine",
    "OmrEngine",
    "RecognitionFailed",
    "make_engine",
]


def make_engine(settings: Settings) -> OmrEngine:
    """The engine `settings.omr_engine` names (env OMR_ENGINE)."""
    if settings.omr_engine == "audiveris":
        if not settings.audiveris_bin:
            raise ValueError("Audiveris isn't installed: set AUDIVERIS_BIN or put it on PATH.")
        return AudiverisEngine(
            settings.audiveris_bin,
            settings.omr_timeout_s,
            max_heap=settings.audiveris_max_heap,
            niceness=settings.audiveris_niceness,
        )
    raise ValueError(
        f"OMR_ENGINE is {settings.omr_engine!r}; it must be one of: {', '.join(OMR_ENGINES)}."
    )
