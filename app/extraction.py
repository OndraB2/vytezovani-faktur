"""Text + layout extraction via Docling (runs fully locally).

Docling performs layout analysis (headers, paragraphs, tables) and OCR for
bitmap content; the Markdown export keeps that structure, which gives the LLM
the context of what is a header, an amount or an item table. The recognized
words keep their positions, so the review UI can show where a value was read.
"""

import logging
import os
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .confidence import OcrQuality, ocr_quality
from .config import settings
from .layout import Box, Layout, build_layout, split_words

log = logging.getLogger(__name__)
_lock = threading.Lock()

# OCR of a large photo needs ~0.9 GB in one piece, which a fragmented 4 GB GPU lacks even with enough
# memory reserved but free. PyTorch reads this when CUDA starts, i.e. at the first conversion.
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

PAGE_IMAGE_SCALE = 2.0  # 144 dpi page previews for PDFs
PAGE_IMAGE_MAX_PX = 2000


@lru_cache(maxsize=2)
def _converter(device: str):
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
        accelerator_options=AcceleratorOptions(device=device),
        generate_parsed_pages=True,  # keep the text cells with their boxes
    )
    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=opts),
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=opts),
        }
    )


def _gpu_out_of_memory(messages) -> bool:
    return any("CUDA out of memory" in m for m in messages)


def _convert(path: Path):
    """Convert on the configured device, again on CPU when the GPU runs out of memory. Docling reports
    a page that failed in a multi-page PDF only among the errors of a partial success."""
    from docling.exceptions import ConversionError

    try:
        result = _converter(settings.docling_device).convert(str(path))
        if not _gpu_out_of_memory(e.error_message for e in result.errors):
            return result
    except ConversionError as e:
        if not _gpu_out_of_memory([str(e)]):
            raise
    log.warning("GPU out of memory converting %s; converting on CPU", path.name)
    return _converter("cpu").convert(str(path))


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


def _page_images(path: Path, page_nos) -> dict:
    """Previews rendered by PDFium. Docling's own renderer (docling-parse) drops glyphs of some
    embedded font subsets, e.g. digits of Arial, though its text layer reads them correctly."""
    import pypdfium2 as pdfium

    images = {}
    pdf = pdfium.PdfDocument(str(path))
    try:
        for page_no in page_nos:
            im = pdf[page_no - 1].render(scale=PAGE_IMAGE_SCALE).to_pil().convert("RGB")
            im.thumbnail((PAGE_IMAGE_MAX_PX, PAGE_IMAGE_MAX_PX))
            images[page_no] = im
    finally:
        pdf.close()
    return images


def extract_document(path: Path) -> Extracted:
    """Markdown and Docling's quality report, plus word positions and page previews when available."""
    # Docling models are not guaranteed thread-safe; serialize conversions.
    with _lock:
        result = _convert(path)
    ex = Extracted(result.document.export_to_markdown(), ocr_quality(getattr(result, "confidence", None)))
    try:
        # Keyed by page_no: Docling leaves failed pages out of result.pages.
        pages = [p for p in result.pages if p.size is not None and p.parsed_page is not None]
        ex.layout = build_layout((p.page_no, p.size.width, p.size.height, _page_tokens(p)) for p in pages)
        # Uploaded images are previewed as they are; Docling's rendering would only upscale them.
        if path.suffix.lower() == ".pdf":
            ex.page_images = _page_images(path, [p.page_no for p in pages])
    except Exception:  # noqa: BLE001 — highlighting is optional; the extraction must not fail on it
        log.exception("layout extraction failed")
        ex.layout, ex.page_images = None, {}
    return ex
