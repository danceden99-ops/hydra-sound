// Helpers for pages made of actions (buttons that do something now) rather than settings
// that wait for the Apply bar: Updates, Backup, Logs & health, parts of System.

import { ApiError } from "./api.js";
import { h, toast } from "./dom.js";

/** A block that holds actions and read-outs. Same look as a settings block. */
export function card(id, title, summary, ...children) {
  return h(
    "section",
    { class: "block", id: `block-${id}` },
    h("header", {}, h("h3", {}, title), h("span", { class: "summary" }, summary || "")),
    h("div", { class: "block-body" }, children)
  );
}

export const errText = (err) => (err instanceof ApiError ? err.message : err?.message || String(err));

/** A button that runs an async function, stays disabled meanwhile and reports failures. */
export function actionButton(label, fn, { id, kind = "", title } = {}) {
  const btn = h("button", { class: `btn ${kind}`.trim(), type: "button", id, title }, label);
  btn.addEventListener("click", async () => {
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      await fn(btn);
    } catch (err) {
      toast(errText(err), "error");
    } finally {
      btn.disabled = false;
    }
  });
  return btn;
}

/** Run fn every ms until the returned stop() is called. Runs once immediately. */
export function every(fn, ms) {
  let stopped = false;
  const tick = async () => {
    if (stopped) return;
    try {
      await fn();
    } catch {
      /* a failed poll just tries again */
    }
  };
  tick();
  const timer = setInterval(tick, ms);
  return () => {
    stopped = true;
    clearInterval(timer);
  };
}

export function fmtBytes(n) {
  if (!Number.isFinite(n)) return "";
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
}

export function fmtUptime(seconds) {
  if (!Number.isFinite(seconds)) return "";
  const d = Math.floor(seconds / 86400);
  const hh = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  return d ? `${d} d ${hh} h` : hh ? `${hh} h ${m} min` : `${m} min`;
}

/** A definition grid of label/value pairs. Rows with an empty value are skipped. */
export function facts(rows) {
  return h(
    "dl",
    { class: "facts" },
    rows
      .filter(([, v]) => v !== undefined && v !== null && v !== "")
      .map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])
  );
}

/** Flatten the scalar values of an object into "key: value" text (for loosely shaped results). */
export function flat(obj, max = 12) {
  const out = [];
  const walk = (o, prefix) => {
    for (const [k, v] of Object.entries(o || {})) {
      if (out.length >= max) return;
      if (v && typeof v === "object" && !Array.isArray(v)) walk(v, `${prefix}${k.replace(/_/g, " ")} `);
      else if (v !== null && v !== undefined && v !== "" && !Array.isArray(v)) out.push(`${prefix}${k.replace(/_/g, " ")}: ${v}`);
    }
  };
  walk(obj, "");
  return out;
}

/** Wait until the box answers again (after a restart), then call done(). */
export function waitForBox(done, { tries = 40, every: ms = 2000 } = {}) {
  let n = 0;
  const timer = setInterval(async () => {
    n++;
    try {
      const res = await fetch("/api/system/version", { cache: "no-store" });
      if (res.ok) {
        clearInterval(timer);
        done(true);
      }
    } catch {
      /* still restarting */
    }
    if (n >= tries) {
      clearInterval(timer);
      done(false);
    }
  }, ms);
  return () => clearInterval(timer);
}
