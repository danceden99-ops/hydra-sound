// Maintain -> System. Phase 3a holds the Interface switch; the rest of System stays in the
// classic interface until Phase 3c.

import { put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { applyPending, revertPending } from "../../core/apply.js";
import { hasPending } from "../../core/pending.js";
import { refreshConfig, state, subscribe } from "../../core/store.js";

const COOKIE = "hydra_ui";
const YEAR = 60 * 60 * 24 * 365;

export function readDeviceChoice() {
  const m = document.cookie.match(/(?:^|;\s*)hydra_ui=(new|classic)\b/);
  return m ? m[1] : "follow";
}

export function writeDeviceChoice(choice) {
  if (choice === "follow") document.cookie = `${COOKIE}=; Path=/; Max-Age=0; SameSite=Lax`;
  else document.cookie = `${COOKIE}=${choice}; Path=/; Max-Age=${YEAR}; SameSite=Lax`;
}

/** Ask what to do with unsaved edits before leaving the page. Resolves true to continue. */
export async function settlePendingBeforeLeaving() {
  if (!hasPending()) return true;
  const apply = window.confirm("You have unapplied changes.\n\nOK = apply them now, then switch.\nCancel = choose again.");
  if (apply) {
    await applyPending();
    return !hasPending();
  }
  const discard = window.confirm("Discard the unapplied changes and switch?\n\nOK = discard, Cancel = stay here.");
  if (discard) revertPending();
  return discard;
}

export function mount(el) {
  const status = h("p", { class: "muted small", id: "ui-status", "aria-live": "polite" });

  function render() {
    const box = state.config?.system?.ui_preference || "classic";
    const dev = readDeviceChoice();
    const boxSel = h("select", { id: "ui-box" }, ["new", "classic"].map((v) => h("option", { value: v, selected: v === box }, v === "new" ? "New interface" : "Classic interface")));
    const devSel = h(
      "select",
      { id: "ui-device" },
      [["follow", "Follow the box default"], ["new", "New interface"], ["classic", "Classic interface"]].map(([v, l]) => h("option", { value: v, selected: v === dev }, l))
    );

    const saveBox = h("button", { class: "btn", id: "ui-save-box", type: "button" }, "Save box default");
    saveBox.addEventListener("click", async () => {
      try {
        await put("/api/config/system", { ui_preference: boxSel.value });
        await refreshConfig();
        toast("Box default saved");
      } catch (err) {
        toast(`Could not save: ${err.message}`, "error");
      }
    });

    const saveDev = h("button", { class: "btn btn-primary", id: "ui-save-device", type: "button" }, "Save and switch");
    saveDev.addEventListener("click", async () => {
      const choice = devSel.value;
      const target = choice === "follow" ? (state.config?.system?.ui_preference === "new" ? "/v2/" : "/classic/") : choice === "new" ? "/v2/" : "/classic/";
      if (!target.startsWith("/v2/") && !(await settlePendingBeforeLeaving())) return;
      writeDeviceChoice(choice);
      status.textContent = "Saved for this device.";
      if (target !== "/v2/") location.href = target;
    });

    clear(
      el,
      h("h2", {}, "System"),
      h(
        "section",
        { class: "block" },
        h("header", {}, h("h3", {}, "Interface"), h("span", { class: "summary" }, "Which web interface opens at the box address")),
        h(
          "div",
          { class: "block-body" },
          h("div", { class: "fields" },
            h("label", { class: "field" }, h("span", { class: "field-label" }, "Box default (all devices)"), boxSel, saveBox),
            h("label", { class: "field" }, h("span", { class: "field-label" }, "This device"), devSel, saveDev)
          ),
          h("p", { class: "muted small" }, "Both interfaces stay reachable at ", h("a", { href: "/classic/" }, "/classic/"), " and ", h("a", { href: "/v2/" }, "/v2/"), ". Switching checks for unapplied changes first."),
          status
        )
      ),
      h("p", { class: "note" }, "Version, updates, firmware, SSH, backup, speed test, OS tuning, logs and power are still in the ", h("a", { href: "/classic/" }, "classic interface"), " and move here in a later phase.")
    );
  }

  render();
  return subscribe((kind) => {
    if (kind === "config" && !el.contains(document.activeElement)) render();
  });
}
