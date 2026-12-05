import math
from functools import lru_cache
from io import BytesIO
from threading import Lock

from casparser.parsers.extract import Char, Line, Page, extract_pages

from .statement_parser import PDF_LOCK, StatementError

MAX_IMAGE_PIXELS = 24_000_000
MAX_REVIEW_PAGES = 32
MAX_SCANNED_PAGES = 8
MAX_IMAGE_EDGE = 2200
OCR_LOCK = Lock()


@lru_cache(maxsize=1)
def ocr_engine():
    from rapidocr import RapidOCR

    return RapidOCR(params={"EngineConfig.onnxruntime.intra_op_num_threads": 2,
                            "EngineConfig.onnxruntime.inter_op_num_threads": 1})


def ocr_page(image, number):
    import numpy as np

    image.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
    pixels = np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])
    with OCR_LOCK:
        result = ocr_engine()(pixels)
    if result.boxes is None or not result.txts:
        return Page(number=number, lines=[])

    cells = []
    for box, text in zip(result.boxes, result.txts):
        if not text.strip():
            continue
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        if not all(math.isfinite(x) for x in xs + ys):
            continue
        cells.append(((min(ys) + max(ys)) / 2, max(ys) - min(ys), min(xs), max(xs), text))

    clustered = []
    for cell in sorted(cells):
        if clustered and abs(cell[0] - clustered[-1][0][0]) <= max(3, 0.4 * min(cell[1], clustered[-1][0][1])):
            clustered[-1].append(cell)
        else:
            clustered.append([cell])
    lines = []
    for group in clustered:
        chars = []
        for index, (y, height, left, right, text) in enumerate(group):
            width = (right - left) / len(text)
            chars.extend(Char(char, left + offset * width, -y, left + (offset + 1) * width, -y + height, f"ocr:{index}")
                         for offset, char in enumerate(text))
        lines.append(Line(page=number, baseline=-group[0][0], chars=chars))
    return Page(number=number, lines=lines)


def image_page(content):
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(BytesIO(content)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise StatementError("The statement image is too large. Reduce its resolution and retry.")
            if getattr(image, "n_frames", 1) != 1:
                raise StatementError("Upload each statement image separately or combine the pages into a PDF.")
            return ocr_page(ImageOps.exif_transpose(image), 1)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError):
        raise StatementError("The statement image could not be read. Try an original PNG or JPEG image.") from None
    except (ImportError, RuntimeError):
        raise StatementError("Local image recognition could not start. Check the backend dependencies and try again.") from None


def page_bitmap(page):
    width, height = page.get_size()
    if width <= 0 or height <= 0:
        raise StatementError("A PDF page has invalid dimensions.")
    bitmap = page.render(scale=min(2.5, MAX_IMAGE_EDGE / max(width, height)))
    try:
        return bitmap.to_pil().copy()
    finally:
        bitmap.close()


def pdf_pages(content, password):
    from pypdfium2 import PdfDocument, PdfiumError
    from pypdfium2.raw import FPDF_ERR_PASSWORD

    images = {}
    try:
        with PDF_LOCK, PdfDocument(BytesIO(content), password=password) as document:
            if len(document) > MAX_REVIEW_PAGES:
                raise StatementError(f"Review supports up to {MAX_REVIEW_PAGES} PDF pages per upload. Split the statement and retry.")
            pages = extract_pages(BytesIO(content), password, _doc=document)
            scanned = [page for page in pages if sum(len(line.text.strip()) for line in page.lines) < 60]
            if len(scanned) > MAX_SCANNED_PAGES:
                raise StatementError(f"Review supports up to {MAX_SCANNED_PAGES} scanned pages per upload. Split the statement and retry.")
            for page in scanned:
                pdf_page = document[page.number - 1]
                try:
                    images[page.number] = page_bitmap(pdf_page)
                finally:
                    pdf_page.close()
    except PdfiumError as error:
        if error.err_code == FPDF_ERR_PASSWORD:
            raise StatementError("The PDF password is incorrect." if password else "Enter the password for this PDF.") from None
        raise StatementError("The PDF could not be opened. Try the original statement file.") from None

    try:
        return [ocr_page(images.pop(page.number), page.number) if page.number in images else page for page in pages]
    except (ImportError, RuntimeError):
        raise StatementError("Local PDF scan recognition could not start. Check the backend dependencies and try again.") from None
