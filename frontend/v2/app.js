// Hydra Sound UI v2: hash router, navigation from /api/ui/manifest, shared state, Apply bar.

import { mountApplyBar } from "./core/apply.js";
import { mountLedgerStrip } from "./core/calibration.js";
import { mountUsbSafetyStrip } from "./core/usb-safety.js";
import { mountCrossoverSafetyStrip } from "./core/crossover-safety.js";
import { mountVolumeFallbackStrip } from "./core/volume-fallback.js";
import { get, getManifest, post } from "./core/api.js";
import { focusField, mountSearch } from "./core/search.js";
import { clear, h } from "./core/dom.js";
import { focusFromHash, resolveRoute, routeFromHash, visibleNav } from "./core/nav.js";
import { refreshConfig, setStatus, setWsUp, state, subscribe, emit } from "./core/store.js";
import { connectStatus } from "./core/ws.js";

const navEl = document.getElementById("nav");
const modebar = document.getElementById("modebar");
const subnav = document.getElementById("subnav");
const viewEl = document.getElementById("view");
const connEl = document.getElementById("conn");
const profileEl = document.getElementById("profile");

// Page id -> loader. Pages not listed here show the placeholder.
const VIEWS = {
  "listen/flow": () => import("./views/listen/flow.js"),
  "listen/now-playing": () => import("./views/listen/now-playing.js"),
  "calibrate/plan": () => import("./views/calibrate/plan.js"),
  "calibrate/rew": () => import("./views/calibrate/rew-sweeps.js"),
  "calibrate/dba": () => import("./views/calibrate/dba-wizard.js"),
  "calibrate/sub-tuning": () => import("./views/calibrate/sub-tuning.js"),
  "calibrate/room-eq": () => import("./views/calibrate/room-eq-wizard.js"),
  "calibrate/test-signals": () => import("./views/calibrate/test-signals.js"),
  "calibrate/latency": () => import("./views/calibrate/latency.js"),
  "calibrate/lipsync": () => import("./views/calibrate/lipsync.js"),
  "configure/setup": () => import("./views/configure/setup.js"),
  "configure/sources": () => import("./views/configure/sources.js"),
  "configure/output": () => import("./views/configure/output.js"),
  "configure/network": () => import("./views/configure/network.js"),
  "configure/cluster": () => import("./views/configure/cluster.js"),
  "configure/remote": () => import("./views/configure/remote.js"),
  "maintain/updates": () => import("./views/maintain/updates.js"),
  "maintain/backup": () => import("./views/maintain/backup.js"),
  "maintain/logs": () => import("./views/maintain/logs.js"),
  "maintain/confidence": () => import("./views/maintain/confidence.js"),
  "maintain/reporting": () => import("./views/maintain/reporting.js"),
  "maintain/system": () => import("./views/maintain/system.js"),
};

let teardown = null;
let current = "";
let token = 0;

function renderNav(currentId) {
  const modes = visibleNav(state.manifest);
  clear(navEl);
  for (const mode of modes) {
    navEl.append(h("h2", {}, mode.label));
    for (const page of mode.pages) {
      navEl.append(h("a", { href: `#/${page.id}`, "aria-current": page.id === currentId ? "page" : null }, page.label));
    }
  }
  clear(
    modebar,
    modes.map((m) => h("a", { href: `#/${m.pages[0].id}`, class: "mode", "aria-current": m.pages.some((p) => p.id === currentId) ? "page" : null }, m.label))
  );
  const active = modes.find((m) => m.pages.some((p) => p.id === currentId));
  clear(
    subnav,
    active && active.pages.length > 1 ? active.pages.map((p) => h("a", { href: `#/${p.id}`, class: "chipnav", "aria-current": p.id === currentId ? "page" : null }, p.label)) : null
  );
}

async function show(page, note) {
  const mine = ++token;
  if (teardown) {
    teardown();
    teardown = null;
  }
  clear(viewEl);
  const loader = page && VIEWS[page.id];
  const mod = loader ? await loader() : await import("./views/placeholder.js");
  if (mine !== token) return; // navigated away while loading
  teardown = loader ? mod.mount(viewEl) : mod.mount(viewEl, page, note);
  if (loader && note) viewEl.prepend(h("p", { class: "note", id: "route-note" }, note));
  viewEl.focus({ preventScroll: true });
}

function route() {
  if (!state.manifest) return;
  const wanted = routeFromHash(location.hash);
  const { page, redirected, reason } = resolveRoute(state.manifest, wanted);
  // Keep the URL honest (also for an empty hash) and avoid a back-button trap.
  if (page && (redirected || !wanted)) history.replaceState(null, "", `#/${page.id}`);
  renderNav(page ? page.id : "");
  const note = redirected ? `"${wanted}" is not available here. ${reason || ""}`.trim() : "";
  const focus = redirected ? "" : focusFromHash(location.hash);
  if (page && page.id === current && !note) {
    if (focus) focusAndClean(focus);
    return;
  }
  current = page ? page.id : "";
  show(page, note).then(() => focus && focusAndClean(focus));
}

async function focusAndClean(path) {
  const entry = (state.settings?.fields || []).find((f) => f.path === path);
  // A setting with its own panel (Wi-Fi card, OS tuning...) has no plain field to wait for.
  const found = entry && entry.form === false ? false : await focusField(path, viewEl);
  history.replaceState(null, "", `#/${current}`); // drop ?focus so Back/refresh do not re-trigger it
  if (!found) {
    const label = entry ? entry.label : path.startsWith("panel:") ? path.slice(6) : path.startsWith("bus:") ? "That output" : path;
    viewEl.querySelector("#route-note")?.remove();
    viewEl.prepend(
      h("p", { class: "note", id: "route-note" }, entry && entry.form === false ? `${label} is on this page, in its own panel.` : `${label} is not shown right now: its source may be off, or another option hides it.`)
    );
  }
}

async function start() {
  try {
    [state.manifest, state.settings] = await Promise.all([getManifest(), get("/api/v2/settings").catch(() => ({ fields: [], pages: [] })), refreshConfig()]);
  } catch (err) {
    viewEl.textContent = `Could not load the interface data: ${err.message}`;
    return;
  }
  emit("manifest");
  profileEl.textContent = state.manifest.profile_label;
  mountApplyBar(document.getElementById("applybar"));
  mountLedgerStrip(document.getElementById("calib-strip"));
  mountUsbSafetyStrip(document.getElementById("usb-safety-strip"));
  mountCrossoverSafetyStrip(document.getElementById("xo-safety-strip"));
  mountVolumeFallbackStrip(document.getElementById("volume-fallback-strip"));
  mountSearch(document.getElementById("search-btn"));
  window.addEventListener("hashchange", route);
  route();
  connectStatus({
    onMessage: setStatus,
    onState: (up) => {
      setWsUp(up);
      connEl.textContent = up ? "live" : "offline";
      connEl.classList.toggle("conn-on", up);
    },
  });
}

/** The menu follows the box: a page can appear when an interface or Multichannel is switched on. */
let menuCheck = 0;
async function refreshMenu() {
  const mine = ++menuCheck;
  try {
    const next = await getManifest();
    if (mine !== menuCheck || JSON.stringify(next) === JSON.stringify(state.manifest)) return;
    state.manifest = next;
    state.settings = await get("/api/v2/settings").catch(() => state.settings);
    renderNav(current);
    emit("manifest");
  } catch {
    /* the next change tries again */
  }
}
/** Somebody uses this page: the status screens on HDMI stay awake. At most once in 30 seconds. */
let told = -Infinity;
function tellInUse() {
  if (performance.now() - told < 30000) return;
  told = performance.now();
  post("/api/kiosk/activity").catch(() => {});
}
for (const kind of ["pointerdown", "keydown", "wheel"]) window.addEventListener(kind, tellInUse, { passive: true, capture: true });

window.addEventListener("hydra:menu", refreshMenu);
window.addEventListener("hydra:audio-rescanned", refreshMenu);
subscribe((kind) => kind === "config" && state.manifest && refreshMenu());
start();
