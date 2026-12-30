// Maintain -> Reporting: Weekly Health & Utilization Digest settings, preview, and test send.

import { get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";

const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

export function mount(el) {
  let state = null;
  let previewMode = "html";
  let lastData = null;

  const body = h("div", { class: "blocks" });
  clear(
    el,
    h("h2", {}, "Reporting"),
    h(
      "p",
      { class: "muted" },
      "Weekly Health & Utilization Digest (RAM-first, IDLE-only). Optionally runs stale safe network confidence tests (PTP and AES67 only — never ADAT or audio playback) before sending."
    ),
    body
  );

  async function load() {
    try {
      state = await get("/api/v2/reporting");
      render();
    } catch (err) {
      clear(body, h("p", { class: "note warn" }, `Could not load reporting settings: ${err.message}`));
    }
  }

  async function save(payload) {
    try {
      state = await put("/api/v2/reporting", payload);
      toast("Reporting settings saved.");
      render();
    } catch (err) {
      toast(err.message || String(err), "error");
    }
  }

  async function runGenerate() {
    try {
      const res = await post("/api/v2/reporting/generate", {});
      toast(`Generated: ${res.subject}`);
      await load();
      await loadPreview();
    } catch (err) {
      toast(err.message || String(err), "error");
    }
  }

  async function runSendNow() {
    try {
      toast("Generating and sending report...");
      const res = await post("/api/v2/reporting/send-now", {});
      toast(res.status || "Report sent.");
      await load();
      await loadPreview();
    } catch (err) {
      toast(err.message || String(err), "error");
      await load();
    }
  }

  async function runTest() {
    try {
      const res = await post("/api/v2/reporting/test", {});
      toast(res.status || "Test digest sent.");
      await load();
    } catch (err) {
      toast(err.message || String(err), "error");
      await load();
    }
  }

  async function loadPreview() {
    try {
      lastData = await get("/api/v2/reporting/last");
      render();
    } catch {
      lastData = null;
      toast("No digest generated yet.", "warn");
    }
  }

  function render() {
    if (!state) return;
    const c = state.config;
    const s = state.scheduler;

    const enabled = h("input", { type: "checkbox", checked: c.enabled });
    const defer = h("input", { type: "checkbox", checked: c.defer_while_playing });
    const day = h(
      "select",
      {},
      DAYS.map((d, i) => h("option", { value: i, selected: i === c.day_of_week }, d))
    );
    const hour = h("input", { type: "number", min: 0, max: 23, value: c.hour });
    const minute = h("input", { type: "number", min: 0, max: 59, value: c.minute });
    const backupDays = h("input", { type: "number", min: 1, max: 365, value: c.backup_stale_days });

    const autoTests = h("input", { type: "checkbox", checked: c.auto_confidence_tests });
    const maxAge = h("input", { type: "number", min: 1, max: 90, value: c.confidence_max_age_days });
    const testSec = h("input", { type: "number", min: 10, max: 300, value: c.confidence_test_seconds });
    const alertOffline = h("input", { type: "checkbox", checked: c.alert_follower_offline });
    const alertVolt = h("input", { type: "checkbox", checked: c.alert_undervoltage });
    const alertStop = h("input", { type: "checkbox", checked: c.alert_output_check_stop });
    const alertXrun = h("input", { type: "checkbox", checked: c.alert_xrun_storm });

    const delivery = h(
      "select",
      {},
      [
        ["smtp", "Direct SMTP (preferred)"],
        ["home_assistant", "Home Assistant notification"],
        ["preview_only", "Local preview only"],
      ].map(([v, label]) => h("option", { value: v, selected: v === c.delivery }, label))
    );
    const smtpHost = h("input", { type: "text", value: c.smtp_host || "", placeholder: "smtp.gmail.com" });
    const smtpPort = h("input", { type: "number", min: 1, max: 65535, value: c.smtp_port });
    const smtpTls = h(
      "select",
      {},
      [
        ["starttls", "STARTTLS"],
        ["ssl", "SSL/TLS"],
        ["none", "None"],
      ].map(([v, label]) => h("option", { value: v, selected: v === c.smtp_tls }, label))
    );
    const smtpUser = h("input", { type: "text", value: c.smtp_user || "", placeholder: "user@example.com" });
    const smtpPass = h("input", {
      type: "password",
      value: "",
      placeholder: state.has_smtp_password ? "Saved (leave blank to keep)" : "App password",
    });
    const smtpFrom = h("input", { type: "text", value: c.smtp_from || "", placeholder: "hydrasound@example.com" });
    const smtpTo = h("input", { type: "text", value: c.smtp_to || "", placeholder: "you@example.com" });

    const onSave = () =>
      save({
        enabled: enabled.checked,
        defer_while_playing: defer.checked,
        day_of_week: Number(day.value),
        hour: Number(hour.value),
        minute: Number(minute.value),
        backup_stale_days: Number(backupDays.value),
        auto_confidence_tests: autoTests.checked,
        confidence_max_age_days: Number(maxAge.value),
        confidence_test_seconds: Number(testSec.value),
        alert_follower_offline: alertOffline.checked,
        alert_undervoltage: alertVolt.checked,
        alert_output_check_stop: alertStop.checked,
        alert_xrun_storm: alertXrun.checked,
        delivery: delivery.value,
        smtp_host: smtpHost.value.trim(),
        smtp_port: Number(smtpPort.value),
        smtp_tls: smtpTls.value,
        smtp_user: smtpUser.value.trim(),
        smtp_password: smtpPass.value || undefined,
        smtp_from: smtpFrom.value.trim(),
        smtp_to: smtpTo.value.trim(),
      });

    const field = (label, input) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), input);

    const previewEl = lastData
      ? h(
          "section",
          { class: "block" },
          h("header", {}, h("h3", {}, "Last Generated Digest"), h("span", { class: "summary" }, lastData.payload?.status || "")),
          h(
            "div",
            { class: "block-body" },
            h(
              "div",
              { class: "btnrow" },
              h("button", { class: "btn", type: "button", onclick: () => { previewMode = "html"; render(); } }, "HTML"),
              h("button", { class: "btn", type: "button", onclick: () => { previewMode = "text"; render(); } }, "Plain Text")
            ),
            previewMode === "text"
              ? h("pre", { class: "code", style: "white-space:pre-wrap;max-height:420px;overflow:auto;" }, lastData.text || "")
              : h("iframe", {
                  srcdoc: lastData.html || "",
                  style: "width:100%;height:420px;border:1px solid #30363d;border-radius:6px;background:#fff;",
                  sandbox: "",
                })
          )
        )
      : null;

    clear(
      body,
      h(
        "section",
        { class: "block" },
        h("header", {}, h("h3", {}, "Schedule & Idle Confidence Tests"), h("span", { class: "summary" }, c.enabled ? "Enabled" : "Off")),
        h(
          "div",
          { class: "block-body" },
          h("div", { class: "btnrow" }, h("label", {}, enabled, " Enable weekly digest"), h("label", {}, defer, " Defer while playing")),
          h("div", { class: "fields" }, field("Day", day), field("Hour (0–23)", hour), field("Minute (0–59)", minute), field("Backup stale after (days)", backupDays)),
          h("hr"),
          h("div", { class: "btnrow" }, h("label", {}, autoTests, " Auto-run stale safe confidence tests while IDLE (PTP & AES67 only)")),
          h("div", { class: "fields" }, field("Run if older than (days)", maxAge), field("Test duration (s)", testSec)),
          h("hr"),
          h(
            "div",
            { class: "btnrow" },
            h("label", {}, alertOffline, " Alert: Follower offline"),
            h("label", {}, alertVolt, " Alert: Undervoltage"),
            h("label", {}, alertStop, " Alert: Output Checker stop"),
            h("label", {}, alertXrun, " Alert: XRUN storm")
          )
        )
      ),
      h(
        "section",
        { class: "block" },
        h("header", {}, h("h3", {}, "Delivery"), h("span", { class: "summary" }, c.delivery)),
        h(
          "div",
          { class: "block-body" },
          h(
            "div",
            { class: "fields" },
            field("Method", delivery),
            field("SMTP host", smtpHost),
            field("SMTP port", smtpPort),
            field("Encryption", smtpTls),
            field("SMTP user", smtpUser),
            field("SMTP password", smtpPass),
            field("From address", smtpFrom),
            field("To address", smtpTo)
          ),
          h("p", { class: "muted small" }, "SMTP password is stored in secrets.json (mode 0600) and excluded from backups."),
          s.last_delivery_status ? h("p", { class: "note small" }, `Last delivery: ${s.last_delivery_status}`) : null,
          s.last_error ? h("p", { class: "note warn small" }, `Last error: ${s.last_error}`) : null,
          s.deferred ? h("p", { class: "note small" }, "Digest is deferred until playback stops.") : null,
          h(
            "div",
            { class: "btnrow" },
            h("button", { class: "btn btn-primary", type: "button", onclick: onSave }, "Save settings"),
            h("button", { class: "btn", type: "button", onclick: runSendNow }, "Send Email Report Now"),
            h("button", { class: "btn", type: "button", onclick: runGenerate }, "Generate preview"),
            h("button", { class: "btn", type: "button", onclick: runTest }, "Send Test Digest Now"),
            h("button", { class: "btn", type: "button", onclick: loadPreview }, "View Last Generated Digest")
          )
        )
      ),
      previewEl
    );
  }

  load();
}
