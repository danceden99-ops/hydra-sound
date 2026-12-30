// Configure -> Remote & HA: the IR remote and the Home Assistant push. Settings go through
// the Apply bar; learning keys and the connection test are live actions.

import { get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, number, secret, select, text, toggle } from "../../core/forms.js";
import { value } from "../../core/pending.js";
import { rerender } from "../../core/render.js";
import { featureAvailable, state, subscribe } from "../../core/store.js";

const LEARN = [
  ["vol_up", "Volume +"],
  ["vol_down", "Volume \u2212"],
  ["mute", "Mute (toggle)"],
  ["input_select", "External Input ON"],
  ["input_release", "External Input OFF"],
  ["profile_music", "Profile: Music"],
  ["profile_home_theater", "Profile: Home Theater"],
  ["profile_custom", "Profile: Custom"],
];

const kv = (obj) =>
  Object.entries(obj || {})
    .filter(([, v]) => v !== null && v !== undefined && v !== "" && typeof v !== "object")
    .map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`)
    .join(" \u00b7 ");

function irBlock() {
  const mode = value("ir.mode");
  const flirc = mode === "flirc";
  const profiles = state.config?.profiles?.profiles || [];
  const profileOptions = [
    { value: "", label: "(none selected)" },
    ...profiles.map((p) => ({ value: p.id, label: p.name || p.id })),
  ];
  return block({
    sections: ["ir"],
    skip: [
      "ir.gpio_pin",
      "ir.custom_profile_id",
      "ir.flirc_key_vol_up",
      "ir.flirc_key_vol_down",
      "ir.flirc_key_mute",
      "ir.flirc_key_mute_on",
      "ir.flirc_key_mute_off",
      "ir.flirc_key_input_select",
      "ir.flirc_key_input_release",
      "ir.flirc_key_input_toggle",
      "ir.flirc_key_profile_cycle",
      "ir.flirc_key_profile_music",
      "ir.flirc_key_profile_home_theater",
      "ir.flirc_key_profile_custom",
    ],
    id: "ir",
    title: "IR remote",
    summary: mode === "disabled" ? "Off" : mode === "gpio" ? `GPIO pin ${value("ir.gpio_pin")}` : "FLIRC USB receiver",
    basic: [
      select("@ir.mode", "Receiver", [
        { value: "disabled", label: "Off" },
        { value: "flirc", label: "FLIRC USB receiver" },
        { value: "gpio", label: "GPIO infra-red receiver" },
      ]),
      mode === "gpio" ? number("@ir.gpio_pin", "GPIO pin", { min: 2, max: 27, hint: "BCM pin number the receiver's data line is wired to." }) : null,
      mode !== "disabled"
        ? select("@ir.custom_profile_id", "Custom profile IR button", profileOptions, {
            hint: "Which defined DSP profile the discrete 'Profile: Custom' IR command activates.",
          })
        : null,
    ],
    advanced: flirc
      ? [
          text("@ir.flirc_key_vol_up", "Volume + key", { advanced: true }),
          text("@ir.flirc_key_vol_down", "Volume \u2212 key", { advanced: true }),
          text("@ir.flirc_key_mute", "Mute (toggle) key", { advanced: true }),
          text("@ir.flirc_key_input_select", "External Input ON key", { advanced: true }),
          text("@ir.flirc_key_input_release", "External Input OFF key", { advanced: true }),
          text("@ir.flirc_key_profile_music", "Profile: Music key", { advanced: true }),
          text("@ir.flirc_key_profile_home_theater", "Profile: Home Theater key", { advanced: true }),
          text("@ir.flirc_key_profile_custom", "Profile: Custom key", { advanced: true }),
          text("@ir.flirc_key_input_toggle", "Legacy input toggle key", { advanced: true }),
          text("@ir.flirc_key_profile_cycle", "Legacy profile cycle key", { advanced: true }),
        ]
      : [],
  });
}

function haBlock() {
  const enabled = value("home_assistant.enabled");
  return block({
    sections: ["home_assistant"],
    id: "ha",
    title: "Home Assistant",
    summary: enabled ? value("home_assistant.url") || "On, no URL" : "Off",
    basic: [
      toggle("@home_assistant.enabled", "Push status to Home Assistant"),
      text("@home_assistant.url", "URL", { hint: "For example http://homeassistant.local:8123" }),
      secret("@home_assistant.token", "Long-lived access token"),
      h("div", { class: "field" }, h("button", { class: "btn", type: "button", id: "ha-test" }, "Test connection"), h("div", { class: "small", id: "ha-test-out", "aria-live": "polite" }, h("span", { class: "muted" }, "Tests the saved REST and MQTT settings.")), h("p", { class: "muted small", id: "ha-status" })),
    ],
    advanced: [
      text("@home_assistant.entity_prefix", "Entity prefix", { advanced: true }),
      number("@home_assistant.push_interval_s", "Push every", { min: 2, max: 300, unit: "s", advanced: true }),
      toggle("@home_assistant.verify_ssl", "Verify the TLS certificate", { advanced: true }),
      toggle("@home_assistant.mqtt_enabled", "MQTT Auto-Discovery (creates HA Device card)", { advanced: true }),
      text("@home_assistant.mqtt_host", "MQTT broker host", { hint: "For example 192.168.121.122", advanced: true }),
      number("@home_assistant.mqtt_port", "MQTT port", { min: 1, max: 65535, advanced: true }),
      text("@home_assistant.mqtt_user", "MQTT username", { advanced: true }),
      h(
        "div",
        { class: "field", dataset: { advanced: "1" } },
        h("label", { class: "field-label", for: "ha-mqtt-pass" }, "MQTT password"),
        h(
          "div",
          { class: "buttons", style: "margin-top:4px" },
          h("input", {
            type: "password",
            id: "ha-mqtt-pass",
            autocomplete: "new-password",
            placeholder: "Saved in secrets.json (mode 0600)",
            style: "flex:1;min-width:180px",
          }),
          h("button", { class: "btn", type: "button", id: "ha-mqtt-pass-save" }, "Save password"),
          h("button", { class: "btn", type: "button", id: "ha-mqtt-pass-clear" }, "Clear")
        ),
        h("p", { class: "muted small", id: "ha-mqtt-pass-msg", "aria-live": "polite" }, "Stored in secrets.json (excluded from backups).")
      ),
      toggle("@home_assistant.mqtt_tls", "MQTT TLS", { advanced: true }),
      text("@home_assistant.mqtt_discovery_prefix", "MQTT discovery prefix", { advanced: true }),
    ],
  });
}

export function mount(el) {
  const blocks = h("div", { class: "blocks", id: "remote-blocks" });
  const learn = h("div", { class: "blocks", id: "remote-learn" });
  clear(el, h("h2", {}, "Remote & Home Assistant"), blocks, learn);
  let irStatus = null;
  let haStatus = null;

  function build(target = blocks) {
    clear(target, featureAvailable("ir") ? irBlock() : null, featureAvailable("home_assistant") ? haBlock() : null);
    if (!target.children.length) clear(target, h("p", { class: "note" }, "Nothing here is available in this install profile."));
    target.querySelector("#ha-mqtt-pass-save")?.addEventListener("click", async () => {
      const inp = blocks.querySelector("#ha-mqtt-pass");
      const msg = blocks.querySelector("#ha-mqtt-pass-msg");
      const pw = inp?.value || "";
      if (!pw) {
        if (msg) msg.textContent = "Enter a password first (or click Clear to remove).";
        return;
      }
      try {
        await put("/api/system/home-assistant/mqtt-password", { mqtt_password: pw });
        inp.value = "";
        if (msg) msg.textContent = "MQTT password saved in secrets.json.";
        toast("MQTT password saved.", "ok");
        await loadHa();
      } catch (err) {
        if (msg) msg.textContent = `Failed to save password: ${err.message}`;
        toast(err.message, "error");
      }
    });
    target.querySelector("#ha-mqtt-pass-clear")?.addEventListener("click", async () => {
      const inp = blocks.querySelector("#ha-mqtt-pass");
      const msg = blocks.querySelector("#ha-mqtt-pass-msg");
      try {
        await put("/api/system/home-assistant/mqtt-password", { mqtt_password: "" });
        if (inp) inp.value = "";
        if (msg) msg.textContent = "MQTT password cleared.";
        toast("MQTT password cleared.", "ok");
        await loadHa();
      } catch (err) {
        if (msg) msg.textContent = `Failed to clear password: ${err.message}`;
        toast(err.message, "error");
      }
    });
    target.querySelector("#ha-test")?.addEventListener("click", async () => {
      const out = blocks.querySelector("#ha-test-out");
      clear(out, h("span", { class: "muted" }, "Testing\u2026"));
      const row = (label, r) => {
        if (!r) return null;
        if (r.skipped) {
          return h("div", { style: "margin-top:4px" }, h("span", { class: "badge" }, `${label}: Skipped`), " ", h("span", { class: "muted" }, r.message || ""));
        }
        const ok = Boolean(r.ok);
        return h(
          "div",
          { style: "margin-top:4px" },
          h("span", { class: `badge ${ok ? "good" : "bad"}` }, `${label}: ${ok ? "Good" : "Fail"}`),
          " ",
          r.message || r.error || (ok ? "Connected" : "No answer")
        );
      };
      try {
        const res = await post("/api/system/home-assistant/test");
        if (res.rest || res.mqtt) {
          clear(out, row("REST", res.rest), row("MQTT", res.mqtt));
        } else {
          clear(
            out,
            h("span", { class: `badge ${res.ok ? "good" : "bad"}` }, res.ok ? "Good" : "Fail"),
            " ",
            res.ok ? `${res.message || "Connected"}${res.push ? " and pushed." : "."}` : (res.error || res.message || "no answer")
          );
        }
        await loadHa();
      } catch (err) {
        clear(out, h("span", { class: "badge bad" }, "Fail"), " ", err.message);
      }
    });
  }

  function paintHa() {
    const inp = blocks.querySelector("#ha-mqtt-pass");
    if (inp && haStatus) {
      inp.placeholder = haStatus.mqtt_password_set ? "Saved (enter new to replace)" : "Enter MQTT password";
    }
    const out = blocks.querySelector("#ha-status");
    if (!out) return;
    const parts = [];
    const restText = kv(haStatus?.status);
    if (restText) parts.push(`REST: ${restText}`);
    const mq = haStatus?.mqtt_status;
    if (mq && (haStatus?.mqtt_host || mq.last_push_ok || mq.last_error)) {
      if (mq.last_push_ok) parts.push("MQTT: Good (connected)");
      else if (mq.last_error) parts.push(`MQTT: Fail (${mq.last_error})`);
      else if (haStatus?.mqtt_enabled) parts.push("MQTT: Waiting for first push");
    }
    out.textContent = parts.join(" \u00b7 ");
  }

  function buildLearn(target = learn) {
    const saved = state.config?.ir?.mode || "disabled";
    if (!featureAvailable("ir") || saved === "disabled") return clear(target);
    const modeChanged = value("ir.mode") !== saved;
    const msg = h("p", { class: "muted small", id: "ir-learn-msg", "aria-live": "polite" });
    const buttons = LEARN.map(([action, label]) => {
      const b = h("button", { class: "btn", type: "button", disabled: modeChanged, dataset: { learn: action } }, `Learn ${label}`);
      b.addEventListener("click", async () => {
        msg.textContent = saved === "gpio" ? `Press ${label} on the remote now\u2026` : `Press the ${label} key on the remote now\u2026`;
        try {
          const res = await post("/api/ir/learn", { action });
          msg.textContent = res.ok === false ? `Failed: ${res.error || "no key heard"}` : res.message || "Learned.";
          await loadIr();
        } catch (err) {
          msg.textContent = `Failed: ${err.message}`;
        }
      });
      return b;
    });
    const clearBtn = h("button", { class: "btn btn-danger", type: "button", id: "ir-clear" }, "Forget learned keys");
    clearBtn.addEventListener("click", async () => {
      if (!window.confirm("Forget every learned remote key for this receiver?")) return;
      try {
        const res = await post("/api/ir/clear");
        msg.textContent = res.ok === false ? `Failed: ${res.error}` : res.message || "Cleared.";
      } catch (err) {
        msg.textContent = `Failed: ${err.message}`;
      }
    });
    clear(
      target,
      h("section", { class: "block", id: "block-ir-learn" },
        h("header", {}, h("h3", {}, "Teach the remote"), h("span", { class: "summary" }, "discrete commands \u00b7 acts immediately")),
        h("div", { class: "block-body" },
          modeChanged ? h("p", { class: "note" }, "Apply the receiver change first, then teach the keys.") : null,
          h("p", { class: "muted small", style: "margin:0 0 8px" }, "Inputs and DSP profiles use discrete commands (no toggles) so universal remotes and macros stay deterministic. Choose which profile 'Profile: Custom' triggers in the IR remote card above."),
          h("div", { class: "buttons" }, buttons, clearBtn),
          msg,
          h("p", { class: "muted small", id: "ir-activity", dataset: { live: "1" } }, "")))
    );
  }

  function paintIr() {
    const a = learn.querySelector("#ir-activity");
    if (!a || !irStatus) return;
    const log = (irStatus.activity || []).slice(-5).map((e) => (typeof e === "string" ? e : kv(e))).join(" | ");
    a.textContent = [kv(irStatus.gpio) || kv(irStatus.flirc), log && `Recent: ${log}`].filter(Boolean).join(" \u2014 ");
  }

  async function loadIr() {
    if (!featureAvailable("ir")) return;
    try {
      irStatus = await get("/api/ir/status");
      paintIr();
    } catch {
      /* the page still works without the activity log */
    }
  }
  async function loadHa() {
    if (!featureAvailable("home_assistant")) return;
    try {
      haStatus = await get("/api/system/home-assistant");
      paintHa();
    } catch {
      /* optional */
    }
  }

  build();
  buildLearn();
  paintHa();
  paintIr();
  loadIr();
  loadHa();
  const timer = setInterval(() => {
    loadIr();
    loadHa();
  }, 5000);
  const off = subscribe((kind) => {
    if (kind === "pending" || kind === "config") {
      rerender(blocks, build);
      rerender(learn, buildLearn);
      paintHa();
      paintIr();
    }
  });
  return () => {
    clearInterval(timer);
    off();
  };
}
