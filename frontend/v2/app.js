// Hydra Sound UI v2 shell: hash router + navigation built from /api/ui/manifest.
// Page content is added in later phases; every page is an empty placeholder for now.

import { getManifest } from "./core/api.js";
import { connectStatus } from "./core/ws.js";
import { resolveRoute, routeFromHash, visibleNav } from "./core/nav.js";

const navEl = document.getElementById("nav");
const viewEl = document.getElementById("view");
const connEl = document.getElementById("conn");

let manifest = null;

function renderNav(currentId) {
  navEl.replaceChildren();
  for (const mode of visibleNav(manifest)) {
    const h = document.createElement("h2");
    h.textContent = mode.label;
    navEl.append(h);
    for (const page of mode.pages) {
      const a = document.createElement("a");
      a.href = `#/${page.id}`;
      a.textContent = page.label;
      if (page.id === currentId) a.setAttribute("aria-current", "page");
      navEl.append(a);
    }
  }
}

function renderView(page, note) {
  viewEl.replaceChildren();
  const h = document.createElement("h2");
  h.textContent = page ? page.label : "Hydra Sound";
  viewEl.append(h);
  if (note) {
    const p = document.createElement("p");
    p.textContent = note;
    viewEl.append(p);
  }
  const box = document.createElement("div");
  box.className = "placeholder";
  box.textContent = page
    ? "This page is not built yet. Use the classic interface for this setting."
    : "Nothing is available in this install profile.";
  viewEl.append(box);
}

function route() {
  if (!manifest) return;
  const wanted = routeFromHash(location.hash);
  const { page, redirected, reason } = resolveRoute(manifest, wanted);
  if (redirected && page) {
    // Keep the URL honest and avoid a back-button trap.
    history.replaceState(null, "", `#/${page.id}`);
  }
  renderNav(page ? page.id : "");
  renderView(page, redirected ? `"${wanted}" is not available here. ${reason}`.trim() : "");
}

async function start() {
  try {
    manifest = await getManifest();
  } catch (err) {
    viewEl.textContent = `Could not load the feature manifest: ${err.message}`;
    return;
  }
  window.addEventListener("hashchange", route);
  route();
  connectStatus({
    onMessage: () => {},
    onState: (up) => {
      connEl.textContent = up ? "live" : "offline";
      connEl.classList.toggle("conn-on", up);
    },
  });
}

start();
