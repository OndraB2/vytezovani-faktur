"""Exports of approved invoices: the stored JSON, ISDOC and Pohoda XML; one or many at once.

Generated on request from approved.json (and the stored registry report), never kept: the client
company's settings or the registry state may change after approval.
"""

import io
import re
import zipfile
from datetime import datetime
from typing import Literal
from urllib.parse import quote

from . import db, export_isdoc, export_pohoda, storage
from .accounting import ExportError, View, build_view, own_company
from .validation import Issue

Format = Literal["json", "isdoc", "pohoda"]
EXTENSIONS = {"json": ".json", "isdoc": ".isdoc", "pohoda": ".pohoda.xml"}
MEDIA_TYPES = {"json": "application/json", "isdoc": "application/xml", "pohoda": "application/xml"}


class BulkExportError(Exception):
    def __init__(self, problems: list[dict]):
        super().__init__(f"{len(problems)} dokumentů nelze exportovat")
        self.problems = problems


def safe_stem(filename: str) -> str:
    """A file name stem safe inside a zip and in Content-Disposition (the name comes from the uploader)."""
    base = re.split(r"[\\/]", filename)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", stem).strip(" .")
    return stem[:100] or "faktura"


def content_disposition(filename: str) -> str:
    ascii_name = filename.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def _view(doc_id: str, org: db.Org | None) -> View:
    env = storage.load_approved(doc_id)
    if env is None:
        raise ExportError([Issue(field="status", level="error", message="Export je možný až po schválení")])
    return build_view(env, storage.load_registry(doc_id), own_company(org))


def _pohoda(views: list[View], org: db.Org | None) -> bytes:
    if org is None:
        return export_pohoda.render(views)
    return export_pohoda.render(views, encoding=org.pohoda_encoding, own_ico=org.ico, items=org.pohoda_items,
                                accounting=org.pohoda_accounting, bank_account=org.pohoda_bank_account)


def render(doc_id: str, fmt: Format, org: db.Org | None) -> bytes:
    """Raises ExportError when the invoice lacks what the format needs. `org` owns the document."""
    if fmt == "json":
        return storage.approved_path(doc_id).read_bytes()
    view = _view(doc_id, org)
    return export_isdoc.render(view) if fmt == "isdoc" else _pohoda([view], org)


def check(doc_id: str, org: db.Org | None) -> dict[str, dict]:
    """Per XML format: what blocks the export (errors) and what the reviewer should know (warnings)."""
    out = {}
    for fmt in ("isdoc", "pohoda"):
        try:
            view = _view(doc_id, org)
            export_isdoc.render(view) if fmt == "isdoc" else _pohoda([view], org)
            out[fmt] = {"errors": [], "warnings": [i.model_dump() for i in view.warnings]}
        except ExportError as e:
            out[fmt] = {"errors": [i.model_dump() for i in e.issues], "warnings": []}
    return out


def filename(meta: storage.DocumentMeta, fmt: Format) -> str:
    return safe_stem(meta.source_filename) + EXTENSIONS[fmt]


def _unique(stem: str, ext: str, taken: set[str]) -> str:
    candidate, n = stem + ext, 2
    while candidate in taken:  # two uploads named faktura.pdf
        candidate = f"{stem}-{n}{ext}"
        n += 1
    taken.add(candidate)
    return candidate


def render_many(ids: list[str], fmt: Format, org: db.Org,
                skip_invalid: bool = False) -> tuple[bytes, str, str, list[dict]]:
    """A zip of files (JSON, ISDOC) or one Pohoda dataPack of the company's documents. Returns
    (content, filename, media type, skipped documents); raises BulkExportError listing the problems
    unless skip_invalid. Another company's document is reported as not found, like a missing one."""
    ids = list(dict.fromkeys(ids))
    ok: list[tuple[storage.DocumentMeta, View | None]] = []
    problems = []
    for doc_id in ids:
        meta = storage.load_meta(doc_id) if storage.exists(doc_id) else None
        if meta is None or meta.org_id != org.id:
            problems.append({"id": doc_id, "source_filename": None, "message": "Dokument nenalezen"})
            continue
        if meta.status != "approved":
            problems.append({"id": doc_id, "source_filename": meta.source_filename, "message": "Dokument není schválen"})
            continue
        try:
            ok.append((meta, None if fmt == "json" else _view(doc_id, org)))
        except ExportError as e:
            problems.append({"id": doc_id, "source_filename": meta.source_filename, "message": str(e)})
    if problems and (not skip_invalid or not ok):
        raise BulkExportError(problems)
    stamp = f"{datetime.now():%Y%m%d-%H%M}"
    if fmt == "pohoda":
        return _pohoda([v for _, v in ok], org), f"pohoda-prijate-faktury-{stamp}.xml", MEDIA_TYPES[fmt], problems
    buf, taken = io.BytesIO(), set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for meta, view in ok:
            data = storage.approved_path(meta.id).read_bytes() if fmt == "json" else export_isdoc.render(view)
            z.writestr(_unique(safe_stem(meta.source_filename), EXTENSIONS[fmt], taken), data)
    return buf.getvalue(), f"faktury-{fmt}-{stamp}.zip", "application/zip", problems


def mark_exported(doc_ids: list[str], fmt: Format) -> None:
    now = datetime.now().astimezone()
    for doc_id in doc_ids:
        storage.record_export(doc_id, fmt, now)
