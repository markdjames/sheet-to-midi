"""The Docker image's essentials, checked without Docker: CI doesn't build the image."""

import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"


def dockerfile() -> str:
    # Continuation lines joined, so an instruction can be matched whole.
    return re.sub(r"\\\n", " ", DOCKERFILE.read_text())


def stages() -> list[str]:
    return re.split(r"^FROM ", dockerfile(), flags=re.MULTILINE)[1:]


def ignored(path: str) -> bool:
    """Whether Docker leaves `path` out of the build context: the last pattern matching the
    path, or a directory above it, decides."""
    result = False
    parts = path.split("/")
    candidates = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    for line in DOCKERIGNORE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        pattern = line.lstrip("!").rstrip("/")
        patterns = [pattern, pattern[3:]] if pattern.startswith("**/") else [pattern]
        if any(fnmatchcase(c, p) for c in candidates for p in patterns):
            result = not negate
    return result


def test_both_files_exist():
    assert DOCKERFILE.is_file()
    assert DOCKERIGNORE.is_file()


def test_every_stage_is_ubuntu_24_04():
    assert stages()
    for stage in stages():
        assert re.match(r"(--platform=\S+ )?ubuntu:24\.04\b", stage), stage.splitlines()[0]


def test_build_refuses_any_architecture_but_amd64():
    text = dockerfile()
    assert re.search(r'if \[ "\$TARGETARCH" != "amd64" \]; then .*exit 1', text)


def test_audiveris_comes_from_the_pinned_install_script():
    text = dockerfile()
    assert "scripts/install-audiveris.sh" in text
    assert re.search(r"^ENV .*AUDIVERIS_BIN=\S+", text, flags=re.MULTILINE)


def test_the_app_is_installed_from_the_lockfile_without_dev_dependencies():
    assert re.search(r"uv sync --locked --no-dev", dockerfile())


def test_runtime_has_fonts_for_audiveris_and_no_build_tools():
    runtime = stages()[-1]
    installs = " ".join(re.findall(r"apt-get install ([^&]*)", runtime))
    assert "fontconfig" in installs
    assert "fonts-dejavu-core" in installs
    # Not the tesseract program, nor Ubuntu's LSTM-only data: Audiveris needs neither.
    for tool in ("curl", "build-essential", "gcc", "uv", "tesseract-ocr"):
        assert not re.search(rf"\b{tool}\b", installs), tool
    assert "--from=build /opt/audiveris" in runtime


def test_runtime_has_ocr_language_data_where_tessdata_prefix_points():
    # Audiveris logs "No installed OCR languages" and reads no text without it. It takes
    # TESSDATA_PREFIX as the folder holding the .traineddata files, not its parent.
    build = next(stage for stage in stages() if re.match(r"\S+ AS build\b", stage))
    runtime = stages()[-1]
    assert re.search(r"install-ocr-data\.sh /opt/tessdata\b", build)
    assert "--from=build /opt/tessdata /opt/tessdata" in runtime
    assert re.search(r"^ENV .*TESSDATA_PREFIX=/opt/tessdata(\s|$)", runtime, flags=re.MULTILINE)


def test_ocr_data_is_pinned_by_checksum():
    script = (ROOT / "scripts/install-ocr-data.sh").read_text()
    assert re.search(r'^TAG="[\w.]+"$', script, flags=re.MULTILINE)
    assert re.search(r'^SHA256="[0-9a-f]{64}"$', script, flags=re.MULTILINE)
    assert "sha256sum -c" in script
    # Ubuntu's tesseract-ocr-eng is LSTM-only; Audiveris 5.9 needs the legacy engine's data.
    assert "tesseract-ocr/tessdata/" in script
    for name in ("tessdata_fast", "tessdata_best"):
        assert name not in script


def test_runs_as_a_user_with_data_in_a_volume():
    runtime = stages()[-1]
    user = re.findall(r"^USER (\S+)", runtime, flags=re.MULTILINE)
    assert user and user[-1] not in ("root", "0")
    assert re.search(r"DATA_DIR=/data\b", runtime)
    assert re.search(r'^VOLUME \["/data"\]', runtime, flags=re.MULTILINE)
    assert re.search(r"PORT=8000\b", runtime)
    assert re.search(r"uvicorn sheet_to_midi\.app:app .*\$\{PORT", runtime)


def test_healthcheck_asks_health_with_python():
    check = re.search(r"^HEALTHCHECK .*", dockerfile(), flags=re.MULTILINE)
    assert check
    assert "/health" in check.group()
    assert "python" in check.group()


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_docker.py",
        "tests/fixtures/c-major-scale.png",
        ".git/HEAD",
        ".venv/bin/python",
        "data/jobs/abc/job.json",
        "src/sheet_to_midi/__pycache__/app.cpython-312.pyc",
        "__pycache__/x.pyc",
        ".pytest_cache/README.md",
        ".ruff_cache/CACHEDIR.TAG",
        ".github/workflows/ci.yml",
    ],
)
def test_dockerignore_keeps_out(path):
    assert ignored(path)


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        "src/sheet_to_midi/app.py",
        "src/sheet_to_midi/static/index.html",
        "scripts/install-audiveris.sh",
        "scripts/install-ocr-data.sh",
    ],
)
def test_dockerignore_keeps_what_the_build_copies(path):
    assert not ignored(path)
    assert (ROOT / path).exists()
