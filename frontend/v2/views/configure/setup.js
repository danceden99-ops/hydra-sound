// Configure -> Audio Setup. "What plays" draws the real settings (path-view.js). "Cables and ports"
// draws a saved layout: boxes, cables and speakers per mode. This file shows and saves layouts only;
// it calls /api/v2/layouts and the choice of the wiring list, and nothing that changes sound.

import { api, get, post, put } from "../../core/api.js";
import { errText } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";
import { mountPath } from "./path-view.js";

const MAX_FILE = 200_000;

// How each kind of connector is drawn: width, height, radius, fill, border, then the inner part.
const JACK = "radial-gradient(circle, #14171b 45%, #4d545e 52%, #2a2f36 70%)";
const METAL = "radial-gradient(circle, #f2f4f6 40%, #aeb5bd 75%)";
const KNOB = "radial-gradient(circle at 40% 35%, #59616c, #2c3138)";
const PINS = [[20, 55], [80, 55], [30, 78], [70, 78], [50, 88]]
  .map(([x, y]) => `radial-gradient(circle at ${x}% ${y}%, #9aa2ac 5%, transparent 6%)`)
  .join(", ");
const PORT = {
  jack: [46, 46, "50%", JACK, "2px solid #6b737e", 20, 20, "50%", "#000"],
  rca: [40, 40, "50%", METAL, "2px solid #8d959f", 16, 16, "50%", "#101215"],
  combo: [82, 82, "50%", JACK, "2px solid #6b737e", 28, 28, "50%", "#000"],
  din: [74, 74, "50%", "#15181c", "3px solid #59616c", 50, 50, "50%", PINS],
  opt: [46, 42, "4px", "#111418", "2px solid #6b737e", 26, 26, "3px", "#2f353d"],
  usbc: [42, 16, "8px", "#0c0e11", "2px solid #9aa2ac", 26, 3, "2px", "#6b737e"],
  usbb: [48, 44, "6px 6px 2px 2px", "#c3c9d0", "2px solid #8d959f", 24, 18, "2px", "#15181c"],
  mini: [40, 22, "3px", "#c3c9d0", "1px solid #8d959f", 26, 9, "2px", "#15181c"],
  dc: [42, 46, "4px", "#0c0e11", "2px solid #59616c", 12, 12, "50%", "#aeb5bd"],
  sw: [46, 84, "8px", "#0f1114", "2px solid #59616c", 26, 34, "6px", "#4d545e"],
  knob: [54, 54, "50%", KNOB, "2px solid #6b737e"],
  big: [128, 128, "50%", KNOB, "2px solid #6b737e"],
  led: [9, 9, "50%", "#4d545e", "1px solid #6b737e"],
  lock: [40, 22, "4px", "#0c0e11", "2px solid #59616c"],
  ir: [22, 22, "50%", "#3a1f24", "2px solid #59616c"],
  screw: [14, 14, "50%", "#8d959f", "1px solid #59616c", 8, 2, "0", "#3a4049"],
};

const matches = (when, now) => Object.entries(when || {}).every(([k, v]) => now[k] === v);

// Kept while moving between pages: which layout, mode and speaker are on screen.
const shown = { layout: "current", mode: "music", speaker: "" };
let visited = false;

const VIEWS = [["path", "What plays"], ["cables", "Cables and ports"]];
let current = "path"; // kept while moving between pages
// Saves go one after another, so a quick second click cannot overtake the first.
let saving = Promise.resolve();

export function mount(el) {
  const tabs = h("div", { class: "as-seg", role: "group", "aria-label": "Audio Setup view" });
  const box = h("div", {});
  let teardown = () => {};
  function open(id) {
    current = id;
    teardown();
    clear(box);
    const host = h("div", { class: "as-page" });
    box.append(host);
    clear(tabs, VIEWS.map(([v, label]) => h("button", { type: "button", id: `as-view-${v}`, "aria-pressed": String(v === current), onclick: () => v !== current && open(v) }, label)));
    teardown = id === "path" ? mountPath(host, { ready: () => saving, openCables: () => (open("cables"), tabs.querySelector("#as-view-cables").focus()) }) : mountCables(host);
  }
  clear(el, h("div", { class: "as-page" }, h("div", { class: "as-head" }, h("h2", {}, "Audio Setup"), h("span", { class: "spacer" }), tabs), box));
  open(current);
  return () => teardown();
}

function mountCables(el) {
  let data = null;
  let alive = true;
  const body = h("div", { class: "as-page" });
  const file = h("input", { type: "file", accept: ".json,application/json", id: "as-file", hidden: true, onchange: importFile });
  clear(el, body, file);
  body.append(h("p", { class: "muted" }, "Loading\u2026"));

  async function load() {
    try {
      const res = await get("/api/v2/layouts");
      if (!alive) return;
      if (!data && !visited && res.wiring) shown.layout = res.wiring; // their own system first
      visited = true;
      data = res;
      draw();
    } catch (err) {
      if (alive) clear(body, h("p", { class: "note warn" }, `Could not load the layouts: ${errText(err)}`));
    }
  }

  function save(path, payload) {
    draw();
    saving = saving
      .then(() => put(path, payload))
      .catch(async (err) => {
        toast(`Not saved: ${errText(err)}`, "error");
        await load();
      });
  }

  async function importFile() {
    const f = file.files[0];
    file.value = "";
    if (!f) return;
    try {
      if (f.size > MAX_FILE) throw new Error("The file is too large for a layout.");
      let parsed;
      try {
        parsed = JSON.parse(await f.text());
      } catch {
        throw new Error("The file is not a layout file (it is not JSON).");
      }
      const res = await post("/api/v2/layouts/import", parsed);
      shown.layout = res.id;
      await load();
      toast("Layout imported. No audio setting was changed.");
    } catch (err) {
      toast(`Import failed: ${errText(err)}`, "error");
    }
  }

  async function remove(layout) {
    if (!window.confirm(`Remove the imported layout "${layout.name}"?`)) return;
    try {
      await saving;
      await api(`/api/v2/layouts/${encodeURIComponent(layout.id)}`, { method: "DELETE" });
      shown.layout = "current";
      await load();
    } catch (err) {
      toast(`Not removed: ${errText(err)}`, "error");
    }
  }

  function draw() {
    if (!alive || !data) return;
    const layout = data.layouts.find((l) => l.id === shown.layout) || data.layouts[0];
    shown.layout = layout.id;
    const mode = layout.modes.find((m) => m.id === shown.mode) || layout.modes[0];
    const now = { mode: mode.id, ...layout.chosen };
    const speakers = layout.speakers.map((s) => ({ ...s, ...Object.assign({}, ...s.variants.filter((v) => matches(v.when, now)).map((v) => strip(v))) }));
    const speaker = speakers.find((s) => s.id === shown.speaker) || speakers[0];
    shown.speaker = speaker?.id || "";
    const idle = new Set(layout.idle.filter((i) => matches(i.when, now)).flatMap((i) => i.cables));
    const selected = new Set(speaker?.cables || []);
    const look = (n) => (idle.has(n) ? "idle" : selected.has(n) ? "sel" : "use");

    // A redraw replaces the elements: keep the keyboard focus and the sideways scrolling.
    const focus = body.contains(document.activeElement) ? document.activeElement.dataset.key : "";
    const scrolls = new Map([...body.querySelectorAll("[data-scroll]")].map((x) => [x.dataset.scroll, x.scrollLeft]));

    clear(
      body,
      head(layout),
      h(
        "div",
        { class: "as-pickers" },
        picker("Layout", "layout", data.layouts.map((l) => [l.id, l.name]), layout.id, (id) => ((shown.layout = id), draw())),
        picker("Show the path for", "mode", layout.modes.map((m) => [m.id, m.name]), mode.id, (id) => ((shown.mode = id), draw()))
      ),
      h("div", { class: `as-status ${layout.status.tone}`, id: "as-status" }, h("strong", {}, layout.status.title), " ", h("span", { class: "muted" }, layout.status.text)),
      wiring(layout),
      chains(layout, mode, now),
      choices(layout, mode),
      h("div", { class: "as-main" }, table(speakers, speaker), speaker ? detail(layout, speaker) : null),
      cables(layout, mode, idle, look)
    );

    for (const x of body.querySelectorAll("[data-scroll]")) x.scrollLeft = scrolls.get(x.dataset.scroll) || 0;
    if (focus) body.querySelector(`[data-key="${CSS.escape(focus)}"]`)?.focus({ preventScroll: true });
  }

  function head(layout) {
    return h(
      "div",
      { class: "as-head" },
      h("p", { class: "muted small as-intro" }, "Saved layouts: which cable goes where. They are drawings, not your settings.", layout.builtin ? " This one comes with Hydra Sound as an example." : ""),
      h("span", { class: "spacer" }),
      h("a", { class: "btn", id: "as-export", href: `/api/v2/layouts/${encodeURIComponent(layout.id)}/export`, download: `hydra-layout-${layout.id}.json` }, "Export layout"),
      h("button", { class: "btn", type: "button", id: "as-import", dataset: { key: "import" }, onclick: () => file.click() }, "Import layout\u2026"),
      layout.builtin ? null : h("button", { class: "btn btn-danger", type: "button", id: "as-remove", onclick: () => remove(layout) }, "Remove")
    );
  }

  function wiring(layout) {
    if (!layout.main_box) return null;
    const mine = data.wiring === layout.id;
    return h(
      "div",
      { class: "ap-wiring", id: "as-wiring" },
      h("label", {}, h("input", { type: "checkbox", id: "as-wiring-on", checked: mine, dataset: { key: "wiring" }, onchange: (e) => ((data.wiring = e.target.checked ? layout.id : null), save("/api/v2/audio-path/wiring", { layout: data.wiring })) }), " My system is wired like this"),
      h("span", { class: "muted small" }, "\u201cWhat plays\u201d then shows these cable numbers and warns when a setting does not match the wiring.")
    );
  }

  function picker(label, key, options, current, pick) {
    return h(
      "div",
      { class: "as-picker" },
      h("span", { class: "muted small" }, label),
      h(
        "div",
        { class: "as-seg", role: "group", "aria-label": label },
        options.map(([id, text]) =>
          h("button", { type: "button", "aria-pressed": String(id === current), dataset: { key: `${key}:${id}`, [key]: id }, onclick: () => pick(id) }, text)
        )
      )
    );
  }

  function chains(layout, mode, now) {
    return h(
      "section",
      { class: "as-section", id: "as-chains" },
      h("h3", {}, "Where the sound comes from"),
      layout.chains
        .filter((c) => matches(c.when, now))
        .map((c) =>
          h(
            "div",
            { class: "as-chain" },
            h("div", { class: "as-chain-label muted small" }, c.label),
            c.nodes.map((n, i) => [
              i ? h("span", { class: "arrow", "aria-hidden": "true" }, "\u2192") : null,
              h("div", { class: `node${n.hydra ? " on" : ""}` }, h("span", { class: "as-node-name" }, n.name), h("small", {}, n.sub)),
            ])
          )
        ),
      h("div", { class: "as-facts" }, h("span", {}, h("span", { class: "muted" }, "Volume control: "), mode.volume), h("span", {}, h("span", { class: "muted" }, "Yamaha: "), mode.yamaha))
    );
  }

  function choices(layout, mode) {
    const list = layout.choices.filter((c) => c.mode === mode.id);
    if (!list.length) return null;
    return h(
      "div",
      { class: "as-choices" },
      list.map((c) => {
        const current = layout.chosen[c.id];
        return h(
          "div",
          { class: "as-card", dataset: { choice: c.id } },
          h("strong", {}, c.title),
          h(
            "div",
            { class: "btnrow" },
            c.options.map((o) =>
              h(
                "button",
                {
                  type: "button",
                  class: `btn${o.id === current ? " btn-primary" : ""}`,
                  "aria-pressed": String(o.id === current),
                  dataset: { key: `${c.id}:${o.id}`, option: o.id },
                  onclick: () => {
                    if (o.id === layout.chosen[c.id]) return;
                    layout.chosen[c.id] = o.id;
                    save(`/api/v2/layouts/${encodeURIComponent(layout.id)}/chosen`, { choice: c.id, option: o.id });
                  },
                },
                o.label
              )
            )
          ),
          h("div", { class: "muted small" }, c.options.find((o) => o.id === current)?.help || "")
        );
      })
    );
  }

  function table(speakers, speaker) {
    return h(
      "section",
      { class: "as-section as-speakers" },
      h("h3", {}, "Speakers"),
      h(
        "div",
        { class: "as-tablewrap", dataset: { scroll: "speakers" } },
        h(
          "table",
          { class: "as-table", id: "as-speakers" },
          h("thead", {}, h("tr", {}, ["Speaker", "Connected through", "Cable", "Plays"].map((t) => h("th", { scope: "col" }, t)))),
          h(
            "tbody",
            {},
            speakers.map((s) =>
              h(
                "tr",
                { dataset: { speaker: s.id } },
                h(
                  "th",
                  { scope: "row" },
                  h("button", { type: "button", class: "as-pick", "aria-pressed": String(s.id === speaker.id), dataset: { key: `speaker:${s.id}` }, onclick: () => ((shown.speaker = s.id), draw()) }, s.name)
                ),
                h("td", {}, s.via),
                h("td", { class: "as-cableno" }, s.cables.join(", ") || "Network"),
                h("td", { class: s.plays === "Silent" ? "muted" : "" }, s.plays)
              )
            )
          )
        )
      ),
      h("p", { class: "muted small" }, "Choose a speaker to see its filters and light up its cables below. Center, surround and Atmos speakers stay on the Yamaha and are not part of this layout.")
    );
  }

  function detail(layout, s) {
    // Room tuning is not in an exported file, so an imported layout may not have it.
    const missing = "Not in the layout file";
    const level = (s.live_level && data.live[s.live_level]) || s.level || missing;
    const row = (label, text, tag) =>
      h("div", { class: "as-row" }, h("div", { class: "as-rowhead" }, h("span", { class: "muted small" }, label), tag ? h("span", { class: "muted small" }, tag) : null), h("div", {}, text));
    return h(
      "section",
      { class: "as-section as-detail", id: "as-detail" },
      h("h3", {}, s.name),
      h(
        "div",
        { class: "as-card" },
        row("Gets", s.gets),
        row("Crossover", s.crossover),
        row("Speaker EQ", s.speaker_eq, "always on"),
        row("Room EQ", s.room_eq || missing, "can be switched off"),
        row("Level and delay", level)
      ),
      h("p", { class: "muted small" }, s.note)
    );
  }

  function cables(layout, mode, idle, look) {
    const legend = (cls, text) => h("span", { class: "as-key" }, h("span", { class: `as-num as-dot ${cls}`, "aria-hidden": "true" }), text);
    return h(
      "section",
      { class: "as-section", id: "as-cables" },
      h("h3", {}, "Cables and ports"),
      h("p", { class: "muted small" }, "A cable has the same number at both ends. Port positions follow the makers' manuals."),
      h("div", { class: "as-legend small" }, legend("sel", "Selected speaker"), legend("use", "In use in this mode"), legend("idle", "Connected, idle in this mode")),
      layout.boxes.map((box) => {
        const device = data.devices[box.device];
        const mine = layout.cables.filter((c) => c.box === box.id);
        const byPort = Object.fromEntries(mine.map((c) => [c.port, c.number]));
        return h(
          "div",
          { class: "as-card as-box", dataset: { box: box.id } },
          h("div", {}, h("strong", {}, device.name), " ", h("span", { class: "muted small" }, box.where)),
          h(
            "div",
            { class: "as-scroll", dataset: { scroll: box.id } },
            h("div", { class: `as-panels ${device.stack}` }, device.panels.map((p) => panel(device, p, byPort, look)))
          ),
          h(
            "div",
            { class: "as-cables" },
            mine.map((c) => {
              const key = `${box.id}:${c.number}`;
              const tick = h("input", {
                type: "checkbox",
                checked: layout.checked.includes(key),
                "aria-label": `Cable ${c.number} at ${device.name} checked`,
                dataset: { key: `tick:${key}`, cable: key },
                onchange: (e) => {
                  layout.checked = layout.checked.filter((k) => k !== key).concat(e.target.checked ? [key] : []);
                  save(`/api/v2/layouts/${encodeURIComponent(layout.id)}/checked`, { cable: key, checked: e.target.checked });
                },
              });
              return h(
                "label",
                { class: "as-cable" },
                h("span", { class: `as-num ${look(c.number)}` }, c.number),
                h("span", { class: "as-cabletext" }, h("strong", {}, c.port_label), ` ${c.text} `, idle.has(c.number) ? h("span", { class: "muted small" }, `(idle in ${mode.name.toLowerCase()} mode)`) : null),
                tick
              );
            })
          ),
          box.warning ? h("p", { class: "note warn small" }, box.warning) : null
        );
      }),
      h("p", { class: "muted small" }, "Tick a cable when you have checked it by eye. The ticks are saved with the layout.")
    );
  }

  function panel(device, p, byPort, look) {
    const at = (node, x, y) => {
      node.style.left = x;
      node.style.top = y;
      return node;
    };
    const face = h("div", { class: "as-panel", role: "img", "aria-label": `${device.name}, ${p.title} Used ports are listed below.` });
    Object.assign(face.style, { width: `${p.width}px`, height: `${p.height}px`, borderRadius: `${p.radius}px` });
    const tags = [];
    for (const [kind, x, y, id] of p.ports) {
      const [w, hgt, radius, fill, border, iw, ih, ir, ifill] = PORT[kind] || PORT.screw;
      const number = byPort[id];
      const port = at(h("div", { class: `as-port${number ? ` ${look(number)}` : ""}` }), `${x}%`, `${y}%`);
      Object.assign(port.style, { width: `${w}px`, height: `${hgt}px`, borderRadius: radius, background: fill, border });
      if (iw) {
        const inner = h("div");
        Object.assign(inner.style, { width: `${iw}px`, height: `${ih}px`, borderRadius: ir, background: ifill });
        port.append(inner);
      }
      face.append(port);
      if (number) tags.push(at(h("div", { class: `as-num as-tag ${look(number)}` }, number), `calc(${x}% + ${w / 2 + 5}px)`, `calc(${y}% - ${hgt / 2 - 3}px)`));
    }
    for (const [text, x, y, bold] of p.labels) face.append(at(h("div", { class: `as-label${bold ? " bold" : ""}` }, text), `${x}%`, `${y}%`));
    face.append(...tags);
    return h("div", {}, h("div", { class: "muted small" }, p.title), face);
  }

  load();
  return () => {
    alive = false;
  };
}

// A variant only replaces what it names.
function strip(variant) {
  return Object.fromEntries(Object.entries(variant).filter(([k, v]) => k !== "when" && v !== null));
}
