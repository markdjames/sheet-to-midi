"""Turn an upload (one PDF, or one or more PNG or JPEG images) into page images ready for
recognition.

Every page comes out as a PNG in a working directory: PDF pages rendered at 300 DPI with PDFium, and
photos or scans decoded, turned upright, made greyscale and, when very small, scaled up. Several
images are the pages of one score, in the order they were sent.
"""

import io
import re
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageOps, UnidentifiedImageError

from sheet_to_midi.config import DEFAULT_MAX_IMAGE_PIXELS, Settings

RENDER_DPI = 300
# Images whose long side is under this are scaled up to TARGET_LONG_SIDE (an A4 page's long
# side at 300 DPI). Larger images are kept at their own resolution.
MIN_LONG_SIDE = 1500
TARGET_LONG_SIDE = 3508
# A page is kept under settings.max_image_pixels: a PDF page is rendered at a lower DPI if it
# is big, and an image with more is refused before it is decoded. Pillow's own guard is set to
# the same limit (by create_app); it refuses outright only at twice its limit, so the check
# here comes first.
Image.MAX_IMAGE_PIXELS = DEFAULT_MAX_IMAGE_PIXELS
POINTS_PER_INCH = 72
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


class PageTooBig(FileTooLarge):
    pass


class EncryptedFile(CorruptFile):
    pass


class BadPageSelection(InputError):
    pass


class PdfNotAlone(InputError):
    pass


PDF_ALONE = (
    "A PDF has to be uploaded on its own. To send the pages of a score as separate files, "
    "use PNG or JPEG images."
)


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
            _open_pdf(data, settings).close()
    else:
        try:
            with Image.open(io.BytesIO(data)) as opened:
                _check_pixels(opened, settings)
        except InputError:
            raise
        except Image.DecompressionBombError as e:
            raise FileTooLarge("This image has too many pixels to process.") from e
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as e:
            raise CorruptFile("This image couldn't be read. It may be damaged.") from e
    return kind


def check_uploads(uploads: Sequence[bytes], settings: Settings) -> list[str]:
    """check_upload for an upload of one or more files; return their types in order.

    One file is checked exactly as check_upload checks it. Several must all be images: no more
    of them than settings.max_pages, together no larger than the upload limit, and each one
    passing check_upload. A message about one of several files says which it is.
    """
    if len(uploads) == 1:
        return [check_upload(uploads[0], settings)]
    _check_several(uploads, settings)
    kinds = []
    for number, data in enumerate(uploads, start=1):
        with _naming_file(number, len(uploads)):
            kinds.append(check_upload(data, settings))
    return kinds


def check_file_count(count: int, settings: Settings) -> None:
    """TooManyPages if an upload of `count` files has more than settings.max_pages."""
    if count > settings.max_pages:
        raise TooManyPages(f"That's {count} files; the limit is {settings.max_pages} pages.")


def _check_several(uploads: Sequence[bytes], settings: Settings) -> None:
    """The checks on several files as a whole: how many, how large together, and that none is
    a PDF."""
    if not uploads:
        raise UnsupportedFileType("No file was uploaded.")
    check_file_count(len(uploads), settings)
    total = sum(len(data) for data in uploads)
    if total > settings.max_upload_bytes:
        raise FileTooLarge(
            f"These files are {total / 1024 / 1024:.1f} MB together; the limit is "
            f"{settings.max_upload_mb} MB."
        )
    kinds = []
    for number, data in enumerate(uploads, start=1):
        with _naming_file(number, len(uploads)):
            kinds.append(detect_type(data))
    if "pdf" in kinds:
        raise PdfNotAlone(PDF_ALONE)


@contextmanager
def _naming_file(number: int, count: int) -> Iterator[None]:
    """Re-raise an InputError about one of several files with which file it is in front."""
    try:
        yield
    except InputError as error:
        raise type(error)(f"File {number} of {count}: {error}") from error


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


def prepare_pages(data: bytes | Sequence[bytes], work_dir: Path, settings: Settings) -> list[Path]:
    """Write the upload's pages into work_dir as PNGs and return their paths in page order.

    `data` is one file, or a list of the files uploaded together: one of any type, or several
    images, each of which becomes a page in the order given. The type comes from the bytes
    alone, so no filename or content type is needed. On error, no page images are left in
    work_dir.
    """
    if not isinstance(data, bytes | bytearray):
        uploads = list(data)
        if len(uploads) != 1:
            return _prepare_images(uploads, work_dir, settings)
        data = uploads[0]
    _check_size(data, settings)
    kind = detect_type(data)
    work_dir.mkdir(parents=True, exist_ok=True)
    if kind == "pdf":
        return _render_pdf(data, work_dir, settings)
    return [_prepare_image(data, work_dir / page_name(1), settings)]


def _prepare_images(uploads: list[bytes], work_dir: Path, settings: Settings) -> list[Path]:
    """Several images, each made a page as a single image is, in the order given."""
    _check_several(uploads, settings)
    work_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for number, data in enumerate(uploads, start=1):
        path = work_dir / page_name(number)
        try:
            with _naming_file(number, len(uploads)):
                _prepare_image(data, path, settings)
        except BaseException:
            for written in [*paths, path]:
                written.unlink(missing_ok=True)
            raise
        paths.append(path)
    return paths


def _check_size(data: bytes, settings: Settings) -> None:
    if len(data) > settings.max_upload_bytes:
        raise FileTooLarge(
            f"This file is {len(data) / 1024 / 1024:.1f} MB; the limit is "
            f"{settings.max_upload_mb} MB."
        )


def _check_pixels(image: Image.Image, settings: Settings) -> None:
    if image.width * image.height > settings.max_image_pixels:
        raise FileTooLarge(
            f"This image is {image.width} x {image.height} pixels, too many to process."
        )


def page_name(number: int) -> str:
    """The file name of page `number` (counting from 1) in a work directory."""
    return f"page-{number:03d}.png"


def _open_pdf(data: bytes, settings: Settings) -> pdfium.PdfDocument:
    """The document, checked for a password, a page count from 1 to settings.max_pages and
    pages no longer than settings.max_page_inches on either side.

    Call with _PDFIUM held, and close the document before releasing it."""
    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        if e.err_code == pdfium.raw.FPDF_ERR_PASSWORD:
            raise EncryptedFile(
                "This PDF is password protected. Upload a copy without a password."
            ) from e
        raise CorruptFile("This PDF couldn't be read. It may be damaged.") from e
    max_pages = settings.max_pages
    page_count = len(doc)
    if page_count == 0 or page_count > max_pages:
        doc.close()
        if page_count == 0:
            raise CorruptFile("This PDF has no pages.")
        raise TooManyPages(f"This PDF has {page_count} pages; the limit is {max_pages}.")
    try:
        _check_page_sizes(doc, settings.max_page_inches)
    except BaseException:
        doc.close()
        raise
    return doc


def _check_page_sizes(doc: pdfium.PdfDocument, max_inches: int) -> None:
    for index in range(len(doc)):
        try:
            width, height = doc.get_page_size(index)
        except pdfium.PdfiumError as e:
            raise CorruptFile(f"Page {index + 1} of this PDF couldn't be read.") from e
        if not (width > 0 and height > 0):
            raise CorruptFile(f"Page {index + 1} of this PDF has no size.")
        if max(width, height) > max_inches * POINTS_PER_INCH:
            inches = f"{width / POINTS_PER_INCH:.0f} x {height / POINTS_PER_INCH:.0f}"
            raise PageTooBig(
                f"Page {index + 1} of this PDF is {inches} inches; pages can be at most "
                f"{max_inches} inches on a side."
            )


def _render_pdf(data: bytes, work_dir: Path, settings: Settings) -> list[Path]:
    with _PDFIUM:
        return _render_pdf_locked(data, work_dir, settings)


def _render_pdf_locked(data: bytes, work_dir: Path, settings: Settings) -> list[Path]:
    doc = _open_pdf(data, settings)
    try:
        page_count = len(doc)
        paths: list[Path] = []
        for index in range(page_count):
            path = work_dir / page_name(index + 1)
            try:
                page = doc[index]
                width, height = page.get_size()
                scale = _dpi_for(width, height, settings.max_image_pixels) / POINTS_PER_INCH
                page.render(scale=scale, grayscale=True).to_pil().convert("L").save(path)
            except Exception as e:
                for written in [*paths, path]:
                    written.unlink(missing_ok=True)
                raise CorruptFile(f"Page {index + 1} of this PDF couldn't be rendered.") from e
            paths.append(path)
        return paths
    finally:
        doc.close()


def _dpi_for(width_pt: float, height_pt: float, max_pixels: int) -> int:
    """RENDER_DPI, or less if the page is so big that 300 DPI would exceed `max_pixels`."""
    area_sq_inches = (width_pt / POINTS_PER_INCH) * (height_pt / POINTS_PER_INCH)
    if area_sq_inches <= 0:
        return RENDER_DPI
    max_dpi = int((max_pixels / area_sq_inches) ** 0.5)
    return max(1, min(RENDER_DPI, max_dpi))


def _prepare_image(data: bytes, path: Path, settings: Settings) -> Path:
    try:
        with Image.open(io.BytesIO(data)) as opened:
            _check_pixels(opened, settings)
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
