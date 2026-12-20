// The rear-delay budget (backend: calibration.rear_delay_budget): how rear_delay_ms is made up.

import { h } from "./dom.js";

const SOURCE = {
  configured: ["configured", "Set by you (room length, link offset, rear DAC)"],
  automatic: ["automatic", "Measured by Hydra from the active FIR preset"],
  measured: ["measured", "Measured"],
};
const ms = (v) => `${v >= 0 ? "+" : "\u2212"}${Math.abs(v).toFixed(2)} ms`;

export function budgetView(b) {
  if (!b) return null;
  return h(
    "div",
    { class: "budget", id: "rear-delay-budget" },
    h(
      "table",
      {},
      h(
        "tbody",
        {},
        b.terms.map((t) =>
          h("tr", { dataset: { term: t.id } }, h("td", {}, t.label), h("td", { class: "num" }, ms(t.ms)), h("td", {}, h("span", { class: `tag tag-${t.source}`, title: SOURCE[t.source]?.[1] || "" }, SOURCE[t.source]?.[0] || t.source)))
        ),
        h("tr", { class: "sub" }, h("td", {}, "Computed delay"), h("td", { class: "num" }, `${b.baseline_ms.toFixed(2)} ms`), h("td", {})),
        h("tr", { dataset: { term: "adjustment" } }, h("td", {}, b.adjustment_label), h("td", { class: "num" }, ms(b.adjustment_ms)), h("td", {}, h("span", { class: "tag tag-measured", title: "Set by the analyzer or by live nulling" }, "tuned"))),
        h("tr", { class: "total" }, h("td", {}, "Rear delay now"), h("td", { class: "num", id: "budget-total" }, `${b.rear_delay_ms.toFixed(2)} ms`), h("td", { class: "muted small" }, `limit ${b.limit_ms} ms`))
      )
    ),
    b.warnings.map((w) => h("p", { class: "note warn" }, w)),
    h("p", { class: "muted small" }, "When a FIR preset is turned on or changed, its latency is added to the rear delay automatically and sent to the rear node, so the rear sub stays aligned.")
  );
}
