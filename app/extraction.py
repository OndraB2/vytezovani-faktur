"""Text + layout extraction via Docling (runs fully locally).

Docling performs layout analysis (headers, paragraphs, tables) and OCR for
bitmap content; the Markdown export keeps that structure, which gives the LLM
the context of what is a header, an amount or an item table. The recognized
words keep their positions, so the review UI can show where a value was read.
"""

import logging
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .confidence import OcrQuality, ocr_quality
from .config import settings
from .layout import Box, Layout, build_layout, split_words

log = logging.getLogger(__name__)
_lock = threading.Lock()

PAGE_IMAGE_SCALE = 2.0  # 144 dpi page previews for PDFs
PAGE_IMAGE_MAX_PX = 2000


@lru_cache(maxsize=1)
def _converter():
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.pipeline_options import EasyOcrOptions, PdfPipelineOptions
    from docling.document_converter import (
        DocumentConverter,
        ImageFormatOption,
        PdfFormatOption,
    )

    # One options object for both formats: Docling then builds a single pipeline. Separate options
    # would load the layout, table and OCR models twice, which overflows a 4 GB GPU.
    opts = PdfPipelineOptions(
        do_ocr=True,
        do_table_structure=True,
        ocr_options=EasyOcrOptions(
            lang=settings.ocr_languages, confidence_threshold=settings.ocr_confidence_threshold
        ),
        accelerator_options=AcceleratorOptions(device=settings.docling_device),
        generate_parsed_pages=True,  # keep the text cells with their boxes
        generate_page_images=True,
        images_scale=PAGE_IMAGE_SCALE,
    )
    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=opts),
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=opts),
        }
    )


@dataclass
class Extracted:
    markdown: str
    ocr: OcrQuality | None
    layout: Layout | None = None
    page_images: dict = field(default_factory=dict)  # page_no -> PIL image (PDFs only)


def _centre_in(box: Box, outer: Box) -> bool:
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]


def _page_tokens(page) -> list[tuple[str, Box]]:
    """Words as Docling read them for the Markdown: its text lines (PDF text merged with OCR),
    refined to the exact word boxes of the PDF text layer; OCR lines are split proportionally."""
    from docling_core.types.doc.page import PdfCellRenderingMode

    hidden = {PdfCellRenderingMode.INVISIBLE, PdfCellRenderingMode.ONLY_CLIPPING}
    height = page.size.height

    def usable(cell) -> bool:
        # Skip the invisible text layer of searchable scans and rotated side text.
        angle = cell.rect.angle_360 % 360
        return bool(cell.text.strip()) and getattr(cell, "rendering_mode", None) not in hidden \
            and min(angle, 360 - angle) <= 2

    def box(cell) -> Box:
        b = cell.rect.to_top_left_origin(height).to_bounding_box()
        return (b.l, b.t, b.r, b.b)

    words = [(w.text, box(w)) for w in page.parsed_page.word_cells if not w.from_ocr and usable(w)]
    tokens = []
    for line in page.cells:
        if not usable(line):
            continue
        lb = box(line)
        inside = [] if line.from_ocr else [w for w in words if _centre_in(w[1], lb)]
        words = [w for w in words if w not in inside]
        tokens += inside or split_words(line.text, lb)
    return tokens


def _page_image(page):
    im = page.image
    if im is None:
        return None
    im = im.convert("RGB")
    im.thumbnail((PAGE_IMAGE_MAX_PX, PAGE_IMAGE_MAX_PX))
    return im


def extract_document(path: Path) -> Extracted:
    """Markdown and Docling's quality report, plus word positions and page previews when available."""
    # Docling models are not guaranteed thread-safe; serialize conversions.
    with _lock:
        result = _converter().convert(str(path))
    ex = Extracted(result.document.export_to_markdown(), ocr_quality(getattr(result, "confidence", None)))
    try:
        # Keyed by page_no: Docling leaves failed pages out of result.pages.
        pages = [p for p in result.pages if p.size is not None and p.parsed_page is not None]
        ex.layout = build_layout((p.page_no, p.size.width, p.size.height, _page_tokens(p)) for p in pages)
        # Uploaded images are previewed as they are; Docling's rendering would only upscale them.
        if path.suffix.lower() == ".pdf":
            ex.page_images = {p.page_no: im for p in pages if (im := _page_image(p)) is not None}
    except Exception:  # noqa: BLE001 — highlighting is optional; the extraction must not fail on it
        log.exception("layout extraction failed")
        ex.layout, ex.page_images = None, {}
    return ex
