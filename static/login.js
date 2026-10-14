"use strict";

const $ = (sel) => document.querySelector(sel);
const params = new URLSearchParams(location.search);
// In the fragment, so the server never logs it; links made before that carry it in the query.
const token = new URLSearchParams(location.hash.slice(1)).get("token") || params.get("token");

function showError(msg) {
  $("#login-error").textContent = msg;
  $("#login-error").hidden = !msg;
}

async function post(path, data) {
  const res = await fetch(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const detail = body?.detail;
    throw new Error(typeof detail === "string" ? detail : Array.isArray(detail) ? detail[0]?.msg : `HTTP ${res.status}`);
  }
  return body;
}

// Back to the document the user was opening; only a document id, so the page can't be sent elsewhere.
function done() {
  const next = params.get("next") || "";
  location.replace(/^[0-9a-f-]{36}$/.test(next) ? `/#${next}` : "/");
}

async function submit(form, action) {
  const btn = form.querySelector("button[type=submit]");
  btn.disabled = true;
  showError("");
  try {
    await action();
    done();
  } catch (e) {
    showError(e.message);
  } finally {
    btn.disabled = false;
  }
}

$("#login-form").addEventListener("submit", (e) => {
  e.preventDefault();
  submit(e.target, () => post("/api/auth/login", {
    email: $("#login-email").value, password: $("#login-password").value,
  }));
});

$("#password-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const password = $("#new-password").value;
  if (password !== $("#new-password-again").value) return showError("Hesla se neshodují");
  submit(e.target, async () => {
    await post("/api/auth/set-password", { token, password });
    history.replaceState(null, "", "/login.html"); // the token is used up; keep it out of the history
  });
});

if (token) {
  $("#login-form").hidden = true;
  $("#password-form").hidden = false;
}
