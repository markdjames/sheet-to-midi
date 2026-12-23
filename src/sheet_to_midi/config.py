"""Settings, read from environment variables so the app can be deployed anywhere."""

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_UPLOAD_MB = 20
DEFAULT_MAX_PAGES = 20
OMR_ENGINES = ("audiveris",)
DEFAULT_OMR_ENGINE = "audiveris"
DEFAULT_OMR_TIMEOUT_S = 300
DEFAULT_MAX_CONCURRENT_JOBS = 1
DEFAULT_MAX_QUEUED_JOBS = 10
DEFAULT_RATE_LIMIT_PER_HOUR = 10
# A3 at 300 DPI is about 35 million pixels.
DEFAULT_MAX_IMAGE_PIXELS = 60_000_000
# A PDF page with a side longer than this is refused. A0's long side is 46.8 inches.
DEFAULT_MAX_PAGE_INCHES = 50
DEFAULT_AUDIVERIS_MAX_HEAP = "1g"
DEFAULT_AUDIVERIS_NICENESS = 10
DEFAULT_RETENTION_MINUTES = 60
# A Java heap size as -Xmx takes it: a number with an optional k, m or g.
HEAP_SIZE = re.compile(r"[1-9][0-9]{0,8}[kKmMgG]?")
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


@dataclass(frozen=True)
class Settings:
    audiveris_bin: str | None
    data_dir: Path
    max_upload_mb: int = DEFAULT_MAX_UPLOAD_MB
    max_pages: int = DEFAULT_MAX_PAGES
    omr_engine: str = DEFAULT_OMR_ENGINE
    omr_timeout_s: int = DEFAULT_OMR_TIMEOUT_S
    max_concurrent_jobs: int = DEFAULT_MAX_CONCURRENT_JOBS
    max_queued_jobs: int = DEFAULT_MAX_QUEUED_JOBS
    rate_limit_per_hour: int = DEFAULT_RATE_LIMIT_PER_HOUR
    # Take the client's address from X-Forwarded-For, which only a proxy in front may set.
    trust_proxy: bool = False
    max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS
    max_page_inches: int = DEFAULT_MAX_PAGE_INCHES
    audiveris_max_heap: str = DEFAULT_AUDIVERIS_MAX_HEAP
    # Added to Audiveris's CPU niceness, so requests stay responsive; 0 leaves it as is.
    audiveris_niceness: int = DEFAULT_AUDIVERIS_NICENESS
    # How long a job's files are kept once it has finished; then they are deleted.
    retention_minutes: int = DEFAULT_RETENTION_MINUTES
    # Set by desktop.py, not the environment: the page then says the files stay on this computer.
    desktop: bool = False

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            audiveris_bin=os.environ.get("AUDIVERIS_BIN") or shutil.which("Audiveris"),
            data_dir=Path(os.environ.get("DATA_DIR", "./data")),
            max_upload_mb=_positive_int("MAX_UPLOAD_MB", DEFAULT_MAX_UPLOAD_MB),
            max_pages=_positive_int("MAX_PAGES", DEFAULT_MAX_PAGES),
            omr_engine=_omr_engine(),
            omr_timeout_s=_positive_int("OMR_TIMEOUT_S", DEFAULT_OMR_TIMEOUT_S),
            max_concurrent_jobs=_positive_int("MAX_CONCURRENT_JOBS", DEFAULT_MAX_CONCURRENT_JOBS),
            max_queued_jobs=_positive_int("MAX_QUEUED_JOBS", DEFAULT_MAX_QUEUED_JOBS),
            rate_limit_per_hour=_positive_int("RATE_LIMIT_PER_HOUR", DEFAULT_RATE_LIMIT_PER_HOUR),
            trust_proxy=_bool("TRUST_PROXY", False),
            max_image_pixels=_positive_int("MAX_IMAGE_PIXELS", DEFAULT_MAX_IMAGE_PIXELS),
            max_page_inches=_positive_int("MAX_PAGE_INCHES", DEFAULT_MAX_PAGE_INCHES),
            audiveris_max_heap=_heap_size(),
            audiveris_niceness=_niceness(),
            retention_minutes=_positive_int("RETENTION_MINUTES", DEFAULT_RETENTION_MINUTES),
        )


def _omr_engine() -> str:
    name = (os.environ.get("OMR_ENGINE") or DEFAULT_OMR_ENGINE).strip().lower()
    if name not in OMR_ENGINES:
        raise ValueError(f"OMR_ENGINE is {name!r}; it must be one of: {', '.join(OMR_ENGINES)}")
    return name


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number, not {raw!r}") from None
    if value < 1:
        raise ValueError(f"{name} must be at least 1, not {value}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw == "":
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name} must be true or false, not {raw!r}")


def _heap_size() -> str:
    raw = (os.environ.get("AUDIVERIS_MAX_HEAP") or "").strip()
    if raw == "":
        return DEFAULT_AUDIVERIS_MAX_HEAP
    if not HEAP_SIZE.fullmatch(raw):
        raise ValueError(f"AUDIVERIS_MAX_HEAP must be a size such as 1g or 768m, not {raw!r}")
    return raw


def _niceness() -> int:
    raw = os.environ.get("AUDIVERIS_NICENESS")
    if raw is None or raw.strip() == "":
        return DEFAULT_AUDIVERIS_NICENESS
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"AUDIVERIS_NICENESS must be a whole number, not {raw!r}") from None
    if not 0 <= value <= 19:
        raise ValueError(f"AUDIVERIS_NICENESS must be from 0 to 19, not {value}")
    return value
