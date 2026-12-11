"""Turn an uploaded file (PDF, PNG or JPEG) into page images ready for recognition.

Every page comes out as a PNG in a working directory: PDF pages rendered at 300 DPI with PDFium, and
photos or scans decoded, turned upright, made greyscale and, when very small, scaled up.
"""

import io
import re
import threading
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageOps, UnidentifiedImageError

from sheet_to_midi.config import Settings

RENDER_DPI = 300
# Images whose long side is under this are scaled up to TARGET_LONG_SIDE (an A4 page's long
# side at 300 DPI). Larger images are kept at their own resolution.
MIN_LONG_SIDE = 1500
TARGET_LONG_SIDE = 3508
# A page is kept under this many pixels: a PDF page is rendered at a lower DPI if it is huge,
# and an image with more is refused before it is decoded. A3 at 300 DPI is about 35 million.
MAX_PIXELS = 60_000_000
# Image modes holding more than 8 bits per pixel, which would be clipped rather than scaled.
WIDE_GREY_MODES = ("I", "I;16", "I;16B", "I;16L", "I;16N")

PDF_MAGIC = b"%PDF-"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"

# PDFium may not be called from two threads at once, even for different documents, and PDFs
# are opened in request threads (check_upload) while job threads render them.
_PDFIUM = threading.Lock()


class InputError(ValueError):
    """An upload that can't be turned into pages. The message is safe to show the user."""


class UnsupportedFileType(InputError):
    pass


class FileTooLarge(InputError):
    pass


class TooManyPages(InputError):
    pass


class CorruptFile(InputError):
    pass


class EncryptedFile(CorruptFile):
    pass


class BadPageSelection(InputError):
    pass


def detect_type(data: bytes) -> str:
    """Return "pdf", "png" or "jpeg" from the file's first bytes, ignoring its name."""
    if data.startswith(PDF_MAGIC):
        return "pdf"
    if data.startswith(PNG_MAGIC):
        return "png"
    if data.startswith(JPEG_MAGIC):
        return "jpeg"
    raise UnsupportedFileType("This file isn't a PDF, PNG or JPEG. Upload one of those.")


def check_upload(data: bytes, settings: Settings) -> str:
    """Refuse an upload that can be seen to be unusable without rendering it; return its type.

    Cheap enough to run in a request: the size, the type, a PDF's page count and password, and
    an image's header and pixel count. A file that passes may still fail in prepare_pages, when
    a page is rendered or an image decoded.
    """
    _check_size(data, settings)
    kind = detect_type(data)
    if kind == "pdf":
        with _PDFIUM:
            _open_pdf(data, settings.max_pages).close()
    else:
        try:
            with Image.open(io.BytesIO(data)) as opened:
                _check_pixels(opened)
        except InputError:
            raise
        except Image.DecompressionBombError as e:
            raise FileTooLarge("This image has too many pixels to process.") from e
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as e:
            raise CorruptFile("This image couldn't be read. It may be damaged.") from e
    return kind


PAGE_SELECTION_MAX_LENGTH = 200
_PAGE_ITEM = re.compile(r"([0-9]+)(?:-([0-9]+))?")
PAGE_SELECTION_FORMAT = "Pages should look like 1-3,5: page numbers or ranges, separated by commas."


def parse_page_selection(text: str | None, max_pages: int) -> list[int] | None:
    """The pages a selection such as "1-3,5" names, in order without repeats; None if blank.

    Raises BadPageSelection if it is malformed or names a page past `max_pages`, which no
    upload can have. Whether the upload has the pages is checked once it is rendered
    (select_pages).
    """
    if text is None or not text.strip():
        return None
    if len(text) > PAGE_SELECTION_MAX_LENGTH:
        raise BadPageSelection(PAGE_SELECTION_FORMAT)
    chosen: set[int] = set()
    for item in text.split(","):
        match = _PAGE_ITEM.fullmatch(item.strip())
        if match is None:
            raise BadPageSelection(PAGE_SELECTION_FORMAT)
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) is not None else first
        if first < 1 or last < first:
            raise BadPageSelection(
                f"{item.strip()} isn't a range of pages. Pages count from 1, smallest first."
            )
        if last > max_pages:
            raise BadPageSelection(
                f"Page {last} is past the limit of {max_pages} pages, so it can't be in this file."
            )
        chosen.update(range(first, last + 1))
    return sorted(chosen)


def select_pages(pages: list[Path], selection: list[int] | None) -> list[Path]:
    """The rendered pages a selection names (all of them for None), or BadPageSelection."""
    if selection is None:
        return list(pages)
    missing = [number for number in selection if number > len(pages)]
    if missing:
        count = f"{len(pages)} page" + ("" if len(pages) == 1 else "s")
        raise BadPageSelection(f"This file has {count}, so page {missing[0]} isn't in it.")
    return [pages[number - 1] for number in selection]


def prepare_pages(data: bytes, work_dir: Path, settings: Settings) -> list[Path]:
    """Write the upload's pages into work_dir as PNGs and return their paths in page order.

    The type comes from the bytes alone, so no filename or content type is needed. On error,
    no page images are left in work_dir.
    """
    _check_size(data, settings)
    kind = detect_type(data)
    work_dir.mkdir(parents=True, exist_ok=True)
    if kind == "pdf":
        return _render_pdf(data, work_dir, settings.max_pages)
    return [_prepare_image(data, work_dir / page_name(1))]


def _check_size(data: bytes, settings: Settings) -> None:
    if len(data) > settings.max_upload_bytes:
        raise FileTooLarge(
            f"This file is {len(data) / 1024 / 1024:.1f} MB; the limit is "
            f"{settings.max_upload_mb} MB."
        )


def _check_pixels(image: Image.Image) -> None:
    if image.width * image.height > MAX_PIXELS:
        raise FileTooLarge(
            f"This image is {image.width} x {image.height} pixels, too many to process."
        )


def page_name(number: int) -> str:
    """The file name of page `number` (counting from 1) in a work directory."""
    return f"page-{number:03d}.png"


def _open_pdf(data: bytes, max_pages: int) -> pdfium.PdfDocument:
    """The document, checked for a password and a page count from 1 to max_pages.

    Call with _PDFIUM held, and close the document before releasing it."""
    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        if e.err_code == pdfium.raw.FPDF_ERR_PASSWORD:
            raise EncryptedFile(
                "This PDF is password protected. Upload a copy without a password."
            ) from e
        raise CorruptFile("This PDF couldn't be read. It may be damaged.") from e
    page_count = len(doc)
    if page_count == 0 or page_count > max_pages:
        doc.close()
        if page_count == 0:
            raise CorruptFile("This PDF has no pages.")
        raise TooManyPages(f"This PDF has {page_count} pages; the limit is {max_pages}.")
    return doc


def _render_pdf(data: bytes, work_dir: Path, max_pages: int) -> list[Path]:
    with _PDFIUM:
        return _render_pdf_locked(data, work_dir, max_pages)


def _render_pdf_locked(data: bytes, work_dir: Path, max_pages: int) -> list[Path]:
    doc = _open_pdf(data, max_pages)
    try:
        page_count = len(doc)
        paths: list[Path] = []
        for index in range(page_count):
            path = work_dir / page_name(index + 1)
            try:
                page = doc[index]
                width, height = page.get_size()
                scale = _dpi_for(width, height) / 72
                page.render(scale=scale, grayscale=True).to_pil().convert("L").save(path)
            except Exception as e:
                for written in [*paths, path]:
                    written.unlink(missing_ok=True)
                raise CorruptFile(f"Page {index + 1} of this PDF couldn't be rendered.") from e
            paths.append(path)
        return paths
    finally:
        doc.close()


def _dpi_for(width_pt: float, height_pt: float) -> int:
    """RENDER_DPI, or less if the page is so big that 300 DPI would exceed MAX_PIXELS."""
    area_sq_inches = (width_pt / 72) * (height_pt / 72)
    if area_sq_inches <= 0:
        return RENDER_DPI
    max_dpi = int((MAX_PIXELS / area_sq_inches) ** 0.5)
    return max(1, min(RENDER_DPI, max_dpi))


def _prepare_image(data: bytes, path: Path) -> Path:
    try:
        with Image.open(io.BytesIO(data)) as opened:
            _check_pixels(opened)
            opened.load()
            image = ImageOps.exif_transpose(opened)
    except InputError:
        raise
    except Image.DecompressionBombError as e:
        raise FileTooLarge("This image has too many pixels to process.") from e
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as e:
        raise CorruptFile("This image couldn't be read. It may be damaged.") from e

    image = _greyscale(image)
    long_side = max(image.size)
    if long_side < MIN_LONG_SIDE:
        scale = TARGET_LONG_SIDE / long_side
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        image = image.resize(size, Image.Resampling.LANCZOS)
    image.save(path, format="PNG")
    return path


def _greyscale(image: Image.Image) -> Image.Image:
    """Greyscale, with any transparency flattened onto white paper rather than black."""
    if image.mode in WIDE_GREY_MODES:
        # 16-bit greyscale: scale to 8 bits, since convert("L") would clip everything to white.
        return image.convert("I").point(lambda v: v * (1 / 256)).convert("L")
    if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        paper = Image.new("RGBA", rgba.size, "white")
        paper.alpha_composite(rgba)
        image = paper
    return image.convert("L")
