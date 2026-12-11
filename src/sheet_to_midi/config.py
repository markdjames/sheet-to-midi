"""Settings, read from environment variables so the app can be deployed anywhere."""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    audiveris_bin: str | None
    data_dir: Path

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            audiveris_bin=os.environ.get("AUDIVERIS_BIN") or shutil.which("Audiveris"),
            data_dir=Path(os.environ.get("DATA_DIR", "./data")),
        )
