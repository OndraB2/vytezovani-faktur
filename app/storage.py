"""Local filesystem storage: data/<uuid>/{original.*, meta.json, extracted.md, layout.json, page-N.webp,
draft.json, llm_output.json, confidence.json, registry.json, approved.json}."""

import shutil
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .config import settings
from .confidence import ConfidenceReport, OcrQuality
from .layout import Layout
from .registry import RegistryReport
from .schema import Amount, ExtractionInfo, ExportEnvelope, Invoice

Status = Literal["uploaded", "queued", "processing", "parsed", "approved", "failed"]
BUSY = ("uploaded", "queued", "processing")

# The processing worker and request threads both change meta.json; changes go through update_meta.
_meta_lock = threading.RLock()


class DocSummary(BaseModel):
    """What the document list shows, cached in meta.json so listing doesn't read every document."""

    version: int = 0  # summaries of an older version are rebuilt
    supplier_name: str | None = None
    supplier_ico: str | None = None
    invoice_number: str | None = None
    issue_date: date | None = None
    total_amount: Amount | None = None
    currency: str | None = None
    errors: int = 0
    warnings: int = 0
    confidence: float | None = None
    uncertain: int = 0  # unedited values below the "high" confidence level
    registry_flags: list[str] = []
    duplicate_keys: list[str] = []
    approved_at: datetime | None = None


class DocumentMeta(BaseModel):
    id: str
    org_id: str | None = None  # the client company; documents from before companies have none until migrated
    source_filename: str
    ext: str
    status: Status = "uploaded"
    error: str | None = None
    extraction: ExtractionInfo | None = None
    langsmith_run_id: str | None = None
    pending_provider: str | None = None  # provider of the queued job, to re-queue it after a restart
    exports: dict[str, datetime] = {}  # format -> last successful download
    approved_by: str | None = None  # e-mail of the user who approved
    summary: DocSummary | None = None
    created_at: datetime


def _dir(doc_id: str) -> Path:
    # UUID validation doubles as path-traversal protection.
    uuid.UUID(doc_id)
    return settings.data_dir / doc_id


def _write_json(path: Path, data: str) -> None:
    # Unique temp name: a fixed one would collide when two threads write the same file.
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(data, encoding="utf-8")
    tmp.replace(path)


def create(source_filename: str, ext: str, content: bytes, *, org_id: str) -> DocumentMeta:
    doc_id = str(uuid.uuid4())
    d = _dir(doc_id)
    d.mkdir(parents=True, mode=0o700)
    (d / f"original.{ext}").write_bytes(content)
    meta = DocumentMeta(
        id=doc_id, org_id=org_id, source_filename=source_filename, ext=ext,
        created_at=datetime.now(timezone.utc),
    )
    save_meta(meta)
    return meta


def exists(doc_id: str) -> bool:
    try:
        return (_dir(doc_id) / "meta.json").is_file()
    except ValueError:
        return False


def load_meta(doc_id: str) -> DocumentMeta:
    return DocumentMeta.model_validate_json((_dir(doc_id) / "meta.json").read_text("utf-8"))


def save_meta(meta: DocumentMeta) -> None:
    _write_json(_dir(meta.id) / "meta.json", meta.model_dump_json(indent=2))


def update_meta(doc_id: str, **changes) -> DocumentMeta:
    """Load, change and save meta.json in one step, so writers don't overwrite each other's changes."""
    with _meta_lock:
        meta = load_meta(doc_id).model_copy(update=changes)
        save_meta(meta)
        return meta


def record_export(doc_id: str, fmt: str, when: datetime) -> None:
    with _meta_lock:
        meta = load_meta(doc_id)
        save_meta(meta.model_copy(update={"exports": {**meta.exports, fmt: when}}))


def original_path(meta: DocumentMeta) -> Path:
    return _dir(meta.id) / f"original.{meta.ext}"


def save_markdown(doc_id: str, md: str) -> None:
    (_dir(doc_id) / "extracted.md").write_text(md, encoding="utf-8")


def load_markdown(doc_id: str) -> str | None:
    p = _dir(doc_id) / "extracted.md"
    return p.read_text("utf-8") if p.is_file() else None


def has_layout(doc_id: str) -> bool:
    return (_dir(doc_id) / "layout.json").is_file()


def save_layout(doc_id: str, layout: Layout) -> None:
    """Written last by the extraction, so its presence means the layout run completed."""
    _write_json(_dir(doc_id) / "layout.json", layout.model_dump_json())


def load_layout(doc_id: str) -> Layout | None:
    p = _dir(doc_id) / "layout.json"
    return Layout.model_validate_json(p.read_text("utf-8")) if p.is_file() else None


def save_page_images(doc_id: str, images: dict) -> None:
    for page_no, im in images.items():
        im.save(page_image_path(doc_id, page_no), "WEBP", quality=85)


def page_image_path(doc_id: str, page_no: int) -> Path:
    return _dir(doc_id) / f"page-{page_no}.webp"


def save_ocr_quality(doc_id: str, q: OcrQuality | None) -> None:
    if q:
        _write_json(_dir(doc_id) / "ocr_quality.json", q.model_dump_json(indent=2))


def load_ocr_quality(doc_id: str) -> OcrQuality | None:
    p = _dir(doc_id) / "ocr_quality.json"
    return OcrQuality.model_validate_json(p.read_text("utf-8")) if p.is_file() else None


def save_confidence(doc_id: str, report: ConfidenceReport) -> None:
    _write_json(_dir(doc_id) / "confidence.json", report.model_dump_json(indent=2))


def load_confidence(doc_id: str) -> ConfidenceReport | None:
    p = _dir(doc_id) / "confidence.json"
    return ConfidenceReport.model_validate_json(p.read_text("utf-8")) if p.is_file() else None


def save_draft(doc_id: str, inv: Invoice) -> None:
    _write_json(_dir(doc_id) / "draft.json", inv.model_dump_json(indent=2))


def load_draft(doc_id: str) -> Invoice | None:
    p = _dir(doc_id) / "draft.json"
    return Invoice.model_validate_json(p.read_text("utf-8")) if p.is_file() else None


def save_llm_output(doc_id: str, inv: Invoice) -> None:
    """Unedited model output — the baseline for measuring reviewer corrections."""
    _write_json(_dir(doc_id) / "llm_output.json", inv.model_dump_json(indent=2))


def load_llm_output(doc_id: str) -> Invoice | None:
    p = _dir(doc_id) / "llm_output.json"
    return Invoice.model_validate_json(p.read_text("utf-8")) if p.is_file() else None


def save_registry(doc_id: str, report: RegistryReport | None) -> None:
    p = _dir(doc_id) / "registry.json"
    if report is None:
        p.unlink(missing_ok=True)  # nothing to check any more: don't keep a report for other values
    else:
        _write_json(p, report.model_dump_json(indent=2))


def load_registry(doc_id: str) -> RegistryReport | None:
    p = _dir(doc_id) / "registry.json"
    return RegistryReport.model_validate_json(p.read_text("utf-8")) if p.is_file() else None


def save_approved(env: ExportEnvelope) -> None:
    _write_json(_dir(env.document_id) / "approved.json", env.model_dump_json(indent=2))


def approved_path(doc_id: str) -> Path:
    return _dir(doc_id) / "approved.json"


def load_approved(doc_id: str) -> ExportEnvelope | None:
    p = approved_path(doc_id)
    return ExportEnvelope.model_validate_json(p.read_text("utf-8")) if p.is_file() else None


def list_all(org_id: str) -> list[DocumentMeta]:
    """Documents of one client company, newest first."""
    return [m for m in list_every() if m.org_id == org_id]


def list_every() -> list[DocumentMeta]:
    """Documents of all companies — only for the operator's own work (restart, migration), never a client."""
    if not settings.data_dir.is_dir():
        return []
    metas = []
    for p in settings.data_dir.glob("*/meta.json"):
        try:
            metas.append(DocumentMeta.model_validate_json(p.read_text("utf-8")))
        except (ValueError, OSError):
            continue
    return sorted(metas, key=lambda m: m.created_at, reverse=True)


def delete(doc_id: str) -> None:
    shutil.rmtree(_dir(doc_id))
