// The temporary-settings ledger (backend: /api/v2/calibration) as seen by the v2 UI.
// The live list comes with every /ws/status frame (calibration_ledger); actions go to the API.

import { get, post } from "./api.js";
import { clear, h, toast } from "./dom.js";
import { emit, state, subscribe } from "./store.js";

export const ledger = () => state.status?.calibration_ledger || [];

/** Fresh calibration state; also updates the shell strip at once instead of on the next status frame. */
export async function getCalibration() {
  const data = await get("/api/v2/calibration");
  if (state.status && JSON.stringify(state.status.calibration_ledger) !== JSON.stringify(data.ledger)) {
    state.status = { ...state.status, calibration_ledger: data.ledger };
    emit("status");
  }
  return data;
}

export async function restoreAll(keys) {
  const res = await post("/api/v2/calibration/restore", keys ? { keys } : {});
  if (state.status && res.ledger) {
    state.status = { ...state.status, calibration_ledger: res.ledger };
    emit("status");
  }
  const failed = (res.results || []).filter((r) => r.status === "failed");
  if (failed.length) toast(`Not restored: ${failed.map((r) => `${r.key} (${r.error})`).join("; ")}`, "error");
  else toast("Temporary settings restored");
  return res;
}

export const manualDone = (keys) => post("/api/v2/calibration/manual/done", { keys });

export function ledgerItem(e) {
  return e.manual ? `${e.label} \u2014 undo this yourself` : `${e.label}: ${e.temp_text} now, normally ${e.normal_text}`;
}

/** A list of ledger entries with Restore and per-item Done (manual) buttons. */
export function ledgerList(entries, { onChange } = {}) {
  const auto = entries.filter((e) => !e.manual);
  return h(
    "div",
    { class: "ledger" },
    h(
      "ul",
      {},
      entries.map((e) =>
        h(
          "li",
          { dataset: { key: e.key } },
          h("span", {}, ledgerItem(e)),
          e.step ? h("small", { class: "muted" }, ` (${e.step})`) : null,
          e.manual
            ? h("button", { class: "btn btn-sm", type: "button", onclick: async () => { await manualDone([e.key]); onChange?.(); } }, "Done")
            : null
        )
      )
    ),
    auto.length
      ? h("button", { class: "btn btn-primary", type: "button", dataset: { action: "restore-all" }, onclick: async (ev) => { ev.target.disabled = true; try { await restoreAll(); } finally { ev.target.disabled = false; onChange?.(); } } }, "Restore now")
      : null
  );
}

/** Shell strip shown on every page while anything is temporarily changed. */
export function mountLedgerStrip(host) {
  let key = "";
  const paint = () => {
    const entries = ledger();
    const k = JSON.stringify(entries.map((e) => [e.key, e.temp_text]));
    if (k === key) return;
    key = k;
    host.hidden = entries.length === 0;
    if (!entries.length) return clear(host);
    clear(
      host,
      h("strong", {}, `Calibration: ${entries.length} setting${entries.length === 1 ? " is" : "s are"} temporarily changed.`),
      " ",
      h("a", { href: "#/calibrate/plan" }, "Review"),
      " \u00b7 ",
      entries.some((e) => !e.manual)
        ? h("button", { class: "linkbtn", type: "button", id: "strip-restore", onclick: () => restoreAll() }, "Restore now")
        : null
    );
  };
  subscribe((kind) => {
    if (kind === "status") paint();
  });
  paint();
}
