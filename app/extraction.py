"""Text + layout extraction via Docling (runs fully locally).

Docling performs layout analysis (headers, paragraphs, tables) and OCR for
bitmap content; the Markdown export keeps that structure, which gives the LLM
the context of what is a header, an amount or an item table.
"""

import threading
from functools import lru_cache
from pathlib import Path

from .confidence import OcrQuality, ocr_quality
from .config import settings

_lock = threading.Lock()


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

    opts = PdfPipelineOptions(
        do_ocr=True,
        do_table_structure=True,
        ocr_options=EasyOcrOptions(lang=settings.ocr_languages),
        accelerator_options=AcceleratorOptions(device=settings.docling_device),
    )
    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=opts),
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=opts),
        }
    )


def extract_markdown(path: Path) -> tuple[str, OcrQuality | None]:
    """Returns the Markdown and Docling's quality report for the conversion."""
    # Docling models are not guaranteed thread-safe; serialize conversions.
    with _lock:
        result = _converter().convert(str(path))
    return result.document.export_to_markdown(), ocr_quality(getattr(result, "confidence", None))
