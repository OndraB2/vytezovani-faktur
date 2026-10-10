"use strict";

const $ = (sel) => document.querySelector(sel);
const FIELDS = [
  "supplier_ico", "supplier_dic", "invoice_number", "issue_date", "due_date",
  "subtotal", "vat_rate", "vat_amount", "total_amount", "currency",
];
const NUM_FIELDS = new Set(["subtotal", "vat_amount", "total_amount", "quantity", "unit_price", "vat_rate", "total"]);
const STATUS_LABELS = {
  uploaded: "Nahráno", queued: "Ve frontě", processing: "Zpracovává se…", parsed: "Čeká na kontrolu",
  approved: "Schváleno", failed: "Chyba zpracování",
};
const isBusy = (status) => ["uploaded", "queued", "processing"].includes(status);

const state = {
  config: null, docId: null, doc: null, pollTimer: null, validateTimer: null,
  layout: null, previewKey: null, boxes: null, selected: null, zoom: 1,
};

// --- API ---------------------------------------------------------------------

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) {
    const err = new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${res.status}`);
    err.status = res.status;
    err.body = body;
    throw err;
  }
  return body;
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

const CLOUD_PROVIDERS = { openai: "OpenAI", groq: "Groq" };

function confirmCloud(provider) {
  const name = CLOUD_PROVIDERS[provider];
  const ls = state.config?.langsmith_enabled ? " a pro monitoring do LangSmith" : "";
  return confirm(
    `Zvolili jste ${name} (cloud).\n\nRozpoznaný text faktury bude odeslán na servery ${name}${ls} mimo tento počítač. ` +
    "Originální soubor se neodesílá.\n\nPokračovat?"
  );
}

function selectedProvider() {
  const provider = $("#provider-select").value;
  const cloud = provider in CLOUD_PROVIDERS;
  if (cloud && !confirmCloud(provider)) return null;
  return { provider, cloud_consent: cloud };
}

// --- Document list -----------------------------------------------------------

async function refreshList() {
  const docs = await api("/api/documents");
  const sel = $("#doc-select");
  sel.replaceChildren(new Option("— vyberte —", ""));
  for (const d of docs) {
    const opt = new Option(`${d.source_filename} · ${STATUS_LABELS[d.status] || d.status}`, d.id);
    sel.add(opt);
  }
  sel.value = state.docId || "";
}

// --- Loading a document ------------------------------------------------------

async function openDoc(id, { reloadPreview = true } = {}) {
  clearTimeout(state.pollTimer);
  if (id !== state.docId) selectField(null);
  state.docId = id;
  if (!id) {
    history.replaceState(null, "", location.pathname);
    $("#workspace").hidden = true;
    $("#empty-state").hidden = false;
    Object.assign(state, { layout: null, previewKey: null, boxes: null });
    return;
  }
  history.replaceState(null, "", `#${id}`);
  $("#doc-select").value = id;
  let doc;
  try {
    doc = await api(`/api/documents/${id}`);
  } catch (e) {
    toast(e.message, true);
    return openDoc(null);
  }
  state.doc = doc;
  state.layout = doc.layout;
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
  $("#btn-delete").disabled = processing;

  const err = $("#error-box");
  err.hidden = !meta.error;
  err.textContent = meta.error || "";

  const form = $("#invoice-form");
  form.hidden = processing || !doc.invoice;
  if (form.hidden) {
    // Don't leave the previous document's / run's confidence on screen while processing.
    $("#confidence-summary").hidden = true;
    selectField(null);
    return;
  }

  fillForm(doc.invoice);
  linkSources();
  $("#raw-text").textContent = doc.markdown || "";
  showIssues(doc.issues); // also refreshes confidence badges

  const approved = meta.status === "approved";
  $("#form-fields").disabled = approved;
  $("#btn-save").hidden = approved;
  $("#btn-approve").hidden = approved;
  $("#btn-reopen").hidden = !approved;
  $("#btn-reextract").disabled = approved;
  const exp = $("#btn-export");
  exp.hidden = !approved;
  exp.href = `/api/documents/${meta.id}/export`;

  if (state.selected && !state.selected.isConnected) state.selected = null; // item rows were rebuilt
  refreshBoxes();
}

// --- Form <-> data -----------------------------------------------------------

function fillForm(inv) {
  for (const f of FIELDS) $(`#f-${f}`).value = inv[f] ?? "";
  const body = $("#items-body");
  body.replaceChildren();
  for (const item of inv.line_items) addItemRow(item);
}

function addItemRow(item = {}) {
  const row = $("#item-row").content.firstElementChild.cloneNode(true);
  for (const input of row.querySelectorAll("input")) input.value = item[input.dataset.k] ?? "";
  $("#items-body").append(row);
  return row;
}

function normalize(key, value) {
  value = value.trim();
  if (value === "") return null;
  if (NUM_FIELDS.has(key)) return value.replace(/[\s ]/g, "").replace(",", ".");
  return value;
}

function collectForm() {
  const data = {};
  for (const f of FIELDS) data[f] = normalize(f, $(`#f-${f}`).value);
  data.line_items = [...$("#items-body").rows].map((row) => {
    const item = {};
    for (const input of row.querySelectorAll("input")) {
      const k = input.dataset.k;
      item[k] = k === "name" ? input.value.trim() : normalize(k, input.value);
    }
    return item;
  });
  return data;
}

// --- Validation display ------------------------------------------------------

function showIssues(issues) {
  document.querySelectorAll(".field").forEach((el) => {
    el.classList.remove("warning", "error");
    el.querySelector(".msg").textContent = "";
  });
  document.querySelectorAll("#items-body td").forEach((td) => td.classList.remove("warning", "error"));
  const itemMsgs = [];

  for (const iss of issues) {
    const parts = iss.field.split(".");
    if (parts[0] === "line_items" && parts.length >= 2) {
      const row = $("#items-body").rows[Number(parts[1])];
      const input = row?.querySelector(`[data-k="${parts[2] || "name"}"]`);
      if (input) {
        const td = input.closest("td");
        if (!td.classList.contains("error")) td.classList.add(iss.level);
        input.title = iss.message;
      }
      itemMsgs.push(`Řádek ${Number(parts[1]) + 1}: ${iss.message}`);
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
  $("#items-msg").textContent = itemMsgs.join(" · ");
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

  [...$("#items-body").rows].forEach((row, i) => {
    for (const input of row.querySelectorAll("input")) {
      const td = input.closest("td");
      td.classList.remove("conf-medium", "conf-low");
      const path = `line_items.${i}.${input.dataset.k}`;
      const c = fields[path];
      if (!c || !unchanged(path, current.line_items[i]?.[input.dataset.k])) {
        if (!td.classList.contains("warning") && !td.classList.contains("error")) input.title = "";
        continue;
      }
      const lvl = confLevel(c.score);
      if (lvl !== "high") td.classList.add(`conf-${lvl}`);
      note(lvl);
      if (!td.classList.contains("warning") && !td.classList.contains("error")) input.title = `${pct(c.score)} — ${confTooltip(c)}`;
    }
  });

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

// --- Values on the document ----------------------------------------------------

const FIELD_KINDS = {
  supplier_ico: "ico", supplier_dic: "code", invoice_number: "code", currency: "currency",
  issue_date: "date", due_date: "date", name: "text",
}; // all other fields hold amounts
const sourceOf = new WeakMap(); // input -> id of the box its value was read from (per element: rows can be removed)
const readOnly = () => $("#form-fields").disabled;

function fieldPath(input) {
  const field = input.closest(".field")?.dataset.field;
  if (field) return field;
  const row = input.closest("#items-body tr");
  return row && input.dataset.k ? `line_items.${row.sectionRowIndex}.${input.dataset.k}` : null;
}
const fieldKind = (input) => FIELD_KINDS[fieldPath(input).split(".").pop()] || "amount";
const fieldInputs = () => [...$("#form-fields").querySelectorAll("input")].filter(fieldPath);

function fieldLabel(input) {
  const field = input.closest(".field");
  if (field) return field.querySelector("label").firstChild.textContent.trim();
  return `Položka ${input.closest("tr").sectionRowIndex + 1}: ${input.getAttribute("aria-label")}`;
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
    if (!state.docId) return;
    try {
      const { issues } = await api(`/api/documents/${state.docId}/validate`, jsonOpts("POST", collectForm()));
      showIssues(issues);
    } catch { /* live validation is best-effort */ }
  }, 400);
}

// --- Actions -----------------------------------------------------------------

async function upload(file) {
  if (!file) return;
  const choice = selectedProvider();
  if (!choice) return;
  const fd = new FormData();
  fd.append("file", file);
  fd.append("provider", choice.provider);
  fd.append("cloud_consent", choice.cloud_consent);
  try {
    const meta = await api("/api/documents", { method: "POST", body: fd });
    await refreshList();
    await openDoc(meta.id);
  } catch (e) {
    toast(e.message, true);
  }
}

async function handleUnprocessable(e) {
  if (e.status === 422 && Array.isArray(e.body?.detail)) {
    showIssues(e.body.detail);
    toast("Některé hodnoty nejsou platné — opravte zvýrazněná pole", true);
  } else {
    toast(e.message, true);
  }
}

$("#file-input").addEventListener("change", (e) => {
  upload(e.target.files[0]);
  e.target.value = "";
});

$("#doc-select").addEventListener("change", (e) => openDoc(e.target.value));

$("#provider-select").addEventListener("change", (e) => {
  const p = e.target.value;
  if (p in CLOUD_PROVIDERS && !state.config?.[`${p}_enabled`]) {
    toast(`${CLOUD_PROVIDERS[p]} není nakonfigurováno — nastavte ${p.toUpperCase()}_API_KEY v souboru .env`, true);
    e.target.value = "ollama";
  }
});

$("#btn-add-item").addEventListener("click", () => {
  addItemRow().querySelector("input").focus();
  scheduleValidate();
});

$("#items-body").addEventListener("click", (e) => {
  if (e.target.matches("[data-remove]")) {
    const row = e.target.closest("tr");
    if (row.contains(state.selected)) state.selected = null;
    row.remove();
    refreshBoxes();
    scheduleValidate();
  }
});

$("#invoice-form").addEventListener("input", (e) => {
  if (e.isTrusted && sourceOf.has(e.target)) {
    // Typing keeps the box only while the value still equals what was read there.
    const kind = fieldKind(e.target);
    const c = state.layout?.candidates[sourceOf.get(e.target)];
    if (!c || !sameValue(kind, e.target.value, candidateValue(c, kind))) {
      sourceOf.delete(e.target);
      refreshBoxes();
    }
  }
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

$("#btn-save").addEventListener("click", async () => {
  try {
    await api(`/api/documents/${state.docId}/draft`, jsonOpts("PUT", collectForm()));
    toast("Rozpracovaná data uložena");
  } catch (e) {
    handleUnprocessable(e);
  }
});

$("#invoice-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const hasErrors = document.querySelector(".field.error, #items-body td.error");
  if (hasErrors && !confirm("Některá pole obsahují chyby. Opravdu schválit?")) return;
  try {
    await api(`/api/documents/${state.docId}/approve`, jsonOpts("POST", collectForm()));
    toast("Faktura schválena — JSON je připraven ke stažení");
    await openDoc(state.docId, { reloadPreview: false });
  } catch (err) {
    handleUnprocessable(err);
  }
});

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
    await openDoc(state.docId, { reloadPreview: false });
  } catch (e) {
    toast(e.message, true);
  }
});

$("#btn-delete").addEventListener("click", async () => {
  if (!confirm("Smazat dokument včetně vytěžených dat?")) return;
  try {
    await api(`/api/documents/${state.docId}`, { method: "DELETE" });
    state.docId = null;
    await refreshList();
    openDoc(null);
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
  upload(e.dataTransfer.files[0]);
});

// --- Init --------------------------------------------------------------------

(async function init() {
  try {
    state.config = await api("/api/config");
    for (const [p, name] of Object.entries(CLOUD_PROVIDERS)) {
      const opt = $(`#provider-select option[value="${p}"]`);
      opt.textContent = opt.textContent.replace(name, `${name} ${state.config[`${p}_model`]}`);
      if (!state.config[`${p}_enabled`]) opt.textContent += " — nenakonfigurováno";
      if (state.config.langsmith_enabled) opt.textContent += " + LangSmith trace";
    }
    const traceLocal = state.config.langsmith_enabled && state.config.langsmith_trace_local;
    $('#provider-select option[value="ollama"]').textContent =
      `Lokální (Ollama ${state.config.ollama_model})` + (traceLocal ? " + LangSmith trace" : "");
    await refreshList();
  } catch (e) {
    toast(`Server nedostupný: ${e.message}`, true);
  }
  const id = location.hash.slice(1);
  if (id) openDoc(id);
})();
