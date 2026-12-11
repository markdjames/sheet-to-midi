import shutil
import stat
import textwrap
import time
from pathlib import Path

import music21
import pytest

from sheet_to_midi.config import Settings
from sheet_to_midi.omr import (
    AudiverisEngine,
    FakeEngine,
    RecognitionFailed,
    make_engine,
)

from .conftest import audiveris_bin

FIXTURES = Path(__file__).parent / "fixtures"
SCALE_PNG = FIXTURES / "c-major-scale.png"
SCALE_XML = FIXTURES / "c-major-scale.musicxml"
SCALE = ["C4", "D4", "E4", "F4", "G4", "A4", "B4", "C5"]


def fake_binary(tmp_path: Path, body: str) -> str:
    """A shell script standing in for Audiveris. It gets Audiveris's arguments as "$@"."""
    script = tmp_path / "fake-audiveris"
    script.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def pages(tmp_path: Path, count: int) -> list[Path]:
    page_dir = tmp_path / "pages"
    page_dir.mkdir(exist_ok=True)
    paths = [page_dir / f"page-{n:03d}.png" for n in range(1, count + 1)]
    for path in paths:
        shutil.copyfile(SCALE_PNG, path)
    return paths


# Writes "<page stem>.mxl" into the -output directory for each page, as Audiveris does.
EXPORTS_EACH_PAGE = """
    out="$5"; shift 5
    for page in "$@"; do
        name=$(basename "$page" .png)
        echo "exported $name"
        echo "<score/>" > "$out/$name.mxl"
    done
"""


def test_recognise_returns_one_file_per_page_in_order(tmp_path):
    engine = AudiverisEngine(fake_binary(tmp_path, EXPORTS_EACH_PAGE), timeout_s=30)
    work = tmp_path / "work"
    result = engine.recognise(pages(tmp_path, 3), work)
    assert result == [work.resolve() / f"page-00{n}.mxl" for n in (1, 2, 3)]


def test_audiveris_is_called_without_a_shell_with_absolute_paths(tmp_path, monkeypatch):
    args_file = tmp_path / "args"
    binary = fake_binary(tmp_path, f'printf "%s\\n" "$@" > "{args_file}"\n' + EXPORTS_EACH_PAGE)
    page_list = pages(tmp_path, 2)
    monkeypatch.chdir(tmp_path)
    relative = [Path("pages") / page.name for page in page_list]
    AudiverisEngine(binary, timeout_s=30).recognise(relative, Path("work"))
    args = args_file.read_text().splitlines()
    assert args[:5] == ["-batch", "-transcribe", "-export", "-output", str(tmp_path / "work")]
    assert args[5:] == [str(page) for page in page_list]


def test_pages_without_music_are_skipped(tmp_path):
    # Audiveris exits 0 and writes no .mxl for a blank page.
    body = """
        out="$5"
        echo "<score/>" > "$out/page-002.mxl"
    """
    work = tmp_path / "work"
    result = AudiverisEngine(fake_binary(tmp_path, body), 30).recognise(pages(tmp_path, 3), work)
    assert result == [work.resolve() / "page-002.mxl"]


def test_a_page_with_several_movements_keeps_them_in_order(tmp_path):
    body = """
        out="$5"
        for n in 1 2 10; do echo "<score/>" > "$out/page-001.mvt$n.mxl"; done
        echo "<score/>" > "$out/page-002.mxl"
        echo "<score/>" > "$out/page-002.mvtX.mxl"
    """
    work = (tmp_path / "work").resolve()
    result = AudiverisEngine(fake_binary(tmp_path, body), 30).recognise(pages(tmp_path, 2), work)
    assert [path.name for path in result] == [
        "page-001.mvt1.mxl",
        "page-001.mvt2.mxl",
        "page-001.mvt10.mxl",
        "page-002.mxl",
    ]


def test_no_music_anywhere_fails_with_the_log_kept_aside(tmp_path):
    binary = fake_binary(tmp_path, 'echo "This sheet is almost blank."\n')
    with pytest.raises(RecognitionFailed) as caught:
        AudiverisEngine(binary, 30).recognise(pages(tmp_path, 1), tmp_path / "work")
    assert "No music" in str(caught.value)
    assert "almost blank" in caught.value.log_tail
    assert "almost blank" not in str(caught.value)


def test_non_zero_exit_fails_with_the_last_lines_of_the_log(tmp_path):
    body = """
        i=0
        while [ $i -lt 100 ]; do echo "line $i"; i=$((i+1)); done
        echo "Exit forced. Failure" >&2
        exit 255
    """
    with pytest.raises(RecognitionFailed) as caught:
        AudiverisEngine(fake_binary(tmp_path, body), 30).recognise(pages(tmp_path, 1), tmp_path)
    tail = caught.value.log_tail.splitlines()
    assert tail[-1] == "Exit forced. Failure"
    assert "line 99" in tail
    assert "line 0" not in tail
    assert "Exit forced" not in str(caught.value)


def test_non_zero_exit_fails_even_if_some_output_was_written(tmp_path):
    body = EXPORTS_EACH_PAGE + "exit 1\n"
    with pytest.raises(RecognitionFailed):
        AudiverisEngine(fake_binary(tmp_path, body), 30).recognise(pages(tmp_path, 1), tmp_path)


def test_timeout_kills_audiveris_and_everything_it_started(tmp_path):
    pid_file = tmp_path / "child.pid"
    body = f"""
        sleep 60 &
        echo $! > "{pid_file}"
        echo "still thinking"
        wait
    """
    engine = AudiverisEngine(fake_binary(tmp_path, body), timeout_s=1)
    started = time.monotonic()
    with pytest.raises(RecognitionFailed) as caught:
        engine.recognise(pages(tmp_path, 1), tmp_path / "work")
    assert time.monotonic() - started < 10
    assert "too long" in str(caught.value)
    assert "still thinking" in caught.value.log_tail
    assert not _alive(int(pid_file.read_text()))


def _alive(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            status = Path(f"/proc/{pid}/status").read_text()
        except FileNotFoundError:
            return False
        if "\nState:\tZ" in status:
            return False
        time.sleep(0.05)
    return True


def test_timeout_is_per_page(tmp_path):
    # Two pages at one second each: a run of 1.5 s is within the budget.
    binary = fake_binary(tmp_path, "sleep 1.5\n" + EXPORTS_EACH_PAGE)
    result = AudiverisEngine(binary, timeout_s=1).recognise(pages(tmp_path, 2), tmp_path / "w")
    assert len(result) == 2


def test_a_binary_that_cannot_start_raises_recognition_failed(tmp_path):
    for binary in (tmp_path / "missing", tmp_path / "not-executable"):
        if binary.name == "not-executable":
            binary.write_text("#!/bin/sh\n")
        with pytest.raises(RecognitionFailed) as caught:
            AudiverisEngine(str(binary), 30).recognise(pages(tmp_path, 1), tmp_path / "work")
        assert str(binary) in caught.value.log_tail
        assert str(binary) not in str(caught.value)


def test_stale_output_from_an_earlier_run_is_not_returned(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "page-001.mxl").write_text("<old/>")
    binary = fake_binary(tmp_path, "true\n")
    with pytest.raises(RecognitionFailed):
        AudiverisEngine(binary, 30).recognise(pages(tmp_path, 1), work)


def test_no_pages_or_clashing_names_are_refused(tmp_path):
    engine = AudiverisEngine(fake_binary(tmp_path, "true\n"), 30)
    with pytest.raises(ValueError):
        engine.recognise([], tmp_path)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with pytest.raises(ValueError):
        engine.recognise([tmp_path / "a" / "p.png", tmp_path / "b" / "p.png"], tmp_path)


def test_fake_engine_copies_its_score_for_each_page(tmp_path):
    engine = FakeEngine(SCALE_XML)
    page_list = pages(tmp_path, 2)
    result = engine.recognise(page_list, tmp_path / "work")
    assert [path.name for path in result] == ["page-001.musicxml", "page-002.musicxml"]
    assert all(path.read_bytes() == SCALE_XML.read_bytes() for path in result)
    assert engine.calls == [page_list]


def test_fake_engine_can_find_no_music(tmp_path):
    with pytest.raises(RecognitionFailed):
        FakeEngine(None).recognise(pages(tmp_path, 1), tmp_path)


def settings(**overrides) -> Settings:
    return Settings(**{"audiveris_bin": "/opt/Audiveris", "data_dir": Path("data"), **overrides})


def test_make_engine_picks_audiveris_by_default():
    engine = make_engine(settings(omr_timeout_s=42))
    assert isinstance(engine, AudiverisEngine)
    assert (engine.binary, engine.timeout_s) == ("/opt/Audiveris", 42)


def test_make_engine_refuses_unknown_engines_and_a_missing_binary():
    with pytest.raises(ValueError, match="oemer"):
        make_engine(settings(omr_engine="oemer"))
    with pytest.raises(ValueError, match="AUDIVERIS_BIN"):
        make_engine(settings(audiveris_bin=None))


def test_settings_read_omr_options_from_env(monkeypatch):
    monkeypatch.setenv("OMR_ENGINE", " Audiveris ")
    monkeypatch.setenv("OMR_TIMEOUT_S", "45")
    loaded = Settings.from_env()
    assert (loaded.omr_engine, loaded.omr_timeout_s) == ("audiveris", 45)


def test_settings_refuse_an_unknown_engine(monkeypatch):
    monkeypatch.setenv("OMR_ENGINE", "oemer")
    with pytest.raises(ValueError, match="OMR_ENGINE"):
        Settings.from_env()


def test_settings_omr_defaults_and_bad_timeout(monkeypatch):
    monkeypatch.delenv("OMR_ENGINE", raising=False)
    monkeypatch.delenv("OMR_TIMEOUT_S", raising=False)
    loaded = Settings.from_env()
    assert (loaded.omr_engine, loaded.omr_timeout_s) == ("audiveris", 300)
    monkeypatch.setenv("OMR_TIMEOUT_S", "0")
    with pytest.raises(ValueError, match="OMR_TIMEOUT_S"):
        Settings.from_env()


@pytest.mark.audiveris
def test_audiveris_recognises_the_c_major_scale(tmp_path):
    engine = AudiverisEngine(audiveris_bin(), timeout_s=300)
    page_list = pages(tmp_path, 1)
    [score_path] = engine.recognise(page_list, tmp_path / "work")
    score = music21.converter.parse(score_path)
    assert [note.pitch.nameWithOctave for note in score.recurse().notes] == SCALE
