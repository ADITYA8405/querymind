// Sign-in page. Sends the email and password once to POST /auth/login and
// keeps neither: the password field is cleared after every attempt, nothing
// goes to storage, and the server's messages are shown as text only. Errors
// never say whether an account exists (the server does not know to tell us).

import { ApiError, getSession, login } from "./api.js";
import { describeError } from "./format.js";

const $ = (id) => document.getElementById(id);
const form = $("login-form");
const email = $("email");
const password = $("password");
const button = $("login-button");
const status = $("login-status");

const UI_PATH = "/ui";

function showStatus(kind, title, message = "") {
  status.replaceChildren();
  if (!kind) return;
  const box = document.createElement("div");
  box.className = `alert alert-${kind === "error" ? "danger" : kind} py-2`;
  box.setAttribute("role", kind === "error" ? "alert" : "status");
  const strong = document.createElement("strong");
  strong.textContent = title;
  box.append(strong);
  if (message) {
    const text = document.createElement("div");
    text.className = "small";
    text.textContent = message;
    box.append(text);
  }
  status.append(box);
}

function setBusy(busy) {
  button.disabled = busy;
  email.disabled = busy;
  password.disabled = busy;
  button.querySelector(".spinner-border").hidden = !busy;
  button.querySelector(".qm-label").textContent = busy ? "Signing in…" : "Sign in";
}

async function submit(event) {
  event.preventDefault();
  const address = email.value.trim();
  const secret = password.value;
  if (!address || !secret) {
    showStatus("warning", "Enter your email and password.");
    (address ? password : email).focus();
    return;
  }
  setBusy(true);
  showStatus(null);
  try {
    await login(address, secret);
    password.value = "";
    window.location.replace(UI_PATH);
  } catch (error) {
    password.value = "";
    const info = describeError(error);
    showStatus("error", info.title, info.message);
    setBusy(false);
    password.focus();
  }
}

async function init() {
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  document.documentElement.setAttribute("data-bs-theme", dark.matches ? "dark" : "light");
  form.addEventListener("submit", submit);
  try {
    await getSession(); // already signed in
    window.location.replace(UI_PATH);
    return;
  } catch (error) {
    if (!(error instanceof ApiError)) console.error(error);
    else if (!["not_authenticated", "session_expired"].includes(error.code)) {
      const info = describeError(error);
      showStatus("error", info.title, info.message);
    } else if (error.code === "session_expired") {
      showStatus("info", "Your session has ended.", "Sign in again to continue.");
    }
  }
  email.focus();
}

init();
