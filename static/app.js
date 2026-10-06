"use strict";

const $ = (sel) => document.querySelector(sel);
const FIELDS = ["supplier_ico", "supplier_dic", "invoice_number", "issue_date", "due_date", "total_amount", "currency"];
const NUM_FIELDS = new Set(["total_amount", "quantity", "unit_price", "total"]);
const STATUS_LABELS = {
  uploaded: "Nahráno", processing: "Zpracovává se…", parsed: "Čeká na kontrolu",
  approved: "Schváleno", failed: "Chyba zpracování",
};

const state = { config: null, docId: null, doc: null, pollTimer: null, validateTimer: null };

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

function confirmCloud() {
  const ls = state.config?.langsmith_enabled ? " a pro monitoring do LangSmith" : "";
  return confirm(
    `Zvolili jste OpenAI (cloud).\n\nRozpoznaný text faktury bude odeslán na servery OpenAI${ls} mimo tento počítač. ` +
    "Originální soubor se neodesílá.\n\nPokračovat?"
  );
}

function selectedProvider() {
  const provider = $("#provider-select").value;
  if (provider === "openai" && !confirmCloud()) return null;
  return { provider, cloud_consent: provider === "openai" };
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
  state.docId = id;
  if (!id) {
    history.replaceState(null, "", location.pathname);
    $("#workspace").hidden = true;
    $("#empty-state").hidden = false;
    return;
  }
  history.replaceState(null, "", `#${id}`);
  let doc;
  try {
    doc = await api(`/api/documents/${id}`);
  } catch (e) {
    toast(e.message, true);
    return openDoc(null);
  }
  state.doc = doc;
  $("#empty-state").hidden = true;
  $("#workspace").hidden = false;
  if (reloadPreview) renderPreview(doc.meta);
  renderDoc(doc);

  if (doc.meta.status === "processing" || doc.meta.status === "uploaded") {
    state.pollTimer = setTimeout(() => openDoc(id, { reloadPreview: false }), 1500);
  } else {
    refreshList();
  }
}

function renderPreview(meta) {
  const url = `/api/documents/${meta.id}/file`;
  const isPdf = meta.ext === "pdf";
  $("#preview-pdf").hidden = !isPdf;
  $("#preview-img-wrap").hidden = isPdf;
  if (isPdf) {
    $("#preview-pdf").src = url;
  } else {
    $("#preview-pdf").removeAttribute("src");
    $("#preview-img").src = url;
    $("#preview-img-wrap").classList.remove("zoomed");
  }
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

  const processing = meta.status === "processing" || meta.status === "uploaded";
  $("#processing").hidden = !processing;
  $("#btn-reextract").disabled = processing;
  $("#btn-delete").disabled = processing;

  const err = $("#error-box");
  err.hidden = !meta.error;
  err.textContent = meta.error || "";

  const form = $("#invoice-form");
  form.hidden = processing || !doc.invoice;
  if (form.hidden) return;

  fillForm(doc.invoice);
  $("#raw-text").textContent = doc.markdown || "";
  showIssues(doc.issues);

  const approved = meta.status === "approved";
  $("#form-fields").disabled = approved;
  $("#btn-save").hidden = approved;
  $("#btn-approve").hidden = approved;
  $("#btn-reopen").hidden = !approved;
  $("#btn-reextract").disabled = approved;
  const exp = $("#btn-export");
  exp.hidden = !approved;
  exp.href = `/api/documents/${meta.id}/export`;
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

  const errors = issues.filter((i) => i.level === "error").length;
  const warnings = issues.length - errors;
  $("#issue-summary").textContent = issues.length
    ? `${errors} chyb, ${warnings} upozornění — zkontrolujte zvýrazněná pole`
    : "Bez nalezených problémů";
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
  if (e.target.value === "openai" && !state.config?.openai_enabled) {
    toast("OpenAI není nakonfigurováno — nastavte OPENAI_API_KEY v souboru .env", true);
    e.target.value = "ollama";
  }
});

$("#btn-add-item").addEventListener("click", () => {
  addItemRow().querySelector("input").focus();
  scheduleValidate();
});

$("#items-body").addEventListener("click", (e) => {
  if (e.target.matches("[data-remove]")) {
    e.target.closest("tr").remove();
    scheduleValidate();
  }
});

$("#invoice-form").addEventListener("input", scheduleValidate);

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
    const opt = $('#provider-select option[value="openai"]');
    if (!state.config.openai_enabled) opt.textContent += " — nenakonfigurováno";
    opt.textContent = opt.textContent.replace("OpenAI", `OpenAI ${state.config.openai_model}`);
    const traceLocal = state.config.langsmith_enabled && state.config.langsmith_trace_local;
    $('#provider-select option[value="ollama"]').textContent =
      `Lokální (Ollama ${state.config.ollama_model})` + (traceLocal ? " + LangSmith trace" : "");
    if (state.config.langsmith_enabled) opt.textContent += " + LangSmith trace";
    await refreshList();
  } catch (e) {
    toast(`Server nedostupný: ${e.message}`, true);
  }
  const id = location.hash.slice(1);
  if (id) openDoc(id);
})();
