import io
from pathlib import Path

import pypdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw

from sheet_to_midi import input as page_input
from sheet_to_midi.config import Settings
from sheet_to_midi.input import (
    MIN_LONG_SIDE,
    CorruptFile,
    EncryptedFile,
    FileTooLarge,
    PdfNotAlone,
    TooManyPages,
    UnsupportedFileType,
    check_uploads,
    detect_type,
    prepare_pages,
)

FIXTURE_PNG = Path(__file__).parent / "fixtures" / "c-major-scale.png"


def settings(**overrides) -> Settings:
    return Settings(audiveris_bin=None, data_dir=Path("data"), **overrides)


def make_pdf(pages: int) -> bytes:
    """A PDF of A4 pages at 300 DPI, each showing the C major scale fixture."""
    page = Image.new("L", (2480, 3508), 255)
    with Image.open(FIXTURE_PNG) as scale:
        page.paste(scale.convert("L"), (0, 150))
    buffer = io.BytesIO()
    page.save(
        buffer, format="PDF", save_all=True, append_images=[page] * (pages - 1), resolution=300
    )
    return buffer.getvalue()


def image_bytes(image: Image.Image, fmt: str, **save_args) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **save_args)
    return buffer.getvalue()


def test_multi_page_pdf_renders_each_page_at_300_dpi(tmp_path):
    pages = prepare_pages(make_pdf(3), tmp_path, settings())

    assert pages == [tmp_path / f"page-00{n}.png" for n in (1, 2, 3)]
    for page in pages:
        with Image.open(page) as image:
            # A4 at 300 DPI is 2480 x 3508.
            assert image.format == "PNG"
            assert image.mode == "L"
            assert abs(image.width - 2480) <= 2
            assert abs(image.height - 3508) <= 2


def test_png_is_kept_at_its_resolution_and_made_greyscale(tmp_path):
    pages = prepare_pages(FIXTURE_PNG.read_bytes(), tmp_path, settings())

    assert pages == [tmp_path / "page-001.png"]
    with Image.open(FIXTURE_PNG) as original, Image.open(pages[0]) as page:
        assert page.format == "PNG"
        assert page.mode == "L"
        assert page.size == original.size


def test_jpeg_is_turned_upright_from_its_exif_orientation(tmp_path):
    # Stored landscape with a black block top left; orientation 6 means "rotate 90° clockwise
    # to display", so upright it is portrait with the block top right.
    stored = Image.new("RGB", (2000, 1000), "white")
    stored.paste((0, 0, 0), (0, 0, 200, 200))
    exif = Image.Exif()
    exif[0x0112] = 6
    data = image_bytes(stored, "JPEG", exif=exif)

    pages = prepare_pages(data, tmp_path, settings())

    with Image.open(pages[0]) as page:
        assert page.format == "PNG"
        assert page.mode == "L"
        assert page.size == (1000, 2000)
        assert page.getpixel((900, 100)) < 64
        assert page.getpixel((100, 100)) > 192


def test_small_image_is_scaled_up_and_transparency_lands_on_white(tmp_path):
    small = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    small.paste((0, 0, 0, 255), (0, 0, 40, 40))
    pages = prepare_pages(image_bytes(small, "PNG"), tmp_path, settings())

    with Image.open(pages[0]) as page:
        assert max(page.size) > MIN_LONG_SIDE
        assert page.width / page.height == pytest.approx(400 / 300, rel=0.01)
        assert page.getpixel((page.width - 10, page.height - 10)) > 240
        assert page.getpixel((10, 10)) < 16


def test_text_file_named_pdf_is_rejected(tmp_path):
    with pytest.raises(UnsupportedFileType, match="PDF, PNG or JPEG"):
        prepare_pages(b"Just some notes, not a score.\n", tmp_path, settings())
    assert list(tmp_path.iterdir()) == []


def test_type_comes_from_the_bytes_not_the_name():
    assert detect_type(FIXTURE_PNG.read_bytes()) == "png"
    assert detect_type(make_pdf(1)) == "pdf"
    with pytest.raises(UnsupportedFileType):
        detect_type(b"")


def test_too_large_file_is_rejected_before_reading(tmp_path):
    data = b"%PDF-" + b"\0" * (1024 * 1024)
    with pytest.raises(FileTooLarge, match="limit is 1 MB"):
        prepare_pages(data, tmp_path, settings(max_upload_mb=1))
    assert list(tmp_path.iterdir()) == []


def test_too_many_pages_is_rejected_before_rendering(tmp_path):
    with pytest.raises(TooManyPages, match="3 pages; the limit is 2"):
        prepare_pages(make_pdf(3), tmp_path, settings(max_pages=2))
    assert list(tmp_path.glob("*.png")) == []


@pytest.mark.parametrize(
    "data",
    [
        b"%PDF-1.7\nthis is not really a pdf",
        b"\x89PNG\r\n\x1a\n" + b"\0" * 64,
        b"\xff\xd8\xff" + b"\0" * 64,
    ],
    ids=["pdf", "png", "jpeg"],
)
def test_corrupt_files_are_rejected(tmp_path, data):
    with pytest.raises(CorruptFile):
        prepare_pages(data, tmp_path, settings())


def test_settings_read_limits_from_env(monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "5")
    monkeypatch.setenv("MAX_PAGES", "3")
    loaded = Settings.from_env()
    assert (loaded.max_upload_mb, loaded.max_pages) == (5, 3)
    assert loaded.max_upload_bytes == 5 * 1024 * 1024


def test_settings_limits_default_and_reject_nonsense(monkeypatch):
    monkeypatch.delenv("MAX_UPLOAD_MB", raising=False)
    monkeypatch.delenv("MAX_PAGES", raising=False)
    assert (Settings.from_env().max_upload_mb, Settings.from_env().max_pages) == (20, 20)
    monkeypatch.setenv("MAX_PAGES", "0")
    with pytest.raises(ValueError, match="MAX_PAGES"):
        Settings.from_env()


def test_sixteen_bit_greyscale_is_scaled_not_clipped(tmp_path):
    scan = Image.new("I;16", (2000, 1000), 65535)
    draw = ImageDraw.Draw(scan)
    draw.rectangle((0, 0, 199, 199), fill=32768)
    draw.rectangle((200, 0, 399, 199), fill=0)
    pages = prepare_pages(image_bytes(scan, "PNG"), tmp_path, settings())

    with Image.open(pages[0]) as page:
        assert page.mode == "L"
        assert page.getpixel((100, 100)) == 128
        assert page.getpixel((300, 100)) == 0
        assert page.getpixel((1000, 500)) == 255


def test_image_with_too_many_pixels_is_refused_before_decoding(tmp_path):
    with pytest.raises(FileTooLarge, match="too many"):
        prepare_pages(FIXTURE_PNG.read_bytes(), tmp_path, settings(max_image_pixels=1000))
    assert list(tmp_path.iterdir()) == []


def test_password_protected_pdf_is_rejected(tmp_path):
    writer = pypdf.PdfWriter(clone_from=io.BytesIO(make_pdf(1)))
    writer.encrypt(user_password="secret", owner_password="owner", algorithm="RC4-128")
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()
    with pytest.raises(EncryptedFile, match="password"):
        prepare_pages(data, tmp_path, settings())


def test_a_page_that_fails_to_render_leaves_no_pages_behind(tmp_path, monkeypatch):
    calls = 0
    real_render = pdfium.PdfPage.render

    def render_then_fail(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("render failed")
        return real_render(self, *args, **kwargs)

    monkeypatch.setattr(pdfium.PdfPage, "render", render_then_fail)
    with pytest.raises(CorruptFile, match="Page 2"):
        prepare_pages(make_pdf(3), tmp_path, settings())
    assert list(tmp_path.glob("*.png")) == []


def test_huge_pdf_page_is_rendered_under_the_pixel_cap(tmp_path):
    pages = prepare_pages(make_pdf(1), tmp_path, settings(max_image_pixels=1_000_000))

    with Image.open(pages[0]) as page:
        assert page.width * page.height <= 1_000_000
        assert page.width / page.height == pytest.approx(2480 / 3508, rel=0.01)


def test_pdfium_is_only_called_under_its_lock(tmp_path, monkeypatch):
    opened = pdfium.PdfDocument
    held = []

    def watched(*args, **kwargs):
        held.append(page_input._PDFIUM.locked())
        return opened(*args, **kwargs)

    monkeypatch.setattr(page_input.pdfium, "PdfDocument", watched)
    page_input.check_upload(make_pdf(1), settings())
    prepare_pages(make_pdf(1), tmp_path, settings())
    assert held == [True, True]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1-3,5", [1, 2, 3, 5]),
        (" 2 , 1 ", [1, 2]),
        ("4-4", [4]),
        ("1-3,2-4", [1, 2, 3, 4]),
        ("20", [20]),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_page_selections_are_parsed(text, expected):
    assert page_input.parse_page_selection(text, 20) == expected


@pytest.mark.parametrize(
    "text",
    ["one", "1-", "-2", "1,,2", ",1", "1-2-3", "1.5", "1 2", "1;2", "3-1", "0", "0-2", "1" * 300],
)
def test_malformed_page_selections_are_refused(text):
    with pytest.raises(page_input.BadPageSelection):
        page_input.parse_page_selection(text, 20)


@pytest.mark.parametrize("text", ["21", "1-21", "1,99999999999999999999"])
def test_page_selections_past_the_page_limit_are_refused(text):
    with pytest.raises(page_input.BadPageSelection, match="limit of 20 pages"):
        page_input.parse_page_selection(text, 20)


def test_selected_pages_are_picked_from_the_rendered_ones(tmp_path):
    pages = [tmp_path / f"page-{n}.png" for n in (1, 2, 3)]
    assert page_input.select_pages(pages, None) == pages
    assert page_input.select_pages(pages, [1, 3]) == [pages[0], pages[2]]


@pytest.mark.parametrize(
    ("count", "selection", "message"),
    [
        (3, [2, 4, 5], "This file has 3 pages, so page 4 isn't in it."),
        (1, [2], "This file has 1 page, so page 2 isn't in it."),
    ],
)
def test_selecting_pages_the_file_does_not_have_is_refused(tmp_path, count, selection, message):
    pages = [tmp_path / f"page-{n}.png" for n in range(1, count + 1)]
    with pytest.raises(page_input.BadPageSelection) as raised:
        page_input.select_pages(pages, selection)
    assert str(raised.value) == message


# Several images as the pages of one score


def test_several_images_become_pages_in_the_order_given(tmp_path):
    first = image_bytes(Image.new("L", (1600, 2000), 255), "PNG")
    second = image_bytes(Image.new("L", (2000, 1600), 255), "JPEG")
    pages = prepare_pages([first, second], tmp_path, settings())
    assert [p.name for p in pages] == ["page-001.png", "page-002.png"]
    sizes = []
    for page in pages:
        with Image.open(page) as image:
            sizes.append(image.size)
    assert sizes == [(1600, 2000), (2000, 1600)]


def test_a_list_of_one_file_is_prepared_as_that_file(tmp_path):
    pages = prepare_pages([make_pdf(2)], tmp_path, settings())
    assert [p.name for p in pages] == ["page-001.png", "page-002.png"]


def test_a_pdf_among_several_files_is_refused(tmp_path):
    png = FIXTURE_PNG.read_bytes()
    with pytest.raises(PdfNotAlone):
        prepare_pages([png, make_pdf(1)], tmp_path, settings())
    with pytest.raises(PdfNotAlone):
        check_uploads([make_pdf(1), make_pdf(1)], settings())
    assert not list(tmp_path.iterdir())


def test_a_damaged_image_among_several_leaves_no_pages(tmp_path):
    good = image_bytes(Image.new("L", (1600, 2000), 255), "PNG")
    with pytest.raises(CorruptFile, match=r"^File 3 of 3: This image couldn't be read"):
        prepare_pages([good, good, good[:40]], tmp_path, settings())
    assert not list(tmp_path.iterdir())


def test_several_images_are_held_to_the_page_and_size_limits():
    png = FIXTURE_PNG.read_bytes()
    with pytest.raises(TooManyPages, match="That's 3 files; the limit is 2 pages."):
        check_uploads([png] * 3, settings(max_pages=2))
    big = png + b"\0" * (600 * 1024)
    assert check_uploads([big], settings(max_upload_mb=1)) == ["png"]
    with pytest.raises(FileTooLarge, match="together; the limit is 1 MB"):
        check_uploads([big, big], settings(max_upload_mb=1))


def test_one_file_is_checked_as_it_always_was():
    assert check_uploads([make_pdf(2)], settings()) == ["pdf"]
    assert check_uploads([FIXTURE_PNG.read_bytes()] * 2, settings()) == ["png", "png"]
