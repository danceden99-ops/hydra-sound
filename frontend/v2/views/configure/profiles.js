// Configure -> Output & DSP -> DSP profiles (Music / Home Theater ...).
// Its own Save button (PUT /api/v2/profiles) and live "Switch now" (POST /api/v2/profiles/activate).
// Per-output Room EQ, trim, delay, outputs on/off, the routing matrix and the DBA rear sub's DSP
// are not edited here: they are the normal settings, remembered by whichever profile is active.

import { ApiError, get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { help } from "../../core/forms.js";
import { refreshConfig, state } from "../../core/store.js";

const LATENCY = [
  ["standard", "Standard (~21 ms blocks, best for FIR)"],
  ["low", "Low (~11 ms blocks)"],
  ["lowest", "Lowest (~5 ms blocks)"],
];
const errText = (err) => (err instanceof ApiError ? err.message : String(err));
const slug = (name) => name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 32) || "profile";

function selectEl(options, current, onChange, attrs = {}) {
  const sel = h("select", attrs, options.map(([v, label]) => h("option", { value: v }, label)));
  sel.value = current ?? "";
  sel.addEventListener("change", () => onChange(sel.value));
  return sel;
}

export function mountProfiles(host) {
  let data = null; // {settings, status, inputs, summary, last_reason}
  let draft = null;
  let dirty = false;
  let saving = false;

  async function load() {
    try {
      data = await get("/api/v2/profiles");
      draft = structuredClone(data.settings);
      dirty = false;
      draw();
    } catch (err) {
      clear(host, h("p", { class: "note bad" }, `DSP profiles: ${errText(err)}`));
    }
  }

  function edit(fn) {
    fn(draft);
    dirty = true;
    draw();
  }

  async function save() {
    saving = true;
    draw();
    try {
      const body = {
        enabled: draft.enabled,
        default_id: draft.default_id,
        input_map: draft.input_map,
        profiles: draft.profiles.map((p) => ({
          id: p.id,
          name: p.name,
          latency_mode: p.latency_mode,
          resample_enabled: p.resample_enabled,
          resample_rate: p.resample_rate,
          dba_rear_enabled: p.dba_rear_enabled,
          fixed_volume: p.fixed_volume ?? null,
          own_subs: Boolean(p.own_subs),
        })),
      };
      const res = await put("/api/v2/profiles", body);
      toast(res.applied?.length ? `Saved and applied: ${res.applied.join(", ")}` : "DSP profiles saved", "info");
      await refreshConfig();
      await load();
    } catch (err) {
      toast(`DSP profiles: ${errText(err)}`, "error");
    }
    saving = false;
    draw();
  }

  async function activate(id) {
    try {
      const res = await post("/api/v2/profiles/activate", { id });
      for (const w of res.status?.warnings || []) toast(w, "warn");
      await refreshConfig();
      await load();
    } catch (err) {
      toast(`Switch: ${errText(err)}`, "error");
    }
  }

  function draw() {
    if (!draft) return;
    const ids = draft.profiles.map((p) => [p.id, p.name]);
    const active = data.status;
    const dbaMaster = state.config?.system?.node_role === "master" && state.config?.dba?.enabled;
    const hasSubs = (state.config?.outputs || []).some((b) => b.crossover_role === "subwoofer");
    const used = new Set([draft.active_id, draft.default_id, ...Object.values(draft.input_map)]);

    const enabled = h("input", { type: "checkbox", id: "prof-enabled", checked: draft.enabled });
    enabled.addEventListener("change", () => edit((d) => { d.enabled = enabled.checked; }));

    const rows = draft.profiles.map((p, i) =>
      h(
        "tr",
        { dataset: { profile: p.id } },
        h("td", {}, (() => {
          const inp = h("input", { type: "text", value: p.name, maxlength: 40, "aria-label": `Name of ${p.id}` });
          inp.addEventListener("change", () => edit((d) => { d.profiles[i].name = inp.value.trim() || p.name; }));
          return inp;
        })(), p.id === draft.active_id ? h("span", { class: "badge" }, "active") : null),
        h("td", {}, selectEl(LATENCY, p.latency_mode, (v) => edit((d) => { d.profiles[i].latency_mode = v; }), { "aria-label": `Latency of ${p.name}` })),
        h("td", {}, selectEl(
          [["", "Keep as set"], ["off", "Off (play at the source rate)"], ["on", "On"]],
          p.resample_enabled === null || p.resample_enabled === undefined ? "" : p.resample_enabled ? "on" : "off",
          (v) => edit((d) => { d.profiles[i].resample_enabled = v === "" ? null : v === "on"; }),
          { "aria-label": `Resampling in ${p.name}` }
        )),
        dbaMaster
          ? h("td", {}, (() => {
              const cb = h("input", { type: "checkbox", checked: p.dba_rear_enabled, "aria-label": `Rear DBA sub in ${p.name}` });
              cb.addEventListener("change", () => edit((d) => { d.profiles[i].dba_rear_enabled = cb.checked; }));
              return cb;
            })())
          : null,
        hasSubs
          ? h("td", {}, p.id === draft.default_id ? h("span", { class: "muted small" }, "Shared") : (() => {
              const cb = h("input", { type: "checkbox", checked: Boolean(p.own_subs), dataset: { ownSubs: p.id }, "aria-label": `Own subwoofer settings in ${p.name}` });
              cb.addEventListener("change", () => edit((d) => { d.profiles[i].own_subs = cb.checked; }));
              return cb;
            })())
          : null,
        h("td", {}, (() => {
          const inp = h("input", { type: "number", min: 0, max: 100, step: 1, value: p.fixed_volume ?? "", placeholder: "off", style: "width:80px;", "aria-label": `Fixed volume in ${p.name}` });
          inp.addEventListener("change", () => edit((d) => { d.profiles[i].fixed_volume = inp.value === "" ? null : Math.max(0, Math.min(100, Math.round(Number(inp.value)))); }));
          return inp;
        })()),
        h(
          "td",
          {},
          p.id !== draft.active_id && draft.enabled && !dirty
            ? h("button", { class: "btn", type: "button", onclick: () => activate(p.id) }, "Switch now")
            : null,
          !used.has(p.id)
            ? h("button", { class: "btn", type: "button", "aria-label": `Delete ${p.name}`, onclick: () => edit((d) => { d.profiles.splice(i, 1); }) }, "Delete")
            : null
        )
      )
    );

    const addBtn =
      draft.profiles.length < 8
        ? h("button", {
            class: "btn",
            type: "button",
            id: "prof-add",
            onclick: () =>
              edit((d) => {
                let id = slug(`profile ${d.profiles.length + 1}`);
                while (d.profiles.some((x) => x.id === id)) id += "_x";
                d.profiles.push({ id, name: `Profile ${d.profiles.length + 1}`, latency_mode: "standard", resample_enabled: null, resample_rate: null, dba_rear_enabled: true });
              }),
          }, "+ Add profile")
        : null;

    const inputs = Object.entries(data.inputs).map(([key, label]) =>
      h("label", { class: "field" }, h("span", { class: "field-label" }, `${label} selects`), selectEl(ids, draft.input_map[key], (v) => edit((d) => { d.input_map[key] = v; }), { id: `prof-in-${key}` }))
    );

    clear(
      host,
      h(
        "section",
        { class: "block", id: "block-profiles" },
        h("header", {}, h("h3", {}, "DSP profiles"), h("span", { class: "summary" }, draft.enabled ? `Active: ${active.name}` : "Off")),
        h(
          "div",
          { class: "block-body" },
          h("p", { class: "muted small" },
            "Separate DSP settings for music and for video. Whatever you change on the normal settings pages (Room EQ preset per output, trim, delay, outputs on or off, multichannel routing, the DBA rear sub's delay / polarity / PEQ) is kept in the profile that is active at the time. Crossover filters, low cuts and boosts are the same in every profile."),
          h("label", { class: "field" }, h("span", { class: "field-label" }, "Use DSP profiles", help("Off: settings behave as before, nothing switches.")), h("span", { class: "switch" }, enabled, h("span", { class: "slider" }))),
          draft.enabled
            ? [
                h("label", { class: "field" }, h("span", { class: "field-label" }, "Streaming sources use", help("Also used after a line input is released, and at startup.")), selectEl(ids, draft.default_id, (v) => edit((d) => { d.default_id = v; }), { id: "prof-default" })),
                ...inputs,
                h("table", { class: "proftable" },
                  h("thead", {}, h("tr", {}, h("th", {}, "Profile"), h("th", {}, "Latency"), h("th", {}, "Resampling"), dbaMaster ? h("th", {}, "Rear DBA sub") : null, hasSubs ? h("th", {}, "Own sub settings", help("Subwoofer outputs only: this profile has its own polarity, left/right delays and room cuts, and changing them leaves the other profiles alone. Low cuts, boosts and crossovers are always shared. Switching this off drops the profile's own ones.")) : null, h("th", {}, "Fixed volume %", help("Movie level. While the line / S/PDIF input plays in this profile the volume stays here and the Hydra volume control does not change it (mute still works). Set the loudness on the AVR. Empty: your normal volume.")), h("th", {}, ""))),
                  h("tbody", {}, rows)),
                addBtn,
                (active.warnings || []).length ? h("ul", { class: "note warn" }, active.warnings.map((w) => h("li", {}, w))) : null,
                h("p", { class: "muted small" },
                  "For video, use Low or Lowest latency and an IIR Room EQ preset (no FIR): a FIR's own delay is half its length. Then set the AVR's distances / lip-sync so its speakers line up with these. IR remote: the profile key (FLIRC F9) cycles profiles."),
                data.last_reason ? h("p", { class: "muted small" }, `Last switch: ${data.last_reason}.`) : null,
              ]
            : null,
          h("div", { class: "field" },
            h("button", { class: "btn primary", type: "button", id: "prof-save", disabled: !dirty || saving, onclick: save }, saving ? "Saving\u2026" : "Save DSP profiles"),
            dirty ? h("span", { class: "muted small" }, " Unsaved changes.") : null)
        )
      )
    );
  }

  load();
  return () => {
    if (!dirty) load();
  };
}
