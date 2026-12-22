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

const FRONT_SOURCE = {
  configured: ["configured", "Set in your Room EQ preset"],
  automatic: ["estimated", "Computed by Hydra from latency mode, sample rate, and active FIR"],
};

export function frontBudgetView(fb) {
  if (!fb) return null;
  const rows = (fb.terms || []).map((t) =>
    h(
      "tr",
      { dataset: { term: t.id } },
      h("td", {}, t.label),
      h("td", { class: "num" }, ms(t.ms)),
      h("td", {}, h("span", { class: `tag tag-${t.source}`, title: FRONT_SOURCE[t.source]?.[1] || "" }, FRONT_SOURCE[t.source]?.[0] || t.source))
    )
  );
  const totalRow = h(
    "tr",
    { class: "total" },
    h("td", {}, "Estimated front delay (\u0394T_hydra)"),
    h("td", { class: "num", id: "front-budget-total" }, `${fb.total_ms.toFixed(2)} ms`),
    h("td", { class: "muted small" }, `${fb.rate_source === "assumed" ? "at 48 kHz assumed" : `${fb.sample_rate} Hz ${fb.rate_source}`}`)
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
          h("td", {}, "AVR Lip Sync (Manual est.)"),
          h("td", { class: "num" }, `${a.suggested_lipsync_ms} ms`),
          h("td", { class: "muted small" }, `baseline ${a.baseline_lipsync_ms} ms (${a.baseline_lipsync_mode || "?"})`)
        )
      );
    }
  }
  return h(
    "div",
    { class: "budget", id: "front-delay-budget" },
    h("table", {}, h("tbody", {}, ...rows, totalRow, ...avrRows)),
    (fb.warnings || []).map((w) => h("p", { class: "note warn" }, w)),
    h("p", { class: "muted small" }, "Block queueing uses ~2\u00d7 CamillaDSP chunksize (standard for FIR, low / lowest for Home Theater video). Actual USB/DAC buffering adds a small constant offset.")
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
          h("td", {}, h("span", { class: `tag tag-${t.source}` }, FRONT_SOURCE[t.source]?.[0] || t.source))
        )
      );
    }
    rows.push(
      h(
        "tr",
        { class: "total" },
        h("td", {}, "Estimated front delay (\u0394T_hydra)"),
        h("td", { class: "num" }, `${front.total_ms.toFixed(2)} ms`),
        h("td", { class: "muted small" }, front.rate_source === "assumed" ? "at 48 kHz assumed" : `${front.sample_rate} Hz`)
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
            h("td", {}, "AVR Lip Sync (Manual est.)"),
            h("td", { class: "num" }, `${a.suggested_lipsync_ms} ms`),
            h("td", { class: "muted small" }, `base ${a.baseline_lipsync_ms} ms (${a.baseline_lipsync_mode || "?"})`)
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
          h("td", {}, h("span", { class: `tag tag-${t.source}` }, SOURCE[t.source]?.[0] || t.source))
        )
      );
    }
    rows.push(
      h(
        "tr",
        {},
        h("td", {}, rear.adjustment_label),
        h("td", { class: "num" }, ms(rear.adjustment_ms)),
        h("td", {}, h("span", { class: "tag tag-measured" }, "tuned"))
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
    warns.map((w) => h("p", { class: "note warn" }, w))
  );
}

export function formatDelayOneLiner(front, rear) {
  if (!front && !rear) return "";
  const parts = [];
  if (front) {
    const label = front.profile_name ? `${front.profile_name} (${front.latency_mode})` : front.latency_mode;
    parts.push(`${label}: Front ~${front.total_ms.toFixed(1)} ms`);
  }
  if (rear) {
    parts.push(`Rear DBA ${rear.rear_delay_ms.toFixed(2)} ms`);
  }
  if (front?.avr?.suggested_lipsync_ms !== null && front?.avr?.suggested_lipsync_ms !== undefined) {
    parts.push(`AVR Lip Sync ~${front.avr.suggested_lipsync_ms} ms`);
  }
  return parts.join(" \u00b7 ");
}
