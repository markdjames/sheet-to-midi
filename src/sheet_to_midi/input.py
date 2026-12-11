"""Turn an uploaded file (PDF, PNG or JPEG) into page images ready for recognition.

Every page comes out as a PNG in a working directory: PDF pages rendered at 300 DPI with PDFium, and
photos or scans decoded, turned upright, made greyscale and, when very small, scaled up.
"""

import io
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


def detect_type(data: bytes) -> str:
    """Return "pdf", "png" or "jpeg" from the file's first bytes, ignoring its name."""
    if data.startswith(PDF_MAGIC):
        return "pdf"
    if data.startswith(PNG_MAGIC):
        return "png"
    if data.startswith(JPEG_MAGIC):
        return "jpeg"
    raise UnsupportedFileType("This file isn't a PDF, PNG or JPEG. Upload one of those.")


def prepare_pages(data: bytes, work_dir: Path, settings: Settings) -> list[Path]:
    """Write the upload's pages into work_dir as PNGs and return their paths in page order.

    The type comes from the bytes alone, so no filename or content type is needed. On error,
    no page images are left in work_dir.
    """
    if len(data) > settings.max_upload_bytes:
        raise FileTooLarge(
            f"This file is {len(data) / 1024 / 1024:.1f} MB; the limit is "
            f"{settings.max_upload_mb} MB."
        )
    kind = detect_type(data)
    work_dir.mkdir(parents=True, exist_ok=True)
    if kind == "pdf":
        return _render_pdf(data, work_dir, settings.max_pages)
    return [_prepare_image(data, work_dir / _page_name(1))]


def _page_name(number: int) -> str:
    return f"page-{number:03d}.png"


def _render_pdf(data: bytes, work_dir: Path, max_pages: int) -> list[Path]:
    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        if e.err_code == pdfium.raw.FPDF_ERR_PASSWORD:
            raise EncryptedFile(
                "This PDF is password protected. Upload a copy without a password."
            ) from e
        raise CorruptFile("This PDF couldn't be read. It may be damaged.") from e
    try:
        page_count = len(doc)
        if page_count == 0:
            raise CorruptFile("This PDF has no pages.")
        if page_count > max_pages:
            raise TooManyPages(f"This PDF has {page_count} pages; the limit is {max_pages}.")
        paths: list[Path] = []
        for index in range(page_count):
            path = work_dir / _page_name(index + 1)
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
            if opened.width * opened.height > MAX_PIXELS:
                raise FileTooLarge(
                    f"This image is {opened.width} x {opened.height} pixels, too many to process."
                )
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
