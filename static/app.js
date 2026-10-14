"use strict";

const $ = (sel) => document.querySelector(sel);
const FIELDS = [
  "supplier_name", "supplier_ico", "supplier_dic", "supplier_address", "supplier_bank_account", "supplier_iban",
  "buyer_name", "buyer_ico", "buyer_dic", "invoice_number", "variable_symbol", "issue_date", "taxable_supply_date",
  "due_date", "subtotal", "vat_rate", "vat_amount", "total_amount", "currency",
];
const NUM_FIELDS = new Set([
  "subtotal", "vat_amount", "total_amount", "quantity", "unit_price", "vat_rate", "total", "rate", "base", "vat",
]);
// Tables of the form: list field -> its rows, row template, message line and label of one row.
const LISTS = {
  vat_breakdown: { body: "#vat-body", template: "#vat-row", msg: "#vat-msg", label: "Sazba" },
  line_items: { body: "#items-body", template: "#item-row", msg: "#items-msg", label: "Položka" },
};
const STATUS_LABELS = {
  uploaded: "Nahráno", queued: "Ve frontě", processing: "Zpracovává se…", parsed: "Čeká na kontrolu",
  approved: "Schváleno", failed: "Chyba zpracování",
};
const isBusy = (status) => ["uploaded", "queued", "processing"].includes(status);
const FILTERS = {
  all: () => true,
  review: (d) => d.status === "parsed",
  queue: (d) => isBusy(d.status),
  approved: (d) => d.status === "approved",
  unexported: (d) => d.status === "approved" && !Object.keys(d.exports || {}).length,
  failed: (d) => d.status === "failed",
};
const REGISTRY_FLAGS = {
  unreliable_payer: ["Nespolehlivý plátce", "err"],
  account_not_published: ["Nezveřejněný účet", "warn"],
  ares_not_found: ["Není v ARES", "warn"],
};

const state = {
  me: null, config: null, docId: null, doc: null, pollTimer: null, validateTimer: null, verifyTimer: null,
  layout: null, previewKey: null, boxes: null, selected: null, zoom: 1,
  docs: [], filter: "all", search: "", checked: new Set(), listTimer: null,
  dirty: false, registry: null, verifying: false, reqSeq: 0,
};

// Per-viewer conveniences only; the app works without them.
const prefs = {
  get(k, fallback) { try { return localStorage.getItem(k) ?? fallback; } catch { return fallback; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private window */ } },
};

// --- API ---------------------------------------------------------------------

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw apiError(res, body);
  return body;
}
// The session ended (logout elsewhere, expiry, password reset): log in again, then back to this document.
function toLogin() {
  const id = location.hash.slice(1);
  location.replace(`/login.html${id ? `?next=${encodeURIComponent(id)}` : ""}`);
}
function apiError(res, body) {
  if (res.status === 401) toLogin();
  const err = new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${res.status}`);
  err.status = res.status;
  err.body = body;
  return err;
}
const jsonOpts = (method, data) => ({
  method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
});

// --- UI helpers --------------------------------------------------------------

let toastTimer;
function toast(msg, isError = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isError ? " error" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), isError ? 6000 : 3000);
}

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text != null) e.textContent = text;
  return e;
}

const czDate = (iso) => (iso ? new Date(`${iso.slice(0, 10)}T00:00:00`).toLocaleDateString("cs-CZ") : "");
const czAmount = (v, currency) =>
  v == null ? "" : `${Number(v).toLocaleString("cs-CZ", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${currency || ""}`.trim();

const CLOUD_PROVIDERS = { openai: "OpenAI", groq: "Groq" };

function confirmCloud(provider) {
  const name = CLOUD_PROVIDERS[provider];
  const ls = state.config?.langsmith_enabled ? " a pro monitoring do LangSmith" : "";
  return confirm(
    `Zvolili jste ${name} (cloud).\n\nRozpoznaný text faktury bude odeslán na servery ${name}${ls}. ` +
    "Originální soubor se neodesílá.\n\nPokračovat?"
  );
}

function selectedProvider() {
  const provider = $("#provider-select").value;
  // The company's contract may cover the cloud already; then there is nothing to ask.
  const ask = provider in CLOUD_PROVIDERS && !state.config?.cloud_consent;
  if (ask && !confirmCloud(provider)) return null;
  return { provider, cloud_consent: ask };
}

// --- Document list -----------------------------------------------------------

async function refreshList() {
  clearTimeout(state.listTimer);
  try {
    state.docs = await api("/api/documents");
  } catch {
    return;
  }
  renderList();
  // While something is queued, the list follows the queue.
  if (state.docs.some((d) => isBusy(d.status))) state.listTimer = setTimeout(refreshList, 2000);
}

function matchesSearch(d) {
  const q = state.search.trim().toLowerCase();
  if (!q) return true;
  const s = d.summary || {};
  return [d.source_filename, s.supplier_name, s.invoice_number, s.supplier_ico].join(" ").toLowerCase().includes(q);
}

const visibleDocs = () => state.docs.filter((d) => FILTERS[state.filter](d) && matchesSearch(d));

function renderList() {
  const list = $("#doc-list");
  const visible = visibleDocs();
  const rows = new Map([...list.querySelectorAll(".doc-row")].map((li) => [li.dataset.id, li]));
  list.querySelector(".doc-empty")?.remove();
  // Keyed update: rows are reused, so polling doesn't reset checkboxes or scrolling.
  for (const d of visible) {
    let li = rows.get(d.id);
    rows.delete(d.id);
    if (!li) {
      li = $("#doc-row").content.firstElementChild.cloneNode(true);
      li.dataset.id = d.id;
      li.querySelector(".doc-link").href = `#${d.id}`;
    }
    fillRow(li, d);
    list.append(li);
  }
  for (const li of rows.values()) li.remove();
  if (!visible.length) list.append(el("li", "doc-empty muted", state.docs.length ? "Nic neodpovídá filtru" : "Zatím žádné dokumenty"));

  for (const btn of document.querySelectorAll("#doc-filters [data-filter]")) {
    const n = state.docs.filter(FILTERS[btn.dataset.filter]).length;
    btn.querySelector(".count").textContent = n ? n : "";
    btn.classList.toggle("active", btn.dataset.filter === state.filter);
  }
  const queued = state.docs.filter((d) => d.status === "queued" || d.status === "uploaded").length;
  const running = state.docs.filter((d) => d.status === "processing").length;
  $("#queue-info").textContent = queued || running
    ? [running && `zpracovává se ${running}`, queued && `ve frontě ${queued}`].filter(Boolean).join(" · ")
    : "";
  for (const id of state.checked) {
    if (state.docs.find((d) => d.id === id)?.status !== "approved") state.checked.delete(id);
  }
  renderBulkBar();
  markActive();
}

function fillRow(li, d) {
  const s = d.summary || {};
  li.querySelector(".doc-supplier").textContent = s.supplier_name || d.source_filename;
  li.querySelector(".doc-total").textContent = czAmount(s.total_amount, s.currency);
  li.querySelector(".doc-sub").textContent =
    [s.invoice_number, czDate(s.issue_date), s.supplier_name ? d.source_filename : null].filter(Boolean).join(" · ");
  const badges = li.querySelector(".doc-badges");
  badges.replaceChildren();
  const badge = (text, cls = "", title = "") => {
    const b = el("span", `badge ${cls}`, text);
    if (title) b.title = title;
    badges.append(b);
  };
  if (d.status === "processing") badge("Zpracovává se…", "busy");
  else if (isBusy(d.status)) badge(d.queue_position ? `Ve frontě #${d.queue_position}` : "Ve frontě", "busy");
  else if (d.status === "failed") badge("Chyba", "err", d.error || "");
  else if (d.status === "approved") badge("Schváleno", "ok");
  else badge("Ke kontrole");
  if (d.status === "parsed") {
    if (s.errors) badge(`${s.errors} ${s.errors === 1 ? "chyba" : s.errors < 5 ? "chyby" : "chyb"}`, "err");
    if (s.warnings) badge(`${s.warnings} upoz.`, "warn", "Upozornění k ověření");
    if (s.confidence != null) badge(pct(s.confidence), `conf ${confLevel(s.confidence)}`, "Průměrná jistota AI");
  }
  for (const f of s.registry_flags || []) badge(...(REGISTRY_FLAGS[f] || [f, "warn"]));
  if (d.duplicates?.length) badge("Duplicita", "warn", "Stejné číslo faktury od tohoto dodavatele má i jiný dokument");
  const exported = Object.values(d.exports || {}).sort().pop();
  if (exported) {
    const changed = s.approved_at && new Date(s.approved_at) > new Date(exported);
    badge(changed ? "Změněno po exportu" : "Exportováno", changed ? "warn" : "muted");
  }
  const check = li.querySelector(".doc-check");
  check.disabled = d.status !== "approved";
  check.checked = state.checked.has(d.id);
}

let scrolledTo = null;
function markActive() {
  for (const li of document.querySelectorAll("#doc-list .doc-row")) {
    const active = li.dataset.id === state.docId;
    li.classList.toggle("active", active);
    if (active) li.setAttribute("aria-current", "true");
    else li.removeAttribute("aria-current");
  }
  // Only when another document is opened: polling must not pull the list away from where the user scrolled.
  const row = document.querySelector("#doc-list .doc-row.active");
  if (row && scrolledTo !== state.docId) {
    row.scrollIntoView({ block: "nearest" });
    scrolledTo = state.docId;
  }
}

function renderBulkBar() {
  const approved = visibleDocs().filter((d) => d.status === "approved");
  const n = state.checked.size;
  $("#checked-count").textContent = n ? `Vybráno ${n}` : "Vybrat schválené";
  $("#check-all").checked = !!approved.length && approved.every((d) => state.checked.has(d.id));
  $("#check-all").disabled = !approved.length;
  $("#btn-bulk-export").disabled = !n;
}

function neighbour(step) {
  const docs = visibleDocs();
  const i = docs.findIndex((d) => d.id === state.docId);
  const next = i === -1 ? docs[step > 0 ? 0 : docs.length - 1] : docs[i + step];
  return next?.id ?? null;
}

function nextToReview() {
  // In list order after the current document, wrapping around; the filter is kept when it has some.
  const pool = visibleDocs().some((d) => d.status === "parsed") ? visibleDocs() : state.docs;
  const i = pool.findIndex((d) => d.id === state.docId);
  const order = [...pool.slice(i + 1), ...pool.slice(0, Math.max(i, 0))];
  return order.find((d) => d.status === "parsed" && d.id !== state.docId)?.id ?? null;
}

// --- Navigation ----------------------------------------------------------------

// Unsaved edits are saved before leaving a document; invalid ones need a decision.
async function leaveCurrent() {
  if (!state.dirty) return true;
  if (await saveDraft({ silent: true })) return true;
  if (confirm("Neuložené změny nelze uložit (neplatné hodnoty). Zahodit je?")) {
    state.dirty = false;
    return true;
  }
  return false;
}

async function navigate(id) {
  if (!id || id === state.docId) return;
  if (!(await leaveCurrent())) return;
  document.body.classList.remove("sidebar-open");
  location.hash = id; // a history entry: back and forward work; hashchange opens it
}

window.addEventListener("hashchange", async () => {
  const id = location.hash.slice(1) || null;
  if (id === state.docId) return;
  if (!(await leaveCurrent())) {
    history.replaceState(null, "", state.docId ? `#${state.docId}` : location.pathname);
    return;
  }
  openDoc(id);
});

window.addEventListener("beforeunload", (e) => {
  if (state.dirty) e.preventDefault();
});

// --- Loading a document ------------------------------------------------------

async function openDoc(id, { reloadPreview = true } = {}) {
  clearTimeout(state.pollTimer);
  if (id !== state.docId) {
    selectField(null);
    state.dirty = false;
  }
  state.docId = id;
  markActive();
  if (!id) {
    history.replaceState(null, "", location.pathname);
    $("#workspace").hidden = true;
    $("#empty-state").hidden = false;
    Object.assign(state, { layout: null, previewKey: null, boxes: null, doc: null, registry: null });
    return;
  }
  if (location.hash.slice(1) !== id) history.replaceState(null, "", `#${id}`);
  let doc;
  try {
    doc = await api(`/api/documents/${id}`);
  } catch (e) {
    toast(e.message, true);
    return openDoc(null);
  }
  if (state.docId !== id) return; // another document was opened meanwhile
  state.doc = doc;
  state.layout = doc.layout;
  state.registry = doc.registry;
  $("#empty-state").hidden = true;
  $("#workspace").hidden = false;
  renderPreview(doc, reloadPreview);
  renderDoc(doc);

  if (isBusy(doc.meta.status)) {
    state.pollTimer = setTimeout(() => openDoc(id, { reloadPreview: false }), 1500);
  } else {
    refreshList();
  }
}

function renderPreview(doc, force) {
  const { meta, layout } = doc;
  // Polling must not reload the pages, but the viewer replaces the plain preview once the layout arrives.
  const key = layout ? `${meta.id}:${layout.pages.length}:${layout.candidates.length}` : `${meta.id}:file`;
  if (!force && key === state.previewKey) return;
  state.previewKey = key;
  const url = `/api/documents/${meta.id}/file`;
  const isPdf = meta.ext === "pdf";
  // Documents without a layout (processing, or extracted before it was kept) show the file itself.
  $("#viewer").hidden = !layout;
  $("#preview-pdf").hidden = !!layout || !isPdf;
  $("#preview-img-wrap").hidden = !!layout || isPdf;
  if (layout) {
    $("#preview-pdf").removeAttribute("src");
    buildViewer(meta, layout);
  } else if (isPdf) {
    $("#preview-pdf").src = url;
  } else {
    $("#preview-pdf").removeAttribute("src");
    $("#preview-img").src = url;
    $("#preview-img-wrap").classList.remove("zoomed");
  }
}

function buildViewer(meta, layout) {
  const pages = $("#pages");
  const pageEls = new Map();
  pages.replaceChildren();
  for (const p of layout.pages) {
    const el = document.createElement("div");
    el.className = "page";
    el.style.aspectRatio = `${p.width} / ${p.height}`;
    const img = document.createElement("img");
    img.src = `/api/documents/${meta.id}/pages/${p.page}`;
    img.alt = `Strana ${p.page}`;
    img.loading = "lazy";
    img.draggable = false;
    el.append(img);
    pages.append(el);
    pageEls.set(p.page, el);
  }
  state.boxes = new Map();
  for (const c of layout.candidates) {
    const [l, t, r, b] = c.bbox;
    const box = document.createElement("div");
    box.className = "box";
    for (const k of Object.keys(c.values)) box.classList.add(`k-${k}`);
    if (/^\d{8}$/.test(c.values.code || "")) box.classList.add("k-ico");
    Object.assign(box.style, {
      left: `${l * 100}%`, top: `${t * 100}%`, width: `${(r - l) * 100}%`, height: `${(b - t) * 100}%`,
    });
    box.dataset.id = c.id;
    pageEls.get(c.page)?.append(box);
    state.boxes.set(c.id, box);
  }
  $("#btn-original").href = `/api/documents/${meta.id}/file`;
  pages.scrollTo(0, 0);
}

function renderDoc(doc) {
  const { meta } = doc;
  $("#doc-name").textContent = meta.source_filename;
  const st = $("#doc-status");
  let label = STATUS_LABELS[meta.status] || meta.status;
  if (meta.extraction) label += ` · ${meta.extraction.provider} / ${meta.extraction.model}`;
  if (doc.approved_at) label += ` · ${new Date(doc.approved_at).toLocaleString("cs-CZ")}`;
  st.textContent = label;
  st.className = "status " + meta.status;

  const processing = isBusy(meta.status);
  $("#processing").hidden = !processing;
  $("#processing-text").textContent = doc.queue_position
    ? `Ve frontě — ${doc.queue_position}. na řadě`
    : "Probíhá rozpoznání textu a vytěžování dat…";
  $("#btn-reextract").disabled = processing;
  $("#btn-delete").disabled = meta.status === "processing";

  const err = $("#error-box");
  err.hidden = !meta.error;
  err.textContent = meta.error || "";

  const form = $("#invoice-form");
  form.hidden = processing || !doc.invoice;
  if (form.hidden) {
    // Don't leave the previous document's / run's confidence on screen while processing.
    $("#confidence-summary").hidden = true;
    $("#duplicate-box").hidden = true;
    selectField(null);
    return;
  }

  fillForm(doc.invoice);
  linkSources();
  $("#raw-text").textContent = doc.markdown || "";
  showIssues(doc.issues); // also refreshes confidence badges
  showDuplicates(doc.duplicates);

  const approved = meta.status === "approved";
  $("#form-fields").disabled = approved;
  $("#btn-save").hidden = approved;
  $("#btn-approve").hidden = approved;
  $("#btn-reopen").hidden = !approved;
  $("#btn-reextract").disabled = approved;
  renderExports(doc);
  renderRegistry();
  if (!approved && registryStale()) scheduleVerify();

  if (state.selected && !state.selected.isConnected) state.selected = null; // item rows were rebuilt
  refreshBoxes();
}

function showDuplicates(dups) {
  const box = $("#duplicate-box");
  box.replaceChildren();
  box.hidden = !dups?.length;
  if (box.hidden) return;
  box.append("Možná duplicita: stejné číslo faktury od tohoto dodavatele má i ");
  dups.forEach((d, i) => {
    if (i) box.append(", ");
    const a = el("a", null, d.source_filename);
    a.href = `#${d.id}`;
    box.append(a, ` (${STATUS_LABELS[d.status] || d.status})`);
  });
}

// --- Form <-> data -----------------------------------------------------------

function fillForm(inv) {
  for (const f of FIELDS) $(`#f-${f}`).value = inv[f] ?? "";
  for (const [list, cfg] of Object.entries(LISTS)) {
    $(cfg.body).replaceChildren();
    for (const row of inv[list] ?? []) addRow(list, row);
  }
  state.dirty = false;
}

function addRow(list, values = {}) {
  const row = $(LISTS[list].template).content.firstElementChild.cloneNode(true);
  for (const input of row.querySelectorAll("input")) input.value = values[input.dataset.k] ?? "";
  $(LISTS[list].body).append(row);
  return row;
}

function normalize(key, value) {
  value = value.trim();
  if (value === "") return null;
  if (NUM_FIELDS.has(key)) return value.replace(/[\s ]/g, "").replace(",", ".");
  return value;
}

function collectForm() {
  const data = {};
  for (const f of FIELDS) data[f] = normalize(f, $(`#f-${f}`).value);
  for (const [list, cfg] of Object.entries(LISTS)) {
    data[list] = [...$(cfg.body).rows].map((row) => {
      const item = {};
      for (const input of row.querySelectorAll("input")) {
        const k = input.dataset.k;
        item[k] = k === "name" ? input.value.trim() : normalize(k, input.value);
      }
      return item;
    });
  }
  return data;
}

// --- Validation display ------------------------------------------------------

function showIssues(issues) {
  document.querySelectorAll(".field").forEach((el) => {
    el.classList.remove("warning", "error");
    el.querySelector(".msg").textContent = "";
  });
  document.querySelectorAll("tbody[data-list] td").forEach((td) => td.classList.remove("warning", "error"));
  const listMsgs = Object.fromEntries(Object.keys(LISTS).map((l) => [l, []]));

  for (const iss of issues) {
    const parts = iss.field.split(".");
    const list = LISTS[parts[0]];
    if (list) {
      const row = parts.length >= 2 ? $(list.body).rows[Number(parts[1])] : null;
      const input = row?.querySelector(`[data-k="${parts[2] || "name"}"]`) || row?.querySelector("input");
      if (input) {
        const td = input.closest("td");
        if (!td.classList.contains("error")) td.classList.add(iss.level);
        input.title = iss.message;
      }
      listMsgs[parts[0]].push(row ? `${list.label} ${Number(parts[1]) + 1}: ${iss.message}` : iss.message);
      continue;
    }
    const el = document.querySelector(`.field[data-field="${parts[0]}"]`);
    if (!el) continue;
    if (!el.classList.contains("error")) {
      el.classList.remove("warning");
      el.classList.add(iss.level);
    }
    const msg = el.querySelector(".msg");
    msg.textContent = msg.textContent ? `${msg.textContent}; ${iss.message}` : iss.message;
  }
  for (const [list, msgs] of Object.entries(listMsgs)) $(LISTS[list].msg).textContent = msgs.join(" · ");
  showConfidence();

  const errors = issues.filter((i) => i.level === "error").length;
  const warnings = issues.length - errors;
  $("#issue-summary").textContent = issues.length
    ? `${errors} chyb, ${warnings} upozornění — zkontrolujte zvýrazněná pole`
    : "Bez nalezených problémů";
}

// --- AI confidence ------------------------------------------------------------

const OCR_GRADES = { excellent: "výborná", good: "dobrá", fair: "průměrná", poor: "špatná" };
const pct = (x) => `${Math.round(x * 100)} %`;
const confLevel = (x) => (x >= 0.9 ? "high" : x >= 0.6 ? "medium" : "low");

function confTooltip(c) {
  const parts = [];
  parts.push(c.model_prob != null
    ? `Jistota modelu: ${pct(c.model_prob)}`
    : "Model neposkytuje pravděpodobnosti — skóre jen z ověření v dokumentu");
  parts.push(c.grounded ? "Hodnota nalezena v textu dokumentu" : "Hodnotu nelze ověřit v rozpoznaném textu — zkontrolujte");
  return parts.join("\n");
}

// Confidence describes the model's output, so it only applies while the value is unedited.
function unchanged(path, current) {
  const parts = path.split(".");
  let v = state.doc?.llm_output;
  for (const p of parts) v = v?.[p];
  return String(v ?? "") === String(current ?? "");
}

function showConfidence() {
  const report = state.doc?.confidence;
  const fields = report?.fields || {};
  const current = collectForm();
  let uncertain = 0;
  let worst = "high";
  const note = (lvl) => {
    if (lvl === "high") return;
    uncertain++;
    if (lvl === "low" || worst === "high") worst = lvl;
  };

  for (const f of FIELDS) {
    const label = document.querySelector(`.field[data-field="${f}"] label`);
    let badge = label.querySelector(".conf");
    const c = fields[f];
    if (!c) { badge?.remove(); continue; }
    if (!badge) {
      badge = document.createElement("span");
      label.append(badge);
    }
    if (unchanged(f, current[f])) {
      const lvl = confLevel(c.score);
      note(lvl);
      badge.className = `conf ${lvl}`;
      badge.textContent = pct(c.score);
      badge.title = confTooltip(c);
    } else {
      badge.className = "conf edited";
      badge.textContent = "upraveno";
      badge.title = "Hodnotu upravil člověk";
    }
  }

  for (const [list, cfg] of Object.entries(LISTS)) {
    [...$(cfg.body).rows].forEach((row, i) => {
      for (const input of row.querySelectorAll("input")) {
        const td = input.closest("td");
        td.classList.remove("conf-medium", "conf-low");
        const path = `${list}.${i}.${input.dataset.k}`;
        const c = fields[path];
        const flagged = td.classList.contains("warning") || td.classList.contains("error");
        if (!c || !unchanged(path, current[list][i]?.[input.dataset.k])) {
          if (!flagged) input.title = "";
          continue;
        }
        const lvl = confLevel(c.score);
        if (lvl !== "high") td.classList.add(`conf-${lvl}`);
        note(lvl);
        if (!flagged) input.title = `${pct(c.score)} — ${confTooltip(c)}`;
      }
    });
  }

  const box = $("#confidence-summary");
  box.hidden = !report;
  if (!report) return;
  box.replaceChildren();
  if (report.overall != null) {
    const b = document.createElement("span");
    // Colour follows the weakest unedited field, so an average can't hide a doubtful value.
    b.className = `conf ${worst}`;
    b.textContent = `Jistota AI ${pct(report.overall)}`;
    b.title = "Průměrná jistota vytěžených polí (pravděpodobnost modelu × ověření v textu dokumentu).\nBarva odpovídá nejméně jistému poli.";
    box.append(b);
  }
  const info = [];
  if (uncertain) info.push(`${uncertain} ${uncertain === 1 ? "hodnota" : uncertain < 5 ? "hodnoty" : "hodnot"} k ověření`);
  if (report.ocr?.grade && OCR_GRADES[report.ocr.grade]) {
    const score = report.ocr.ocr_score ?? report.ocr.mean_score;
    info.push(`kvalita rozpoznání: ${OCR_GRADES[report.ocr.grade]}${score != null ? ` (${pct(score)})` : ""}`);
  }
  if (info.length) {
    const t = document.createElement("span");
    t.className = "muted";
    t.textContent = info.join(" · ");
    box.append(t);
  }
}

// --- Supplier verification (ARES, VAT register) ----------------------------------

const verifiable = (inv) =>
  /^\d{8}$/.test(inv.supplier_ico || "") || /^CZ\d{8,10}$/.test((inv.supplier_dic || "").replace(/\s/g, "").toUpperCase());

function registryStale() {
  if (!state.config?.registry_enabled || !state.doc?.invoice) return false;
  const inv = collectForm();
  const norm = (v) => (v || "").replace(/\s/g, "").toUpperCase() || null;
  const rep = state.registry;
  return verifiable(inv) && (!rep || rep.ico !== norm(inv.supplier_ico) || rep.dic !== norm(inv.supplier_dic));
}

function scheduleVerify(force = false) {
  if (!state.config?.registry_enabled || readOnly()) return;
  clearTimeout(state.verifyTimer);
  state.verifyTimer = setTimeout(() => verifyNow(force), force ? 0 : 800);
}

async function verifyNow(force = false) {
  const docId = state.docId;
  const inv = collectForm();
  if (!docId || (!force && !verifiable(inv))) return;
  const seq = ++state.reqSeq;
  state.verifying = true;
  renderRegistry();
  try {
    const r = await api(`/api/documents/${docId}/verify${force ? "?force=true" : ""}`, jsonOpts("POST", inv));
    if (state.docId !== docId) return;
    state.registry = r.registry;
    // A newer validation may have been sent meanwhile: validate again instead of showing stale issues.
    if (seq === state.reqSeq) {
      showIssues(r.issues);
      showDuplicates(r.duplicates);
    } else {
      scheduleValidate();
    }
  } catch (e) {
    if (e.status !== 422) toast(e.message, true);
  } finally {
    state.verifying = false;
    renderRegistry();
  }
}

function renderRegistry() {
  const box = $("#registry");
  box.hidden = !state.config?.registry_enabled || !state.doc?.invoice;
  if (box.hidden) return;
  box.replaceChildren();
  const rep = state.registry;
  const line = (label, text, cls = "") => {
    const p = el("div", `reg-line ${cls}`);
    p.append(el("span", "reg-label", label), text instanceof Node ? text : document.createTextNode(text));
    box.append(p);
    return p;
  };
  const button = (text, onClick) => {
    const b = el("button", "btn small", text);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  };
  if (state.verifying) {
    line("Registry", "Ověřuji dodavatele v ARES a registru plátců DPH…", "muted");
    return;
  }
  if (!rep) {
    const p = line("Registry", verifiable(collectForm()) ? "Dodavatel zatím nebyl ověřen " : "Ověřit lze české IČO nebo DIČ ", "muted");
    if (!readOnly() && verifiable(collectForm())) p.append(button("Ověřit", () => verifyNow(true)));
    return;
  }
  const a = rep.ares;
  if (rep.ares_status === "ok" && a) {
    const text = el("span", null, [a.name, a.address, a.dic && `DIČ ${a.dic}`].filter(Boolean).join(", "));
    const p = line("ARES", text, a.dissolved ? "err" : "");
    if (!readOnly()) {
      p.append(" ", button("Převzít název a adresu", () => {
        for (const [f, v] of [["supplier_name", a.name], ["supplier_address", a.address]]) {
          const input = $(`#f-${f}`);
          if (!v || input.value === v) continue;
          input.value = v;
          sourceOf.delete(input);
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
        refreshBoxes();
      }));
    }
  } else {
    line("ARES", { not_found: "IČO nebylo nalezeno", error: "nedostupný — zkuste později", skipped: "neověřováno" }[rep.ares_status],
      rep.ares_status === "not_found" ? "warn" : "muted");
  }
  if (rep.vat_status === "ok") {
    const payers = rep.vat.filter((p) => p.status !== "NENALEZEN");
    const bad = payers.find((p) => p.status === "ANO");
    const accounts = payers.flatMap((p) => p.accounts.filter((u) => !u.published_until));
    const text = bad
      ? `NESPOLEHLIVÝ PLÁTCE${bad.unreliable_since ? ` od ${czDate(bad.unreliable_since)}` : ""}`
      : payers.length ? "spolehlivý plátce DPH" : "není v registru plátců DPH";
    const p = line("Registr DPH", text, bad ? "err" : payers.length ? "ok" : "warn");
    if (accounts.length) {
      const d = el("details", "reg-accounts");
      d.append(el("summary", null, `zveřejněné účty (${accounts.length})`));
      const ul = el("ul");
      for (const u of accounts) {
        ul.append(el("li", null, u.number ? `${u.prefix ? `${u.prefix}-` : ""}${u.number}/${u.bank_code}` : u.other));
      }
      d.append(ul);
      p.append(" ", d);
    }
  } else if (rep.vat_status !== "skipped") {
    line("Registr DPH", "nedostupný — zkuste později", "muted");
  }
  const foot = line("", `Ověřeno ${new Date(rep.checked_at).toLocaleString("cs-CZ")}`, "muted");
  if (rep.error) foot.append(` · ${rep.error}`);
  if (!readOnly()) foot.append(" ", button("Ověřit znovu", () => verifyNow(true)));
}

// --- Values on the document ----------------------------------------------------

const FIELD_KINDS = {
  supplier_ico: "ico", buyer_ico: "ico", supplier_dic: "code", buyer_dic: "code", invoice_number: "code",
  variable_symbol: "code", currency: "currency", issue_date: "date", taxable_supply_date: "date", due_date: "date",
  supplier_bank_account: "account", supplier_iban: "iban",
  supplier_name: "text", buyer_name: "text", supplier_address: "text", name: "text",
}; // all other fields hold amounts
const sourceOf = new WeakMap(); // input -> id of the box its value was read from (per element: rows can be removed)
const readOnly = () => $("#form-fields").disabled;

function fieldPath(input) {
  const field = input.closest(".field")?.dataset.field;
  if (field) return field;
  const row = input.closest("tbody[data-list] tr");
  return row && input.dataset.k ? `${row.parentElement.dataset.list}.${row.sectionRowIndex}.${input.dataset.k}` : null;
}
const fieldKind = (input) => FIELD_KINDS[fieldPath(input).split(".").pop()] || "amount";
const fieldInputs = () => [...$("#form-fields").querySelectorAll("input")].filter(fieldPath);

function fieldLabel(input) {
  const field = input.closest(".field");
  if (field) return field.querySelector("label").firstChild.textContent.trim();
  const row = input.closest("tr");
  return `${LISTS[row.parentElement.dataset.list].label} ${row.sectionRowIndex + 1}: ${input.getAttribute("aria-label")}`;
}

// The value a box gives a field of this kind, formatted like the server's JSON (dates ISO, "35090").
function candidateValue(c, kind) {
  if (kind === "ico") return /^\d{8}$/.test(c.values.code || "") ? c.values.code : null;
  return c.values[kind] ?? null;
}

function sameValue(kind, typed, value) {
  if (value == null || typed.trim() === "") return false;
  if (kind === "amount") return Number(normalize("total", typed)) === Number(value);
  return typed.trim().toUpperCase() === value.toUpperCase();
}

function linkSources() {
  const sources = state.layout?.sources || {};
  for (const input of fieldInputs()) {
    const id = sources[fieldPath(input)];
    if (id != null) sourceOf.set(input, id);
    else sourceOf.delete(input);
  }
}

function refreshBoxes() {
  if (!state.layout || !state.boxes) return;
  const fields = new Map(); // box id -> inputs whose value was read there
  for (const input of fieldInputs()) {
    const id = sourceOf.get(input);
    if (id != null) fields.set(id, [...(fields.get(id) || []), input]);
  }
  const sel = state.selected;
  const selId = sel ? sourceOf.get(sel) : undefined;
  // While a field is selected, CSS shows only the values that fit it.
  if (sel && !readOnly()) $("#pages").dataset.pick = fieldKind(sel);
  else delete $("#pages").dataset.pick;
  for (const [id, box] of state.boxes) {
    const inputs = fields.get(id);
    box.classList.toggle("mapped", !!inputs);
    box.classList.toggle("selected", id === selId);
    box.title = inputs ? inputs.map(fieldLabel).join(", ") : "";
  }
  startArrow();
}

function selectField(input) {
  state.selected = input;
  refreshBoxes();
  if (input) scrollToBox(sourceOf.get(input));
}

function scrollToBox(id) {
  const box = id != null && state.boxes?.get(id);
  if (!box || $("#viewer").hidden) return;
  const pages = $("#pages");
  const v = pages.getBoundingClientRect();
  const b = box.getBoundingClientRect();
  const dy = b.top < v.top + 24 || b.bottom > v.bottom - 24 ? b.top - v.top - (v.height - b.height) / 2 : 0;
  const dx = b.left < v.left || b.right > v.right ? b.left - v.left - (v.width - b.width) / 2 : 0;
  // Only the viewer scrolls; scrollIntoView would also move the page in the stacked layout.
  if (dx || dy) pages.scrollBy({ left: dx, top: dy, behavior: "smooth" });
}

function applyCandidate(input, c, value) {
  input.value = value;
  sourceOf.set(input, c.id);
  // Untrusted and bubbling: validation and confidence badges react, the new source is kept.
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.focus({ preventScroll: true });
  refreshBoxes();
}

let arrowFrame = 0;
function startArrow() {
  if (!arrowFrame) arrowFrame = requestAnimationFrame(drawArrow);
}

function drawArrow() {
  arrowFrame = 0;
  const path = $("#link-path");
  const input = state.selected;
  const box = input?.isConnected && state.boxes?.get(sourceOf.get(input));
  // Side by side only: stacked on narrow screens the highlighted box speaks for itself.
  if (!box || $("#viewer").hidden || matchMedia("(max-width: 900px)").matches) {
    path.setAttribute("hidden", "");
    return;
  }
  const a = input.getBoundingClientRect();
  const b = box.getBoundingClientRect();
  const view = $("#pages").getBoundingClientRect();
  const visible = (r, c) => r.width > 0 && r.bottom > c.top && r.top < c.bottom && r.right > c.left && r.left < c.right;
  if (visible(a, $(".panel").getBoundingClientRect()) && visible(b, view)) {
    const x1 = a.left - 6, y1 = a.top + a.height / 2;
    const x2 = Math.min(b.right, view.right) + 2, y2 = b.top + b.height / 2;
    const bend = Math.max(30, (x1 - x2) / 2);
    path.setAttribute("d", `M${x1},${y1} C${x1 - bend},${y1} ${x2 + bend},${y2} ${x2},${y2}`);
    path.removeAttribute("hidden");
  } else {
    path.setAttribute("hidden", "");
  }
  arrowFrame = requestAnimationFrame(drawArrow); // follow scrolling, zoom and resizing while selected
}

function scheduleValidate() {
  clearTimeout(state.validateTimer);
  state.validateTimer = setTimeout(async () => {
    const docId = state.docId;
    if (!docId) return;
    const seq = ++state.reqSeq;
    try {
      const { issues, duplicates } = await api(`/api/documents/${docId}/validate`, jsonOpts("POST", collectForm()));
      if (seq !== state.reqSeq || docId !== state.docId) return; // a newer answer is on its way
      showIssues(issues);
      showDuplicates(duplicates);
    } catch { /* live validation is best-effort */ }
  }, 400);
}

// --- Actions -----------------------------------------------------------------

async function uploadFiles(fileList) {
  const files = [...fileList];
  if (!files.length) return;
  const choice = selectedProvider(); // one consent for the whole batch
  if (!choice) return;
  const failed = [];
  let first = null;
  for (const file of files) {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("provider", choice.provider);
    fd.append("cloud_consent", choice.cloud_consent);
    try {
      const meta = await api("/api/documents", { method: "POST", body: fd });
      first ??= meta.id;
    } catch (e) {
      failed.push(`${file.name}: ${e.message}`);
    }
  }
  await refreshList();
  const ok = files.length - failed.length;
  if (failed.length) toast(`Nahráno ${ok} z ${files.length}. ${failed.join("; ")}`, true);
  else if (files.length > 1) toast(`Nahráno ${ok} souborů — zpracovávají se postupně ve frontě`);
  // The reviewer keeps working on the open document; the new ones wait in the list.
  if (first && !state.docId) navigate(first);
}

async function handleUnprocessable(e) {
  if (e.status === 422 && Array.isArray(e.body?.detail)) {
    showIssues(e.body.detail);
    toast("Některé hodnoty nejsou platné — opravte zvýrazněná pole", true);
  } else {
    toast(e.message, true);
  }
}

const canEdit = () => !!state.docId && !$("#invoice-form").hidden && !readOnly();

async function saveDraft({ silent = false } = {}) {
  if (!canEdit()) return true;
  try {
    await api(`/api/documents/${state.docId}/draft`, jsonOpts("PUT", collectForm()));
    state.dirty = false;
    if (!silent) toast("Rozpracovaná data uložena");
    refreshList();
    return true;
  } catch (e) {
    if (!silent) handleUnprocessable(e);
    return false;
  }
}

let approving = false;
async function approveCurrent() {
  if (!canEdit() || approving) return;
  const hasErrors = document.querySelector(".field.error, tbody[data-list] td.error");
  if (hasErrors && !confirm("Některá pole obsahují chyby. Opravdu schválit?")) return;
  approving = true;
  try {
    await api(`/api/documents/${state.docId}/approve`, jsonOpts("POST", collectForm()));
    state.dirty = false;
    toast("Faktura schválena — export je připraven ke stažení");
    await openDoc(state.docId, { reloadPreview: false });
    if ($("#opt-auto-next").checked) navigate(nextToReview());
  } catch (err) {
    handleUnprocessable(err);
  } finally {
    approving = false;
  }
}

function filenameFrom(disposition) {
  const utf = /filename\*=UTF-8''([^;]+)/i.exec(disposition || "");
  if (utf) return decodeURIComponent(utf[1]);
  return /filename="([^"]+)"/i.exec(disposition || "")?.[1];
}

async function download(url, opts) {
  const res = await fetch(url, opts);
  if (!res.ok) throw apiError(res, await res.json().catch(() => null));
  const blob = await res.blob();
  const a = el("a");
  a.href = URL.createObjectURL(blob);
  a.download = filenameFrom(res.headers.get("Content-Disposition")) || "export";
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10_000);
  return res;
}

const FORMAT_LABELS = { isdoc: "ISDOC", pohoda: "Pohoda XML", json: "JSON" };

function renderExports(doc) {
  const approved = doc.meta.status === "approved";
  $("#export-group").hidden = !approved;
  const notes = $("#export-notes");
  notes.replaceChildren();
  notes.hidden = true;
  if (!approved) return;
  const checks = doc.exports || {};
  for (const btn of document.querySelectorAll("#export-group [data-export]")) {
    const c = checks[btn.dataset.export];
    btn.disabled = !!c?.errors.length;
    btn.title = c?.errors.length ? c.errors.map((i) => i.message).join("\n") : "";
  }
  // One line per message, with the formats it concerns.
  const messages = new Map();
  for (const [fmt, c] of Object.entries(checks)) {
    for (const i of [...c.errors, ...c.warnings]) {
      const key = `${i.level}|${i.message}`;
      messages.set(key, [...(messages.get(key) || []), FORMAT_LABELS[fmt]]);
    }
  }
  for (const [key, fmts] of messages) {
    const [level, message] = key.split("|");
    notes.append(el("div", level === "error" ? "err" : "warn", `${fmts.join(", ")}: ${message}`));
  }
  notes.hidden = !messages.size;
}

function exportProblems(e) {
  return e.status === 422 && Array.isArray(e.body?.detail) ? e.body.detail : null;
}

$("#export-group").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-export]");
  if (!btn || !state.docId) return;
  try {
    await download(`/api/documents/${state.docId}/export?format=${btn.dataset.export}`);
    refreshList();
  } catch (err) {
    const problems = exportProblems(err);
    toast(problems ? problems.map((p) => p.message).join("; ") : err.message, true);
  }
});

$("#btn-bulk-export").addEventListener("click", async () => {
  const ids = [...state.checked];
  const format = $("#bulk-format").value;
  const run = (skip) => download("/api/export", jsonOpts("POST", { ids, format, skip_invalid: skip }));
  try {
    await run(false);
    toast(`Exportováno ${ids.length} ${ids.length === 1 ? "dokument" : ids.length < 5 ? "dokumenty" : "dokumentů"}`);
  } catch (err) {
    const problems = exportProblems(err);
    if (!problems) return toast(err.message, true);
    const rest = ids.length - problems.length;
    const list = problems.map((p) => `– ${p.source_filename || p.id}: ${p.message}`).join("\n");
    if (rest <= 0) return toast(`Vybrané dokumenty nelze exportovat:\n${list}`, true);
    if (!confirm(`Nelze exportovat ${problems.length}:\n${list}\n\nExportovat zbývajících ${rest}?`)) return;
    try {
      await run(true);
    } catch (err2) {
      return toast(err2.message, true);
    }
  }
  refreshList();
});

$("#check-all").addEventListener("change", (e) => {
  for (const d of visibleDocs()) {
    if (d.status !== "approved") continue;
    if (e.target.checked) state.checked.add(d.id);
    else state.checked.delete(d.id);
  }
  renderList();
});

$("#doc-list").addEventListener("change", (e) => {
  if (!e.target.matches(".doc-check")) return;
  const id = e.target.closest(".doc-row").dataset.id;
  if (e.target.checked) state.checked.add(id);
  else state.checked.delete(id);
  renderBulkBar();
});

$("#doc-list").addEventListener("click", (e) => {
  const link = e.target.closest(".doc-link");
  if (!link || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return; // new tab etc. stays native
  e.preventDefault();
  navigate(link.closest(".doc-row").dataset.id);
});

$("#doc-filters").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-filter]");
  if (!btn) return;
  state.filter = btn.dataset.filter;
  prefs.set("docFilter", state.filter);
  renderList();
});

$("#doc-search").addEventListener("input", (e) => {
  state.search = e.target.value;
  renderList();
});

$("#btn-next-review").addEventListener("click", () => {
  const id = nextToReview();
  if (id) navigate(id);
  else toast("Žádný další dokument ke kontrole");
});

$("#opt-auto-next").addEventListener("change", (e) => prefs.set("autoNext", e.target.checked ? "1" : ""));

$("#btn-sidebar").addEventListener("click", () => document.body.classList.toggle("sidebar-open"));
$("#btn-shortcuts").addEventListener("click", () => $("#shortcuts").showModal());

$("#file-input").addEventListener("change", (e) => {
  uploadFiles(e.target.files);
  e.target.value = "";
});

for (const [btn, list] of [["#btn-add-item", "line_items"], ["#btn-add-vat", "vat_breakdown"]]) {
  $(btn).addEventListener("click", () => {
    addRow(list).querySelector("input").focus();
    state.dirty = true;
    scheduleValidate();
  });
}

$("#invoice-form").addEventListener("click", (e) => {
  if (e.target.matches("[data-remove]")) {
    const row = e.target.closest("tr");
    if (row.contains(state.selected)) state.selected = null;
    row.remove();
    state.dirty = true;
    refreshBoxes();
    scheduleValidate();
  }
});

$("#invoice-form").addEventListener("input", (e) => {
  state.dirty = true;
  if (e.isTrusted && sourceOf.has(e.target)) {
    // Typing keeps the box only while the value still equals what was read there.
    const kind = fieldKind(e.target);
    const c = state.layout?.candidates[sourceOf.get(e.target)];
    if (!c || !sameValue(kind, e.target.value, candidateValue(c, kind))) {
      sourceOf.delete(e.target);
      refreshBoxes();
    }
  }
  if (e.target.matches("#f-supplier_ico, #f-supplier_dic")) scheduleVerify();
  scheduleValidate();
  showConfidence();
});

// The selected field stays selected while working in the preview (zoom, scroll, clicks next to boxes).
$("#invoice-form").addEventListener("focusin", (e) => {
  selectField(e.target.matches("input") && fieldPath(e.target) ? e.target : null);
});

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !state.selected) return;
  if (document.activeElement === state.selected) state.selected.blur();
  selectField(null);
});

// Shortcuts: Ctrl+Enter / Ctrl+S / Alt+arrows work in fields too; single letters only outside them.
document.addEventListener("keydown", (e) => {
  if (e.defaultPrevented || e.isComposing || $("#shortcuts").open) return;
  const mod = e.ctrlKey || e.metaKey;
  const target = e.target instanceof Element ? e.target : document.body;
  if (mod && e.key === "Enter") {
    e.preventDefault();
    if (!e.repeat) approveCurrent();
    return;
  }
  if (mod && e.key.toLowerCase() === "s") {
    e.preventDefault();
    if (canEdit()) saveDraft();
    return;
  }
  if (e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
    if (target.matches("select, input[type=date]")) return; // Alt+↓ opens their pickers
    e.preventDefault();
    navigate(neighbour(e.key === "ArrowDown" ? 1 : -1));
    return;
  }
  if (mod || e.altKey || target.closest("input, textarea, select, [contenteditable]")) return;
  const actions = {
    j: () => navigate(neighbour(1)),
    k: () => navigate(neighbour(-1)),
    n: () => navigate(nextToReview()),
    "/": () => $("#doc-search").focus(),
    "?": () => $("#shortcuts").showModal(),
  };
  const action = actions[e.key];
  if (!action) return;
  e.preventDefault();
  action();
});

$("#pages").addEventListener("mousedown", (e) => {
  const box = e.target.closest(".box");
  if (!box) return;
  e.preventDefault(); // keep the focus (and the caret) in the selected field
  const c = state.layout.candidates[Number(box.dataset.id)];
  const sel = state.selected;
  if (sel && !readOnly() && !box.classList.contains("selected")) {
    const value = candidateValue(c, fieldKind(sel));
    if (value != null) return applyCandidate(sel, c, value);
  }
  // Otherwise show the field this value was read for; repeated clicks cycle when several share it.
  const inputs = fieldInputs().filter((i) => sourceOf.get(i) === c.id);
  if (!inputs.length) {
    if (!readOnly()) toast("Nejdřív klikněte do pole, které chcete vyplnit");
    return;
  }
  const next = inputs[(inputs.indexOf(sel) + 1) % inputs.length];
  if (!readOnly()) return next.focus();
  selectField(next);
  next.scrollIntoView({ block: "nearest", behavior: "smooth" });
});

$(".viewer-bar").addEventListener("mousedown", (e) => {
  if (e.target.closest("[data-zoom]")) e.preventDefault(); // zooming keeps the field focused
});
$(".viewer-bar").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-zoom]");
  if (!btn) return;
  const step = Number(btn.dataset.zoom);
  state.zoom = step ? Math.min(4, Math.max(0.5, state.zoom * (step > 0 ? 1.25 : 0.8))) : 1;
  $("#pages").style.setProperty("--zoom", state.zoom);
  if (state.selected) scrollToBox(sourceOf.get(state.selected)); // keep the selected value in view
});

window.addEventListener("resize", startArrow);

$("#btn-save").addEventListener("click", () => saveDraft());
$("#btn-approve").addEventListener("click", approveCurrent);

$("#btn-reopen").addEventListener("click", async () => {
  try {
    await api(`/api/documents/${state.docId}/reopen`, { method: "POST" });
    await openDoc(state.docId, { reloadPreview: false });
  } catch (e) {
    toast(e.message, true);
  }
});

$("#btn-reextract").addEventListener("click", async () => {
  if (state.doc?.invoice && !confirm("Znovu vytěžit? Ruční úpravy budou přepsány.")) return;
  const choice = selectedProvider();
  if (!choice) return;
  try {
    await api(`/api/documents/${state.docId}/extract`, jsonOpts("POST", choice));
    state.dirty = false;
    await openDoc(state.docId, { reloadPreview: false });
    refreshList();
  } catch (e) {
    toast(e.message, true);
  }
});

$("#btn-delete").addEventListener("click", async () => {
  if (!confirm("Smazat dokument včetně vytěžených dat?")) return;
  try {
    const next = neighbour(1) || neighbour(-1);
    await api(`/api/documents/${state.docId}`, { method: "DELETE" });
    state.dirty = false;
    state.checked.delete(state.docId);
    await refreshList();
    if (next) navigate(next);
    else openDoc(null);
  } catch (e) {
    toast(e.message, true);
  }
});

$("#preview-img").addEventListener("click", () => $("#preview-img-wrap").classList.toggle("zoomed"));

// Drag & drop anywhere on the page
let dragDepth = 0;
window.addEventListener("dragenter", (e) => { e.preventDefault(); dragDepth++; document.body.classList.add("dragging"); });
window.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; document.body.classList.remove("dragging"); } });
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  e.preventDefault();
  dragDepth = 0;
  document.body.classList.remove("dragging");
  uploadFiles(e.dataTransfer.files);
});

// --- Account and settings ------------------------------------------------------

const ORG_FIELDS = [
  "name", "ico", "dic", "street", "city", "zip", "country",
  "pohoda_encoding", "pohoda_items", "pohoda_accounting", "pohoda_bank_account",
];
const isAdmin = () => state.me?.user.role === "admin";

// Validation errors come as a list; show their messages, not "HTTP 422".
function errorText(e) {
  const detail = e.body?.detail;
  if (!Array.isArray(detail)) return e.message;
  return detail.map((d) => String(d.msg ?? d.message ?? "").replace(/^Value error, /, "")).join("; ");
}

function renderAccount() {
  const { user, org } = state.me;
  const name = $("#account-name");
  name.textContent = `${org.name} · ${user.email}`;
  name.title = name.textContent;
}

function showTab(tab) {
  for (const b of document.querySelectorAll("#settings [data-tab]")) b.setAttribute("aria-selected", b.dataset.tab === tab);
  for (const p of document.querySelectorAll("#settings [data-panel]")) p.hidden = !p.dataset.panel.split(" ").includes(tab);
}

function openSettings(tab = "company") {
  for (const f of ORG_FIELDS) $(`#org-${f}`).value = state.me.org[f] ?? "";
  $("#org-fields").disabled = !isAdmin();
  $("#org-readonly").hidden = isAdmin();
  $('#settings [data-tab="users"]').hidden = !isAdmin();
  $("#btn-org-ares").hidden = !state.config?.registry_enabled;
  $("#invite-link").hidden = true;
  showTab(tab);
  $("#settings").showModal();
  if (isAdmin()) loadUsers();
}

$("#btn-settings").addEventListener("click", () => openSettings());
$("#settings .tabs").addEventListener("click", (e) => {
  const tab = e.target.closest("[data-tab]")?.dataset.tab;
  if (tab) showTab(tab);
});

$("#org-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(ORG_FIELDS.map((f) => [f, $(`#org-${f}`).value.trim() || null]));
  data.country = data.country?.toUpperCase() || "CZ";
  try {
    state.me.org = await api("/api/org", jsonOpts("PUT", data));
    renderAccount();
    toast("Nastavení firmy uloženo");
    // Export checks of an approved document depend on the company's details.
    if (state.doc?.meta.status === "approved") openDoc(state.docId, { reloadPreview: false });
  } catch (err) {
    toast(errorText(err), true);
  }
});

$("#btn-org-ares").addEventListener("click", async () => {
  try {
    const found = await api("/api/org/ares", jsonOpts("POST", { ico: $("#org-ico").value }));
    for (const f of ["name", "ico", "dic", "street", "city", "zip", "country"]) if (found[f]) $(`#org-${f}`).value = found[f];
    toast("Údaje z ARES doplněny — zkontrolujte je a uložte");
  } catch (err) {
    toast(errorText(err), true);
  }
});

async function loadUsers() {
  let users = [];
  try {
    users = await api("/api/org/users");
  } catch (err) {
    toast(errorText(err), true);
  }
  $("#users-body").replaceChildren(...users.map((u) => {
    const row = $("#user-row").content.firstElementChild.cloneNode(true);
    row.dataset.id = u.id;
    row.dataset.email = u.email;
    row.querySelector(".u-email").textContent = u.email + (u.has_password ? "" : " (pozvánka nepřijata)");
    row.querySelector(".u-role").textContent = u.role === "admin" ? "správce" : "uživatel";
    row.querySelector(".u-login").textContent = u.last_login_at ? new Date(u.last_login_at).toLocaleString("cs-CZ") : "–";
    const self = u.id === state.me.user.id; // one's own password is changed on the Heslo tab
    for (const b of row.querySelectorAll("[data-action]")) b.hidden = self;
    return row;
  }));
}

function showLink(link) {
  $("#invite-link-url").value = link;
  $("#invite-link").hidden = false;
  $("#invite-link-url").select();
}

$("#users-body").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-action]");
  if (!btn) return;
  const { id, email } = btn.closest("tr").dataset;
  try {
    if (btn.dataset.action === "link") {
      showLink((await api(`/api/org/users/${id}/password-link`, { method: "POST" })).link);
    } else if (confirm(`Odebrat uživatele ${email}? Přístup ztratí okamžitě.`)) {
      await api(`/api/org/users/${id}`, { method: "DELETE" });
      loadUsers();
    }
  } catch (err) {
    toast(errorText(err), true);
  }
});

$("#invite-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const r = await api("/api/org/users", jsonOpts("POST", { email: $("#invite-email").value, role: $("#invite-role").value }));
    e.target.reset();
    showLink(r.link);
    loadUsers();
  } catch (err) {
    toast(errorText(err), true);
  }
});

$("#btn-copy-link").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("#invite-link-url").value);
    toast("Odkaz zkopírován");
  } catch {
    $("#invite-link-url").select(); // no clipboard access (plain http): copy by hand
  }
});

$("#password-change").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/auth/password", jsonOpts("POST", {
      current_password: $("#pw-current").value, new_password: $("#pw-new").value,
    }));
    e.target.reset();
    toast("Heslo změněno");
  } catch (err) {
    toast(errorText(err), true);
  }
});

$("#btn-logout").addEventListener("click", async () => {
  if (!(await leaveCurrent())) return;
  try {
    await api("/api/auth/logout", { method: "POST" });
  } finally {
    location.replace("/login.html");
  }
});

// --- Init --------------------------------------------------------------------

(async function init() {
  const filter = prefs.get("docFilter", "all");
  state.filter = FILTERS[filter] ? filter : "all";
  $("#opt-auto-next").checked = !!prefs.get("autoNext", "");
  try {
    state.me = await api("/api/me");
    renderAccount();
    state.config = await api("/api/config");
    for (const [p, name] of Object.entries(CLOUD_PROVIDERS)) {
      const opt = $(`#provider-select option[value="${p}"]`);
      opt.textContent = opt.textContent.replace(name, `${name} ${state.config[`${p}_model`]}`);
      if (state.config.langsmith_enabled) opt.textContent += " + LangSmith trace";
    }
    const traceLocal = state.config.langsmith_enabled && state.config.langsmith_trace_local;
    $('#provider-select option[value="ollama"]').textContent =
      `Lokální (Ollama ${state.config.ollama_model})` + (traceLocal ? " + LangSmith trace" : "");
    // Only what the server can use, its default first; no choice to show when there is one.
    const select = $("#provider-select");
    for (const opt of [...select.options]) if (!state.config.providers.includes(opt.value)) opt.remove();
    for (const p of state.config.providers) select.append(select.querySelector(`option[value="${p}"]`));
    select.value = state.config.providers[0] ?? "";
    select.closest("label").hidden = state.config.providers.length < 2;
    await refreshList();
  } catch (e) {
    if (e.status !== 401) toast(`Server nedostupný: ${e.message}`, true);
  }
  const id = location.hash.slice(1);
  if (id) openDoc(id);
})();
