// The footer on every tab (M22): the version, and "Check for updates". Checking fetches
// Blunderbook's git folder (the only network call, when you press it) and lists what's new;
// "Update and restart" fast-forwards it, and serve stops, reinstalls (its extensions too)
// and starts again on the same port. The page waits for the new server, then reloads.

import { api } from "./api.js";
import { esc } from "./ui.js";

const POLL_MS = 1000;
const GIVE_UP_MS = 3 * 60 * 1000;

let state = null; // GET /api/update: version, boot, reason, windows

/** Draw the footer. A server that doesn't answer leaves it hidden: the error line says why. */
export async function mountFooter() {
  const foot = document.getElementById("foot");
  try {
    state = await api("/api/update");
  } catch {
    return;
  }
  foot.innerHTML = `
    <p><span>Blunderbook ${esc(state.version)}</span> · <button type="button" class="foot-link" id="updCheck">Check for updates</button></p>
    <div class="foot-out" id="updOut" aria-live="polite"></div>`;
  foot.hidden = false;
  foot.querySelector("#updCheck").addEventListener("click", () => check(foot));
}

async function check(foot) {
  const out = foot.querySelector("#updOut");
  const button = foot.querySelector("#updCheck");
  if (state.reason) {
    out.innerHTML = `<p>${esc(state.reason)}</p>`;
    return;
  }
  button.disabled = true;
  out.innerHTML = `<p>Checking…</p>`;
  let found;
  try {
    found = await api("/api/update/check", { method: "POST" });
  } catch (err) {
    out.innerHTML = `<p class="foot-bad">${esc(err.message)}</p>`;
    button.disabled = false;
    return;
  }
  button.disabled = false;
  if (!found.new.length) {
    out.innerHTML = `<p>Up to date (${esc(found.head)}).</p>`;
    return;
  }
  const n = found.new.length + found.more;
  const rows = found.new.map((line) => {
    const at = line.indexOf(" ");
    return `<li><code>${esc(line.slice(0, at))}</code> ${esc(line.slice(at + 1))}</li>`;
  });
  if (found.more) rows.push(`<li>… and ${found.more} more</li>`);
  const kept = found.extensions.length
    ? `<p>Your extensions are updated too: ${found.extensions.map(esc).join(", ")}.</p>`
    : "";
  const gone = found.gone
    .map((name) => `<p>The ${esc(name)} extension isn't in Blunderbook any more, so it's left out and turned off. Its data stays.</p>`)
    .join("");
  const how = state.windows
    ? "Blunderbook stops, and a new window reinstalls it and starts it again."
    : "Blunderbook stops, reinstalls and starts again.";
  out.innerHTML = `
    <p>${n} new change${n === 1 ? "" : "s"} (${esc(found.head)} → ${esc(found.upstream)}):</p>
    <ul class="foot-list">${rows.join("")}</ul>
    ${kept}${gone}
    <p><button type="button" class="btn primary" id="updGo">Update and restart</button> <span>${how} The page reloads when it's back.</span></p>`;
  out.querySelector("#updGo").addEventListener("click", () => run(foot));
}

async function run(foot) {
  const out = foot.querySelector("#updOut");
  const go = out.querySelector("#updGo");
  go.disabled = true;
  go.textContent = "Updating…";
  let started;
  try {
    started = await api("/api/update", { method: "POST" });
  } catch (err) {
    go.disabled = false;
    go.textContent = "Update and restart";
    out.insertAdjacentHTML("beforeend", `<p class="foot-bad">${esc(err.message)}</p>`);
    return;
  }
  const where = started.windows
    ? " The reinstall runs in a new window; it starts Blunderbook again."
    : "";
  out.innerHTML = `<p>Updating to ${esc(started.upstream)}…${where} The page reloads when Blunderbook is back.</p>`;
  const since = Date.now();
  const timer = setInterval(async () => {
    if (Date.now() - since > GIVE_UP_MS) {
      clearInterval(timer);
      out.innerHTML = `<p class="foot-bad">Blunderbook hasn't come back. Look at the window where blunderbook serve runs.</p>`;
      return;
    }
    try {
      const now = await api("/api/update");
      if (now.boot !== state.boot) {
        clearInterval(timer);
        location.reload();
      }
    } catch {
      // still restarting
    }
  }, POLL_MS);
}
