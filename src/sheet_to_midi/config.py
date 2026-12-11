"""Settings, read from environment variables so the app can be deployed anywhere."""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_UPLOAD_MB = 20
DEFAULT_MAX_PAGES = 20
OMR_ENGINES = ("audiveris",)
DEFAULT_OMR_ENGINE = "audiveris"
DEFAULT_OMR_TIMEOUT_S = 300
DEFAULT_MAX_CONCURRENT_JOBS = 1


@dataclass(frozen=True)
class Settings:
    audiveris_bin: str | None
    data_dir: Path
    max_upload_mb: int = DEFAULT_MAX_UPLOAD_MB
    max_pages: int = DEFAULT_MAX_PAGES
    omr_engine: str = DEFAULT_OMR_ENGINE
    omr_timeout_s: int = DEFAULT_OMR_TIMEOUT_S
    max_concurrent_jobs: int = DEFAULT_MAX_CONCURRENT_JOBS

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
