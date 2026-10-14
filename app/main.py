import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from . import accounts, auth, db, duplicates, exports, layout, registry, storage, summary, tracing
from .accounting import ExportError
from .config import BASE_DIR, settings
from .extraction import extract_document
from .jobs import ProcessingQueue
from .llm import ExtractionError, extract_invoice
from .schema import ExportEnvelope, Invoice
from .validation import validate_invoice

# Log only document IDs and states — never invoice content.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("invoices")

# The handler is looked up at call time, so tests can replace process_document.
processing_queue = ProcessingQueue(lambda doc_id, provider: process_document(doc_id, provider), storage.exists)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    # The queue lives in memory. A job that was running is lost; waiting local jobs are re-queued,
    # and cloud ones of a company whose contract covers the cloud. A consent given for one run is
    # not one for a silent resend.
    for meta in sorted(storage.list_every(), key=lambda m: m.created_at):
        if meta.status == "processing":
            storage.update_meta(meta.id, status="failed", error="Zpracování přerušeno restartem serveru")
        elif meta.status in ("queued", "uploaded"):
            if meta.pending_provider in settings.providers and (
                    meta.pending_provider == "ollama" or _org_consents(meta.org_id)):
                processing_queue.enqueue(meta.id, meta.pending_provider)
            else:
                storage.update_meta(meta.id, status="failed",
                                    error="Zpracování přerušeno restartem serveru — spusťte vytěžení znovu")
    processing_queue.start()
    yield
    processing_queue.stop()


# The API description sits under /api, so it is behind the login like the API itself.
app = FastAPI(title="Vytěžování faktur", docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json",
              lifespan=lifespan)
app.include_router(auth.router)
app.include_router(accounts.router)

MAGIC = {
    "pdf": (b"%PDF-",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
}
EXT_ALIASES = {"jpeg": "jpg"}
MEDIA_TYPES = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg"}


app.middleware("http")(auth.middleware)

# The page's own scripts and styles only; the docs page loads Swagger UI from a CDN, so it is left out.
CSP = ("default-src 'self'; img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'self'")


@app.middleware("http")  # added last, so it runs first and also covers the login middleware's answers
async def security_headers(request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    if resp.headers.get("content-type", "").startswith("text/html") and request.url.path != "/api/docs":
        resp.headers["Content-Security-Policy"] = CSP
    # Revalidate everything: UI updates show up immediately and invoice data isn't kept in caches.
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# --- helpers -----------------------------------------------------------------

def owned_meta(doc_id: str, user: db.User = Depends(auth.current_user)) -> storage.DocumentMeta:
    """The one place that decides whether a document is the user's: every /documents/{doc_id} route
    depends on it. Another company's document is "not found", so its existence isn't revealed."""
    meta = storage.load_meta(doc_id) if storage.exists(doc_id) else None
    if meta is None or meta.org_id != user.org_id:
        raise HTTPException(404, "Dokument nenalezen")
    return meta


def _org_consents(org_id: str | None) -> bool:
    org = db.get_org(org_id) if org_id else None
    return bool(org and org.cloud_consent_at)


def _not_busy(meta: storage.DocumentMeta) -> None:
    if meta.status in storage.BUSY:
        raise HTTPException(409, "Dokument čeká na zpracování nebo se právě zpracovává")


def _queue(doc_id: str, provider: str) -> int:
    storage.update_meta(doc_id, status="queued", error=None, pending_provider=provider)
    return processing_queue.enqueue(doc_id, provider)


def _check_provider(provider: str | None, cloud_consent: bool, org: db.Org) -> str:
    """The provider to use (the server's default when none is asked for). A cloud provider needs
    consent: given with the request, or recorded for the company (its contract)."""
    if provider is None:
        if not settings.providers:
            raise HTTPException(503, "Není nastaven žádný model pro vytěžování")
        provider = settings.providers[0]
    cloud = {"openai": settings.openai_enabled, "groq": settings.groq_enabled}
    if provider in cloud:
        if not cloud[provider]:
            raise HTTPException(400, f"{provider} není na serveru nakonfigurováno")
        if not (cloud_consent or org.cloud_consent_at):
            raise HTTPException(400, "Pro odeslání textu faktury do cloudu je nutný výslovný souhlas")
    elif provider != "ollama" or not settings.ollama_enabled:
        raise HTTPException(400, f"Neznámý provider: {provider}")
    return provider


def _pydantic_issues(e: ValidationError) -> list[dict]:
    return [
        {"field": ".".join(str(p) for p in err["loc"]), "level": "error", "message": err["msg"]}
        for err in e.errors()
    ]


def _review(doc_id: str, inv: Invoice, org_id: str) -> dict:
    """Issues for the reviewer: business checks, the stored registry report and possible duplicates.
    The optional parts must not break validation."""
    issues, dups = validate_invoice(inv), []
    try:
        issues += registry.issues(inv, storage.load_registry(doc_id))
    except Exception:  # noqa: BLE001
        log.exception("doc %s: registry issues failed", doc_id)
    try:
        dups = duplicates.find(doc_id, inv, org_id)
        issues += duplicates.issues(dups)
    except Exception:  # noqa: BLE001
        log.exception("doc %s: duplicate check failed", doc_id)
    return {"issues": [i.model_dump() for i in issues], "duplicates": [d.model_dump() for d in dups]}


def _verify(doc_id: str, inv: Invoice, force: bool = False) -> registry.RegistryReport | None:
    """Look the supplier up and keep the report; network problems end up in the report, not here."""
    rep = registry.verify(inv, force)
    storage.save_registry(doc_id, rep)
    return rep


def _layout_payload(doc_id: str, invoice: Invoice | None) -> dict | None:
    """Recognized values with their boxes; optional, so a failure must not break opening the document."""
    try:
        lay = storage.load_layout(doc_id)
        return layout.payload(lay, invoice) if lay else None
    except Exception:  # noqa: BLE001
        log.exception("doc %s: layout payload failed", doc_id)
        return None


def process_document(doc_id: str, provider: str) -> None:
    meta = storage.update_meta(doc_id, status="processing", error=None)
    org = db.get_org(meta.org_id) if meta.org_id else None
    try:
        md = storage.load_markdown(doc_id)
        # Documents processed before word positions were kept get them on re-extraction.
        if md is None or not storage.has_layout(doc_id):
            log.info("doc %s: running layout/OCR extraction", doc_id)
            ex = extract_document(storage.original_path(meta))
            md = ex.markdown
            storage.save_page_images(doc_id, ex.page_images)
            storage.save_markdown(doc_id, md)
            storage.save_ocr_quality(doc_id, ex.ocr)
            if ex.layout is not None:
                storage.save_layout(doc_id, ex.layout)
        log.info("doc %s: semantic parsing via %s", doc_id, provider)
        invoice, info, confidence, run_id = extract_invoice(md, provider, doc_id, storage.load_ocr_quality(doc_id),
                                                            org.ico if org else None)
        storage.save_confidence(doc_id, confidence)
        storage.save_llm_output(doc_id, invoice)
        storage.save_draft(doc_id, invoice)
        if settings.registry_enabled:
            try:
                _verify(doc_id, invoice)
            except Exception:  # noqa: BLE001 — verification is optional; the extraction succeeded
                log.exception("doc %s: registry check failed", doc_id)
        result = {"status": "parsed", "extraction": info, "langsmith_run_id": run_id}
    except ExtractionError as e:
        result = {"status": "failed", "error": str(e)}
    except Exception as e:  # noqa: BLE001 — surface any pipeline failure to the UI
        log.exception("doc %s: processing failed", doc_id)
        result = {"status": "failed", "error": f"Zpracování selhalo: {type(e).__name__}: {e}"}
    meta = storage.update_meta(doc_id, pending_provider=None, **result)
    if meta.status == "parsed":
        summary.refresh(doc_id)
    log.info("doc %s: %s", doc_id, meta.status)


# --- API ---------------------------------------------------------------------

@app.get("/api/config")
def get_config(org: db.Org = Depends(auth.current_org)):
    return {
        "providers": settings.providers,
        # The company's contract covers sending the text to the cloud: the UI doesn't ask each time.
        "cloud_consent": org.cloud_consent_at is not None,
        "ollama_enabled": settings.ollama_enabled,
        "openai_enabled": settings.openai_enabled,
        "ollama_model": settings.ollama_model,
        "openai_model": settings.openai_model,
        "groq_enabled": settings.groq_enabled,
        "groq_model": settings.groq_model,
        "langsmith_enabled": settings.langsmith_enabled,
        "langsmith_trace_local": settings.langsmith_trace_local,
        "registry_enabled": settings.registry_enabled,
        "max_upload_mb": settings.max_upload_mb,
    }


@app.get("/api/documents")
def list_documents(user: db.User = Depends(auth.current_user)):
    queue = processing_queue.snapshot()
    metas = [summary.ensure(m) for m in storage.list_all(user.org_id)]
    keys = {m.id: m.summary.duplicate_keys if m.summary else [] for m in metas}
    by_key = defaultdict(set)
    for doc_id, ks in keys.items():
        for k in ks:
            by_key[k].add(doc_id)
    return [{
        **m.model_dump(mode="json"),
        "queue_position": queue.get(m.id),
        "duplicates": sorted({d for k in keys[m.id] for d in by_key[k]} - {m.id}),
    } for m in metas]


@app.post("/api/documents", status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    provider: str | None = Form(None),
    cloud_consent: bool = Form(False),
    org: db.Org = Depends(auth.current_org),
):
    provider = _check_provider(provider, cloud_consent, org)
    ext = (file.filename or "").rsplit(".", 1)[-1].lower()
    ext = EXT_ALIASES.get(ext, ext)
    if ext not in MAGIC:
        raise HTTPException(415, "Podporované formáty: PDF, JPG, PNG")
    limit = settings.max_upload_mb * 1024 * 1024
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(413, f"Soubor je větší než {settings.max_upload_mb} MB")
    if not content.startswith(MAGIC[ext]):
        raise HTTPException(415, "Obsah souboru neodpovídá jeho příponě")

    meta = storage.create(file.filename or f"faktura.{ext}", ext, content, org_id=org.id)
    log.info("doc %s: uploaded (%s, %d B)", meta.id, ext, len(content))
    position = _queue(meta.id, provider)
    return {**storage.load_meta(meta.id).model_dump(mode="json"), "queue_position": position}


class ExtractRequest(BaseModel):
    provider: str | None = None
    cloud_consent: bool = False


@app.post("/api/documents/{doc_id}/extract", status_code=202)
def reextract(doc_id: str, req: ExtractRequest, meta: storage.DocumentMeta = Depends(owned_meta),
              org: db.Org = Depends(auth.current_org)):
    _not_busy(meta)
    provider = _check_provider(req.provider, req.cloud_consent, org)
    return {"status": "queued", "queue_position": _queue(doc_id, provider)}


@app.get("/api/documents/{doc_id}")
def get_document(doc_id: str, meta: storage.DocumentMeta = Depends(owned_meta),
                 org: db.Org = Depends(auth.current_org)):
    draft = storage.load_draft(doc_id)
    approved = None
    if meta.status == "approved":
        approved = storage.load_approved(doc_id)
        draft = approved.invoice
    return {
        "meta": meta.model_dump(mode="json"),
        "queue_position": processing_queue.position(doc_id),
        "invoice": draft.model_dump(mode="json") if draft else None,
        **(_review(doc_id, draft, org.id) if draft else {"issues": [], "duplicates": []}),
        "registry": (r.model_dump(mode="json") if (r := storage.load_registry(doc_id)) else None),
        "markdown": storage.load_markdown(doc_id),
        # Confidence describes the model output; the UI compares against it to drop badges on edited fields.
        "confidence": (c.model_dump() if (c := storage.load_confidence(doc_id)) else None),
        "llm_output": (o.model_dump(mode="json") if (o := storage.load_llm_output(doc_id)) else None),
        # Recognized values with their boxes and the box each field was read from.
        "layout": _layout_payload(doc_id, draft),
        "approved_at": approved.approved_at.isoformat() if approved else None,
        "exports": _export_check(doc_id, org) if approved else None,
    }


def _export_check(doc_id: str, org: db.Org) -> dict | None:
    try:
        return exports.check(doc_id, org)
    except Exception:  # noqa: BLE001 — opening the document must not fail on an export problem
        log.exception("doc %s: export check failed", doc_id)
        return None


@app.post("/api/documents/{doc_id}/validate")
def validate_draft(doc_id: str, data: dict[str, Any], meta: storage.DocumentMeta = Depends(owned_meta)):
    """Live validation while the reviewer edits — never fails, returns issues."""
    try:
        inv = Invoice.model_validate(data)
    except ValidationError as e:
        return {"issues": _pydantic_issues(e), "duplicates": []}
    return _review(doc_id, inv, meta.org_id)


@app.post("/api/documents/{doc_id}/verify")
def verify_supplier(doc_id: str, data: dict[str, Any], force: bool = False,
                    meta: storage.DocumentMeta = Depends(owned_meta)):
    """Check the supplier of the reviewed values in ARES and the VAT register."""
    if not settings.registry_enabled:
        raise HTTPException(409, "Ověření v registrech je vypnuto (REGISTRY_ENABLED=false)")
    try:
        inv = Invoice.model_validate(data)
    except ValidationError as e:
        return JSONResponse(status_code=422, content={"detail": _pydantic_issues(e)})
    rep = _verify(doc_id, inv, force)
    return {"registry": rep.model_dump(mode="json") if rep else None, **_review(doc_id, inv, meta.org_id)}


@app.put("/api/documents/{doc_id}/draft")
def save_draft(doc_id: str, data: dict[str, Any], meta: storage.DocumentMeta = Depends(owned_meta)):
    if meta.status == "approved":
        raise HTTPException(409, "Dokument je již schválen")
    _not_busy(meta)
    try:
        inv = Invoice.model_validate(data)
    except ValidationError as e:
        return JSONResponse(status_code=422, content={"detail": _pydantic_issues(e)})
    storage.save_draft(doc_id, inv)
    summary.refresh(doc_id)
    return {"ok": True}


@app.post("/api/documents/{doc_id}/approve")
def approve(doc_id: str, data: dict[str, Any], background: BackgroundTasks,
            meta: storage.DocumentMeta = Depends(owned_meta), user: db.User = Depends(auth.current_user)):
    _not_busy(meta)
    try:
        inv = Invoice.model_validate(data)
    except ValidationError as e:
        return JSONResponse(status_code=422, content={"detail": _pydantic_issues(e)})
    rep = storage.load_registry(doc_id)
    if settings.registry_enabled and not registry.is_current(rep, inv):
        rep = _verify(doc_id, inv)  # the reviewer changed IČO/DIČ; usually answered from the cache
    env = ExportEnvelope(
        document_id=doc_id,
        source_filename=meta.source_filename,
        approved_at=datetime.now(timezone.utc),
        extraction=meta.extraction,
        supplier_check=registry.supplier_check(rep, inv),
        invoice=inv,
    )
    storage.save_draft(doc_id, inv)
    storage.save_approved(env)
    meta = storage.update_meta(doc_id, status="approved", approved_by=user.email)
    summary.refresh(doc_id)
    log.info("doc %s: approved by user %s", doc_id, user.id)
    llm_output = storage.load_llm_output(doc_id)
    if meta.langsmith_run_id and llm_output:
        background.add_task(tracing.send_correction_feedback, meta.langsmith_run_id, llm_output, inv)
    return {"ok": True, "warnings": _review(doc_id, inv, meta.org_id)["issues"]}


@app.post("/api/documents/{doc_id}/reopen")
def reopen(doc_id: str, meta: storage.DocumentMeta = Depends(owned_meta)):
    if meta.status != "approved":
        raise HTTPException(409, "Dokument není schválen")
    storage.update_meta(doc_id, status="parsed")
    summary.refresh(doc_id)
    return {"ok": True}


@app.get("/api/documents/{doc_id}/file")
def get_file(doc_id: str, meta: storage.DocumentMeta = Depends(owned_meta)):
    return FileResponse(
        storage.original_path(meta),
        media_type=MEDIA_TYPES[meta.ext],
        content_disposition_type="inline",
        filename=f"original.{meta.ext}",
    )


@app.get("/api/documents/{doc_id}/pages/{page_no}")
def get_page(doc_id: str, page_no: int, meta: storage.DocumentMeta = Depends(owned_meta)):
    """Page preview matching the layout boxes: rendered pages for PDFs, the original for images."""
    if meta.ext == "pdf":
        path, media_type = storage.page_image_path(doc_id, page_no), "image/webp"
    else:
        path, media_type = storage.original_path(meta), MEDIA_TYPES[meta.ext]
    if (meta.ext != "pdf" and page_no != 1) or not path.is_file():
        raise HTTPException(404, "Stránka nenalezena")
    return FileResponse(path, media_type=media_type)


@app.get("/api/documents/{doc_id}/export")
def export(doc_id: str, format: exports.Format = "json", meta: storage.DocumentMeta = Depends(owned_meta),
           org: db.Org = Depends(auth.current_org)):
    if meta.status != "approved":
        raise HTTPException(409, "Export je možný až po schválení")
    try:
        data = exports.render(doc_id, format, org)
    except ExportError as e:
        return JSONResponse(status_code=422, content={"detail": [i.model_dump() for i in e.issues]})
    exports.mark_exported([doc_id], format)
    return Response(data, media_type=exports.MEDIA_TYPES[format],
                    headers={"Content-Disposition": exports.content_disposition(exports.filename(meta, format))})


class BulkExportRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    format: exports.Format
    skip_invalid: bool = False


@app.post("/api/export")
def export_many(req: BulkExportRequest, org: db.Org = Depends(auth.current_org)):
    """Approved documents of the company as a zip (JSON, ISDOC) or one Pohoda dataPack."""
    try:
        data, name, media_type, skipped = exports.render_many(req.ids, req.format, org, req.skip_invalid)
    except exports.BulkExportError as e:
        return JSONResponse(status_code=422, content={"detail": e.problems})
    skipped_ids = {p["id"] for p in skipped}
    exports.mark_exported([i for i in dict.fromkeys(req.ids) if i not in skipped_ids], req.format)
    return Response(data, media_type=media_type, headers={
        "Content-Disposition": exports.content_disposition(name), "X-Skipped-Documents": str(len(skipped))})


@app.delete("/api/documents/{doc_id}", status_code=204)
def delete_document(doc_id: str, meta: storage.DocumentMeta = Depends(owned_meta)):
    # A waiting job is dropped; a running one would write into the deleted folder.
    if meta.status in storage.BUSY and not processing_queue.cancel(doc_id) and processing_queue.position(doc_id) is not None:
        raise HTTPException(409, "Dokument se právě zpracovává")
    storage.delete(doc_id)
    log.info("doc %s: deleted", doc_id)


app.mount("/", StaticFiles(directory=BASE_DIR / "static", html=True), name="static")
