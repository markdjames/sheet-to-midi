"""Audiveris, run as a separate program (it is AGPL: never import, modify or vendor it)."""

import contextlib
import glob
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from sheet_to_midi.omr.base import ENGINE_ERROR, NO_MUSIC, TIMED_OUT, RecognitionFailed

LOG_NAME = "audiveris.log"
# Audiveris also keeps a log of its own, with every input's path, in the user's cache folder
# ($XDG_CACHE_HOME/AudiverisLtd/audiveris/log). Pointing XDG_CACHE_HOME here keeps it in the
# work directory, so it goes when the job does. On a Mac it goes by $HOME instead (its log is in
# ~/Library/AudiverisLtd, its settings in ~/Library/Application Support), so that is moved too.
CACHE_DIR_NAME = "cache"
LOG_TAIL_LINES = 40
# The Linux launcher's own options set -Xms512m -Xmx8G, and JAVA_TOOL_OPTIONS comes before
# them, so a heap set there loses. _JAVA_OPTIONS comes after them, and wins.
HEAP_OPTIONS_VAR = "_JAVA_OPTIONS"
LAUNCHER_INITIAL_HEAP = 512 * 1024 * 1024
_HEAP_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


class AudiverisEngine:
    """Takes the binary and timeout rather than Settings, so tests can point it at a stand-in.

    `timeout_s` is per page: the run over all pages may take `timeout_s * len(pages)`.
    `max_heap` (such as "1g") caps the Java heap, and `niceness` lowers Audiveris's CPU
    priority with `nice` where there is one; None and 0 leave them as the launcher sets them.
    """

    def __init__(
        self, binary: str, timeout_s: int, *, max_heap: str | None = None, niceness: int = 0
    ) -> None:
        self.binary = binary
        self.timeout_s = timeout_s
        self.max_heap = max_heap
        self.niceness = niceness
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen[bytes]] = set()
        self._stopped = False

    @property
    def running(self) -> bool:
        with self._lock:
            return bool(self._running)

    def stop(self) -> None:
        """Kill any Audiveris that is running and start no more, for an app that is quitting."""
        with self._lock:
            self._stopped = True
            for process in self._running:
                _signal_group(process)

    def command(self, args: list[str]) -> list[str]:
        """The command line that runs Audiveris with `args`, under `nice` if asked and found."""
        nice = shutil.which("nice") if self.niceness else None
        prefix = [nice, "-n", str(self.niceness)] if nice else []
        return [*prefix, self.binary, *args]

    def environment(self, cache_dir: Path | None = None) -> dict[str, str]:
        """This process's environment, with the heap cap added after any Java options in it,
        and Audiveris's cache (where it writes its own log) in `cache_dir` if given."""
        env = dict(os.environ)
        if cache_dir is not None:
            env["XDG_CACHE_HOME"] = str(cache_dir)
            if sys.platform == "darwin":
                env["HOME"] = str(cache_dir)
        if self.max_heap:
            # -Xms too, so an initial heap set elsewhere can't be larger than the cap.
            initial = self.max_heap
            if heap_bytes(self.max_heap) > LAUNCHER_INITIAL_HEAP:
                initial = f"{LAUNCHER_INITIAL_HEAP // 1024**2}m"
            options = [
                env.get(HEAP_OPTIONS_VAR, "").strip(),
                f"-Xms{initial}",
                f"-Xmx{self.max_heap}",
            ]
            env[HEAP_OPTIONS_VAR] = " ".join(option for option in options if option)
        return env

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

        args = ["-batch", "-transcribe", "-export", "-output", str(workdir)]
        log_path = workdir / LOG_NAME
        cache_dir = workdir / CACHE_DIR_NAME
        cache_dir.mkdir(exist_ok=True)
        with log_path.open("wb") as log:
            # A new session, so a timeout can kill the JVM the launcher starts, not just the
            # launcher.
            try:
                with self._lock:
                    if self._stopped:
                        raise RecognitionFailed(ENGINE_ERROR, "The app is quitting.")
                    process = subprocess.Popen(
                        self.command([*args, *map(str, pages)]),
                        env=self.environment(cache_dir),
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                    self._running.add(process)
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
            finally:
                with self._lock:
                    self._running.discard(process)

        if returncode != 0:
            raise RecognitionFailed(ENGINE_ERROR, _tail(log_path))
        outputs = [path for stem in stems for path in _outputs_for(workdir, stem)]
        if not outputs:
            raise RecognitionFailed(NO_MUSIC, _tail(log_path))
        return outputs


def heap_bytes(size: str) -> int:
    """A Java heap size such as "768m" in bytes."""
    match = re.fullmatch(r"([0-9]+)([kKmMgG]?)", size)
    if match is None:
        raise ValueError(f"{size!r} isn't a heap size such as 1g or 768m.")
    return int(match[1]) * _HEAP_UNITS[match[2].lower()]


def _outputs_for(workdir: Path, stem: str) -> list[Path]:
    """A page's MusicXML: `<stem>.mxl`, or `<stem>.mvt<N>.mxl` when it holds several movements."""
    single = workdir / f"{stem}.mxl"
    movements: list[tuple[int, Path]] = []
    for path in workdir.glob(f"{glob.escape(stem)}.mvt*.mxl"):
        match = re.fullmatch(r"\.mvt(\d+)\.mxl", path.name[len(stem) :])
        if match:
            movements.append((int(match[1]), path))
    return ([single] if single.is_file() else []) + [path for _, path in sorted(movements)]


def _signal_group(process: subprocess.Popen[bytes]) -> None:
    # A Mac answers EPERM, not ESRCH, for a group whose processes have all just exited.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    _signal_group(process)
    process.wait()


def _tail(log_path: Path) -> str:
    try:
        lines = log_path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-LOG_TAIL_LINES:])
