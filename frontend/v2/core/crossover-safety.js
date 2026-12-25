// Crossover / tweeter protection banner. When a crossover bus has no crossover filter (a tweeter:
// no high-pass at or above 500 Hz), the server leaves its channels out of the routing so they
// output nothing. This strip says so on every page until it is fixed.

import { clear, h } from "./dom.js";
import { state, subscribe } from "./store.js";

export function mountCrossoverSafetyStrip(host) {
  let key = "";
  const paint = () => {
    const list = state.status?.crossover_safety || [];
    const k = JSON.stringify(list);
    if (k === key) return;
    key = k;
    host.hidden = list.length === 0;
    if (!list.length) return clear(host);
    clear(
      host,
      h("strong", {}, list.some((s) => s.role === "tweeter") ? "Tweeter protection: " : list.every((s) => s.kind === "low_cut") ? "Speaker protection: " : "Crossover protection: "),
      list.map((s) => `${s.name} (${s.role}) is muted \u2014 ${s.reason}`).join("; "),
      ". ",
      h("a", { href: "#/configure/output" }, list.every((s) => s.kind === "low_cut") ? "Set the low cut" : "Set the crossover filter")
    );
  };
  subscribe((kind) => {
    if (kind === "status") paint();
  });
  paint();
}
