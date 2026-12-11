"""Audiveris, run as a separate program (it is AGPL: never import, modify or vendor it)."""

import contextlib
import glob
import os
import re
import signal
import subprocess
from pathlib import Path

from sheet_to_midi.omr.base import ENGINE_ERROR, NO_MUSIC, TIMED_OUT, RecognitionFailed

LOG_NAME = "audiveris.log"
LOG_TAIL_LINES = 40


class AudiverisEngine:
    """Takes the binary and timeout rather than Settings, so tests can point it at a stand-in.

    `timeout_s` is per page: the run over all pages may take `timeout_s * len(pages)`.
    """

    def __init__(self, binary: str, timeout_s: int) -> None:
        self.binary = binary
        self.timeout_s = timeout_s

    def recognise(self, pages: list[Path], workdir: Path) -> list[Path]:
        if not pages:
            raise ValueError("No pages to recognise.")
        # Absolute paths, so no argument can start with "-" and be read as an option.
        pages = [page.resolve() for page in pages]
        stems = [page.stem for page in pages]
        if len(set(stems)) != len(stems):
            raise ValueError(
                "Page file names must be unique: Audiveris names its output after them."
            )
        workdir = workdir.resolve()
        workdir.mkdir(parents=True, exist_ok=True)
        for stem in stems:
            for stale in _outputs_for(workdir, stem):
                stale.unlink()

        args = [self.binary, "-batch", "-transcribe", "-export", "-output", str(workdir)]
        log_path = workdir / LOG_NAME
        with log_path.open("wb") as log:
            # A new session, so a timeout can kill the JVM the launcher starts, not just the
            # launcher.
            try:
                process = subprocess.Popen(
                    [*args, *map(str, pages)],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as e:
                raise RecognitionFailed(ENGINE_ERROR, f"Couldn't start {self.binary}: {e}") from e
            try:
                returncode = process.wait(timeout=self.timeout_s * len(pages))
            except subprocess.TimeoutExpired:
                _kill_group(process)
                raise RecognitionFailed(TIMED_OUT, _tail(log_path)) from None
            except BaseException:
                _kill_group(process)
                raise

        if returncode != 0:
            raise RecognitionFailed(ENGINE_ERROR, _tail(log_path))
        outputs = [path for stem in stems for path in _outputs_for(workdir, stem)]
        if not outputs:
            raise RecognitionFailed(NO_MUSIC, _tail(log_path))
        return outputs


def _outputs_for(workdir: Path, stem: str) -> list[Path]:
    """A page's MusicXML: `<stem>.mxl`, or `<stem>.mvt<N>.mxl` when it holds several movements."""
    single = workdir / f"{stem}.mxl"
    movements: list[tuple[int, Path]] = []
    for path in workdir.glob(f"{glob.escape(stem)}.mvt*.mxl"):
        match = re.fullmatch(r"\.mvt(\d+)\.mxl", path.name[len(stem) :])
        if match:
            movements.append((int(match[1]), path))
    return ([single] if single.is_file() else []) + [path for _, path in sorted(movements)]


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _tail(log_path: Path) -> str:
    try:
        lines = log_path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-LOG_TAIL_LINES:])
