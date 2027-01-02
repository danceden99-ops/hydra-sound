// Calibrate -> Calibration plan: the four stages of dba_and_fir_calibration_procedure.md with
// live checks, what is temporarily changed, and the rear-delay budget.

import { post } from "../../core/api.js";
import { budgetView, frontBudgetView, frontText } from "../../core/budget.js";
import { getCalibration, ledgerList } from "../../core/calibration.js";
import { clear, h, toast } from "../../core/dom.js";
import { mountAvrHelper } from "./avr-helper.js";
import { featureAvailable } from "../../core/store.js";

const STATUS = {
  done: ["Done", "good"],
  todo: ["To do", ""],
  out_of_date: ["Out of date", "warn"],
  skipped: ["Not used", "muted"],
};

// What each stage asks of the user, from the procedure doc.
const HOWTO = {
  dba: "Bypass Room EQ, measure the fronts and the rear sub in REW, run the analyzer, then live-null the rear delay and trim at the listening position.",
  measure: "With the DBA on and Room EQ bypassed, take left and right sweeps from 15 Hz to 3 kHz or higher at the listening position, and build the FIR from them (e.g. in DecayCore).",
  fir: "Import the left and right FIR files as a Room EQ preset and turn it on. Hydra adds the FIR latency to the rear delay itself. Then take one verification sweep with everything on.",
  backup: "Save a backup so the finished calibration can be restored.",
};

const EVENT = { dba: "dba_calibrated", measure: "fir_measured", fir: "fir_verified" };
const MARK_TEXT = {
  dba: "Mark the DBA as calibrated?\n\nUse this if you calibrated it by hand or in the classic interface. The current rear delay, trim and polarity are recorded: changing them later marks the FIR stages out of date.",
  measure: "Mark the FIR measurement as taken?\n\nOnly if you measured with Room EQ bypassed (and the DBA on). Measuring with a FIR preset active builds a FIR on top of the old one (double EQ).",
  fir: "Mark the FIR as loaded and verified?\n\nThe verification sweep (everything on) should look clean before you do.",
};
const WIZARD = { dba: ["#/calibrate/dba", "DBA wizard"], measure: ["#/calibrate/room-eq", "Room EQ wizard"], fir: ["#/calibrate/room-eq", "Room EQ wizard"] };

function checkRow(c) {
  const mark = c.ok === true ? "\u2713" : c.ok === false ? "\u2717" : "\u2013";
  const cls = c.ok === true ? "ok" : c.ok === false ? "bad" : "na";
  return h("li", { class: `check ${cls}`, dataset: { check: c.id } }, h("span", { class: "mark", "aria-hidden": "true" }, mark), h("span", {}, c.label), c.detail ? h("small", { class: "muted" }, ` ${c.detail}`) : null);
}

export function mount(el) {
  const body = h("div", { class: "blocks", id: "plan" });
  const avrHost = h("div", { id: "avr-helper-host" });
  clear(
    el,
    h("h2", {}, "Calibration Plan"),
    h("p", { class: "muted" }, "Calibrate in this order: the rear DBA first (Room EQ bypassed), then measure for the FIR with the DBA on, then load and verify the FIR, then save a backup. Changing an earlier stage marks the later ones out of date."),
    body,
    avrHost
  );
  mountAvrHelper(avrHost);
  let last = "";
  let stopped = false;

  async function act(fn) {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    try {
      await fn();
    } catch (err) {
      toast(err.message || String(err), "error");
    }
    last = "";
    await load();
  }

  function stageCard(s, i, data) {
    const [label, cls] = STATUS[s.status] || [s.status, ""];
    const event = EVENT[s.id];
    const actions = [];
    if (s.status !== "skipped") {
      const wiz = WIZARD[s.id];
      if (s.microphone && featureAvailable("sub_tuning")) actions.push(h("a", { class: "btn btn-primary", href: "#/calibrate/sub-tuning" }, "Open Subwoofer Tuning"));
      if (wiz) actions.push(h("a", { class: "btn", href: wiz[0] }, `Open the ${wiz[1]}`));
      if (s.id === "measure" && s.checks.some((c) => c.id === "eq_bypassed" && c.ok === false)) {
        actions.push(
          h("button", { class: "btn", type: "button", dataset: { action: "bypass-eq" }, onclick: () => act(() => post("/api/v2/calibration/temp", { key: "eq.bypass", value: true, step: "plan/measure" })) }, "Bypass Room EQ for measuring")
        );
      }
      if (event && s.status !== "done") {
        actions.push(
          h("button", { class: "btn", type: "button", dataset: { action: `mark-${s.id}` }, onclick: () => { if (window.confirm(MARK_TEXT[s.id])) act(() => post("/api/v2/calibration/mark", { event })); } }, "Mark as done")
        );
      }
      if (event && s.status !== "todo") {
        actions.push(h("button", { class: "btn linkish", type: "button", dataset: { action: `unmark-${s.id}` }, onclick: () => act(() => post("/api/v2/calibration/mark", { event, done: false })) }, "Clear"));
      }
      if (s.id === "backup") {
        actions.push(
          h("button", { class: "btn btn-primary", type: "button", dataset: { action: "backup" }, onclick: () => act(async () => { const r = await post("/api/system/backups/create"); if (r.ok === false) throw new Error(r.error || "Backup failed"); toast(`Saved ${r.filename || "backup"}`); }) }, "Save a backup now"),
          h("a", { class: "btn", href: "#/maintain/backup" }, "Backups")
        );
      }
    }
    return h(
      "section",
      { class: `block stage stage-${s.status}${data.plan.current === s.id ? " current" : ""}`, id: `stage-${s.id}` },
      h("header", {}, h("h3", {}, `${i + 1}. ${s.title}`, s.subtitle ? h("small", { class: "muted" }, ` \u2014 ${s.subtitle}`) : null), h("span", { class: `badge ${cls}`, dataset: { status: s.status } }, label)),
      h(
        "div",
        { class: "block-body" },
        s.reason ? h("p", { class: `note${s.status === "out_of_date" ? " warn" : ""}` }, s.reason) : null,
        s.status !== "skipped" ? h("p", { class: "muted small" }, HOWTO[s.id]) : null,
        s.checks.length ? h("ul", { class: "checks" }, s.checks.map(checkRow)) : null,
        s.done_at ? h("p", { class: "muted small" }, `Done ${new Date(s.done_at).toLocaleString()}`) : null,
        actions.length ? h("div", { class: "buttons" }, actions) : null
      )
    );
  }

  function render(data) {
    const ledger = data.ledger || [];
    clear(
      body,
      ledger.length
        ? h("section", { class: "block ledger-block", id: "block-ledger" }, h("header", {}, h("h3", {}, "Temporarily changed"), h("span", { class: "summary" }, `${ledger.length} item${ledger.length === 1 ? "" : "s"}`)), h("div", { class: "block-body" }, h("p", { class: "muted small" }, "Put these back when you finish, or now if you stopped half-way."), ledgerList(ledger, { onChange: () => { last = ""; load(); } })))
        : null,
      data.plan.stages.map((s, i) => stageCard(s, i, data)),
      data.front_budget
        ? h("section", { class: "block", id: "block-front-budget" }, h("header", {}, h("h3", {}, "Front delay budget"), h("span", { class: "summary" }, `${data.front_budget.latency_mode}: ${frontText(data.front_budget)}`)), h("div", { class: "block-body" }, frontBudgetView(data.front_budget)))
        : null,
      data.budget
        ? h("section", { class: "block", id: "block-budget" }, h("header", {}, h("h3", {}, "Rear delay budget"), h("span", { class: "summary" }, `${data.budget.rear_delay_ms.toFixed(2)} ms (set)`)), h("div", { class: "block-body" }, budgetView(data.budget)))
        : null,
      featureAvailable("test_signals") ? h("p", { class: "muted small" }, "Tones for live nulling and level checks: ", h("a", { href: "#/calibrate/test-signals" }, "Test signals"), ".") : null
    );
  }

  async function load() {
    if (stopped) return;
    let data;
    try {
      data = await getCalibration();
    } catch (err) {
      clear(body, h("p", { class: "note warn" }, `Could not load the calibration state: ${err.message}`));
      return;
    }
    const key = JSON.stringify(data);
    if (key === last) return;
    if (body.contains(document.activeElement) && document.activeElement !== body && last) return; // do not rebuild under a pressed button
    last = key;
    render(data);
  }

  load();
  const timer = setInterval(load, 3000);
  return () => {
    stopped = true;
    clearInterval(timer);
  };
}
