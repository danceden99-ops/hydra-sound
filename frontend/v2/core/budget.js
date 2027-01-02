// The delay budgets (backend: calibration.front_delay_budget and rear_delay_budget), and where each figure comes from.

import { h } from "./dom.js";
import { featureAvailable } from "./store.js";

// Where a figure comes from. Green is only for what was really measured.
const KIND = {
  measured: ["measured", "Measured by sound, with the Latency Test"],
  measured_plus: ["measured + calculated", "The Latency Test, plus delays that Hydra adds on purpose"],
  estimated: ["estimated", "Worked out, not measured. It can be several ms off"],
  calculated: ["calculated", "Exact, from the settings or the FIR file. Not a measurement"],
  automatic: ["calculated", "Exact, read from the FIR file. Not a measurement"],
  configured: ["your setting", "A value from your settings. Not a measurement"],
  tuned: ["tuned", "Set by the analyzer, by live nulling or by hand"],
};
export const kindTag = (kind) => h("span", { class: `tag tag-${kind}`, title: KIND[kind]?.[1] || "" }, KIND[kind]?.[0] || kind);
/** "40.6 ms (measured)" or "~40.0 ms (estimated)" */
export const frontText = (f) => `${f.total_source === "estimated" ? "~" : ""}${f.total_ms.toFixed(1)} ms (${KIND[f.total_source]?.[0] || "estimated"})`;
const KEY = "Measured: timed with real sound. Estimated: worked out, can be several ms off. Calculated: exact, from settings or files.";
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
          h("tr", { dataset: { term: t.id } }, h("td", {}, t.label), h("td", { class: "num" }, ms(t.ms)), h("td", {}, kindTag(t.source)))
        ),
        h("tr", { class: "sub" }, h("td", {}, "Computed delay"), h("td", { class: "num" }, `${b.baseline_ms.toFixed(2)} ms`), h("td", {})),
        h("tr", { dataset: { term: "adjustment" } }, h("td", {}, b.adjustment_label), h("td", { class: "num" }, ms(b.adjustment_ms)), h("td", {}, kindTag("tuned"))),
        h("tr", { class: "total" }, h("td", {}, "Rear delay now"), h("td", { class: "num", id: "budget-total" }, `${b.rear_delay_ms.toFixed(2)} ms`), h("td", { class: "muted small" }, `limit ${b.limit_ms} ms`))
      )
    ),
    b.warnings.map((w) => h("p", { class: "note warn" }, w)),
    h("p", { class: "muted small" }, "This is the delay that Hydra sets, not a measurement. When the rear sub really plays is in the rear box's log, in the lines \u201crear timing\u201d. When a FIR preset is turned on or changed, its latency is added to the rear delay automatically and sent to the rear node, so the rear sub stays aligned.")
  );
}

function frontNotes(fb) {
  return [
    h("p", { class: "muted small", id: "front-basis" }, fb.basis, " ", featureAvailable("latency_test") ? h("a", { href: "#/calibrate/latency" }, "Latency Test") : null),
    fb.avr?.suggested_lipsync_ms !== null && fb.avr?.suggested_lipsync_ms !== undefined
      ? h("p", { class: "muted small", id: "lipsync-basis" }, "AVR Lip Sync is the AVR's old value minus Hydra's delay. It is only right if the old value was right, and an automatic value often is not. ", featureAvailable("lip_sync") ? ["To measure it at your seat: ", h("a", { href: "#/calibrate/lipsync" }, "Lip Sync (iPhone)"), "."] : null)
      : null,
    h("p", { class: "muted small" }, KEY),
  ];
}

export function frontBudgetView(fb) {
  if (!fb) return null;
  const rows = (fb.terms || []).map((t) =>
    h(
      "tr",
      { dataset: { term: t.id } },
      h("td", {}, t.label),
      h("td", { class: "num" }, ms(t.ms)),
      h("td", {}, kindTag(t.source))
    )
  );
  const totalRow = h(
    "tr",
    { class: "total" },
    h("td", {}, "Front delay, line input to output (\u0394T_hydra)"),
    h("td", { class: "num", id: "front-budget-total" }, `${fb.total_ms.toFixed(2)} ms`),
    h("td", {}, kindTag(fb.total_source))
  );
  const avrRows = [];
  if (fb.avr) {
    const a = fb.avr;
    if (a.front_vs_center_ft !== null && a.front_vs_center_ft !== undefined) {
      avrRows.push(
        h(
          "tr",
          { class: "sub" },
          h("td", {}, `AVR Front L/R vs Center (${(a.pattern || "").replace("_", " ")})`),
          h("td", { class: "num" }, `${a.front_vs_center_ft >= 0 ? "+" : ""}${a.front_vs_center_ft.toFixed(1)} ft`),
          h("td", { class: "muted small" }, `F ${a.front_avg_ft} ft \u00b7 C ${a.center_ft} ft`)
        )
      );
    }
    if (a.suggested_lipsync_ms !== null && a.suggested_lipsync_ms !== undefined) {
      avrRows.push(
        h(
          "tr",
          { class: "sub" },
          h("td", {}, "AVR Lip Sync for this profile (Manual)"),
          h("td", { class: "num" }, `${a.suggested_lipsync_ms} ms`),
          h("td", {}, kindTag("estimated"), h("span", { class: "muted small" }, ` AVR before: ${a.baseline_lipsync_ms} ms (${a.baseline_lipsync_mode || "?"})`))
        )
      );
    }
  }
  return h(
    "div",
    { class: "budget", id: "front-delay-budget" },
    h("table", {}, h("tbody", {}, ...rows, totalRow, ...avrRows)),
    (fb.warnings || []).map((w) => h("p", { class: "note warn" }, w)),
    frontNotes(fb)
  );
}

export function delaySummaryTableView(front, rear) {
  if (!front && !rear) return h("p", { class: "muted small" }, "Delay budget unavailable.");
  const rows = [];
  if (front) {
    rows.push(h("tr", { class: "sub" }, h("td", { colSpan: 3 }, h("strong", {}, `Front L/R Path${front.profile_name ? ` \u2014 ${front.profile_name}` : ""} (${front.latency_mode})`))));
    for (const t of front.terms || []) {
      rows.push(
        h(
          "tr",
          {},
          h("td", {}, t.label),
          h("td", { class: "num" }, ms(t.ms)),
          h("td", {}, kindTag(t.source))
        )
      );
    }
    rows.push(
      h(
        "tr",
        { class: "total" },
        h("td", {}, "Front delay, line input to output (\u0394T_hydra)"),
        h("td", { class: "num" }, `${front.total_ms.toFixed(2)} ms`),
        h("td", {}, kindTag(front.total_source))
      )
    );
    if (front.avr) {
      const a = front.avr;
      if (a.front_vs_center_ft !== null && a.front_vs_center_ft !== undefined) {
        rows.push(
          h(
            "tr",
            {},
            h("td", {}, "AVR Front L/R vs Center"),
            h("td", { class: "num" }, `${a.front_vs_center_ft >= 0 ? "+" : ""}${a.front_vs_center_ft.toFixed(1)} ft`),
            h("td", { class: "muted small" }, `Hydra \u2248 ${a.delta_hydra_ft} ft`)
          )
        );
      }
      if (a.suggested_lipsync_ms !== null && a.suggested_lipsync_ms !== undefined) {
        rows.push(
          h(
            "tr",
            {},
            h("td", {}, "AVR Lip Sync for this profile (Manual)"),
            h("td", { class: "num" }, `${a.suggested_lipsync_ms} ms`),
            h("td", {}, kindTag("estimated"), h("span", { class: "muted small" }, ` AVR before: ${a.baseline_lipsync_ms} ms (${a.baseline_lipsync_mode || "?"})`))
          )
        );
      }
    }
  }
  if (rear) {
    rows.push(h("tr", { class: "sub" }, h("td", { colSpan: 3 }, h("strong", {}, "Rear DBA Branch"))));
    for (const t of rear.terms || []) {
      rows.push(
        h(
          "tr",
          {},
          h("td", {}, t.label),
          h("td", { class: "num" }, ms(t.ms)),
          h("td", {}, kindTag(t.source))
        )
      );
    }
    rows.push(
      h(
        "tr",
        {},
        h("td", {}, rear.adjustment_label),
        h("td", { class: "num" }, ms(rear.adjustment_ms)),
        h("td", {}, kindTag("tuned"))
      )
    );
    rows.push(
      h(
        "tr",
        { class: "total" },
        h("td", {}, "Rear delay now"),
        h("td", { class: "num" }, `${rear.rear_delay_ms.toFixed(2)} ms`),
        h("td", { class: "muted small" }, `limit ${rear.limit_ms} ms`)
      )
    );
  }
  const warns = [...(front?.warnings || []), ...(rear?.warnings || [])];
  return h(
    "div",
    { class: "budget", id: "delay-summary-table" },
    h("table", {}, h("tbody", {}, ...rows)),
    front ? frontNotes(front) : null,
    warns.map((w) => h("p", { class: "note warn" }, w))
  );
}

export function formatDelayOneLiner(front, rear) {
  if (!front && !rear) return "";
  const parts = [];
  if (front) {
    const label = front.profile_name ? `${front.profile_name} (${front.latency_mode})` : front.latency_mode;
    parts.push(`${label}: Front ${frontText(front)}`);
  }
  if (rear) {
    parts.push(`Rear DBA ${rear.rear_delay_ms.toFixed(2)} ms (set)`);
  }
  if (front?.avr?.suggested_lipsync_ms !== null && front?.avr?.suggested_lipsync_ms !== undefined) {
    parts.push(`AVR Lip Sync ~${front.avr.suggested_lipsync_ms} ms (estimated)`);
  }
  return parts.join(" \u00b7 ");
}
