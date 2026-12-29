// Conditional Focusrite Scarlett graphical console (shown when a Scarlett interface is detected).
// Supports Solo (3rd Gen), 6i6 (2nd Gen), and 16i16 (4th Gen with fcp-server).
// Screens inspired by alsa-scarlett-gui:
//   - Overview & Presets (Clock/Sync, Presets, Snapshots Save/Load/Download/Upload, Device Config)
//   - Routing Patchbay (interactive click-to-connect SVG + sink dropdown editor)
//   - Mixer Matrix (Mix A..F x Input 1..N fader grid with stereo-link pairing)
//   - I/O Strips (vertical Input & Output/Monitor strips: 48V, Air, Safe, Autogain, Pad, Line/Inst, Vol/Mute/Dim)
//   - Levels & Meters (live polling peak bar/LED meters when exposed by scarlett2 driver)

import { del, get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";

const CABLE_COLORS = [
  "#38bdf8", "#22d3ee", "#2dd4bf", "#4ade80", "#a3e635",
  "#facc15", "#fb923c", "#f87171", "#f472b6", "#c084fc",
  "#818cf8", "#60a5fa",
];

function prefsKey(dev) {
  return `hydra:focusrite:prefs:${dev.model || dev.card}`;
}

function loadPrefs(dev) {
  try {
    const raw = window.localStorage.getItem(prefsKey(dev));
    if (raw) {
      const parsed = JSON.parse(raw);
      return {
        labels: parsed.labels || {},
        hidden: Array.isArray(parsed.hidden) ? parsed.hidden : [],
        stereoMixPairs: !!parsed.stereoMixPairs,
      };
    }
  } catch {
    // ignore storage errors
  }
  return { labels: {}, hidden: [], stereoMixPairs: false };
}

function savePrefs(dev, prefs) {
  try {
    window.localStorage.setItem(prefsKey(dev), JSON.stringify(prefs));
  } catch {
    // ignore storage errors
  }
}

function portLabel(raw, prefs) {
  return (prefs.labels && prefs.labels[raw]) ? prefs.labels[raw] : raw;
}

// Every control can be set. The server answers 409 with a question when a change is risky for the speakers or looks wrong.
async function setCtrl(card, control, value, confirmed = false) {
  const body = { card, control, value: String(value), confirmed };
  try {
    return await post("/api/v2/focusrite/control", body);
  } catch (err) {
    if (err.status !== 409) throw err;
    if (!window.confirm(`${err.message}\n\nSet it anyway?`)) throw new Error("Not changed.");
    return post("/api/v2/focusrite/control", { ...body, confirmed: true });
  }
}

function renderRoutingPatchbay(routing, dev, prefs, onRouteChanged) {
  const wrap = h("div", {});
  let selectedSource = null;
  let showAll = false;

  const statusLine = h(
    "p",
    { class: "muted small", style: "margin:6px 0;" },
    "Click a source port (left), then a sink port (right) to connect — or use the dropdowns below."
  );

  const svgHost = h("div", { style: "overflow-x:auto;margin-top:6px;" });
  const editorHost = h("div", { style: "margin-top:12px;" });

  function draw() {
    const hiddenSet = showAll ? new Set() : new Set(prefs.hidden || []);
    const allSinks = (routing.all_sinks || []).filter((s) => !hiddenSet.has(s.label));
    const filterList = (arr) => (arr || []).filter((lbl) => !hiddenSet.has(lbl));

    const leftGroups = [
      ["Hardware Inputs", filterList(routing.sources?.hw_in)],
      ["PCM Outputs (from Pi)", filterList(routing.sources?.pcm_out)],
      ["Mixer Outputs", filterList(routing.sources?.mix_out)],
    ].filter(([, items]) => items.length > 0);

    const rightGroups = [
      ["PCM Inputs (to Pi)", filterList(routing.sinks?.pcm_in)],
      ["Hardware Outputs", filterList(routing.sinks?.hw_out)],
      ["Mixer Inputs", filterList(routing.sinks?.mix_in)],
    ].filter(([, items]) => items.length > 0);

    if (!leftGroups.length || !rightGroups.length) {
      clear(
        svgHost,
        h(
          "p",
          { class: "note", style: "margin-top:6px;" },
          dev.profile?.has_routing === false
            ? `${dev.profile.display_name || dev.model} uses fixed internal routing. Use the I/O Strips tab for 48V, Air, Line/Inst, and Direct Monitor controls.`
            : "No writable routing controls reported by ALSA for this device."
        )
      );
      clear(editorHost);
      return;
    }

    const ns = "http://www.w3.org/2000/svg";
    const svgEl = (tag, attrs = {}, text = null) => {
      const el = document.createElementNS(ns, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
      if (text !== null) el.textContent = text;
      return el;
    };

    const sinkByLabel = new Map(allSinks.map((s) => [s.label, s]));
    const W = 800;
    const ROW_H = 24;
    const HDR_H = 24;
    const GAP = 14;
    const BOX_W = 215;
    const LEFT_X = 14;
    const RIGHT_X = W - BOX_W - 14;

    const leftPos = new Map();
    const rightPos = new Map();

    let ly = 14;
    const leftBoxes = leftGroups.map(([title, items]) => {
      const y0 = ly;
      const hgt = HDR_H + items.length * ROW_H + 8;
      items.forEach((lbl, i) => {
        leftPos.set(lbl, { x: LEFT_X + BOX_W, y: y0 + HDR_H + i * ROW_H + ROW_H / 2 });
      });
      ly += hgt + GAP;
      return { title, items, y0, hgt };
    });

    let ry = 14;
    const rightBoxes = rightGroups.map(([title, items]) => {
      const y0 = ry;
      const hgt = HDR_H + items.length * ROW_H + 8;
      items.forEach((lbl, i) => {
        rightPos.set(lbl, { x: RIGHT_X, y: y0 + HDR_H + i * ROW_H + ROW_H / 2 });
      });
      ry += hgt + GAP;
      return { title, items, y0, hgt };
    });

    const H = Math.max(ly, ry, 200) + 8;
    const svg = svgEl("svg", {
      viewBox: `0 0 ${W} ${H}`,
      style: "width:100%;min-width:620px;height:auto;background:#0e1116;border:1px solid #30363d;border-radius:8px;display:block;",
      role: "img",
      "aria-label": "Interactive Focusrite routing patchbay",
    });

    // Cables first so ports stay clickable on top
    const cableEls = [];
    (routing.connections || []).forEach((conn, idx) => {
      const a = leftPos.get(conn.from);
      const b = rightPos.get(conn.to);
      if (!a || !b) return;
      const color = CABLE_COLORS[idx % CABLE_COLORS.length];
      const dx = Math.max(90, (b.x - a.x) * 0.45);
      const d = `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`;
      const path = svgEl("path", {
        d,
        fill: "none",
        stroke: color,
        "stroke-width": 2.3,
        "stroke-opacity": 0.85,
        "stroke-linecap": "round",
      });
      path.append(svgEl("title", {}, `${portLabel(conn.from, prefs)} \u2192 ${portLabel(conn.to, prefs)} (${conn.control})`));
      path.addEventListener("mouseenter", () => {
        path.setAttribute("stroke-width", "4.2");
        path.setAttribute("stroke-opacity", "1");
      });
      path.addEventListener("mouseleave", () => {
        path.setAttribute("stroke-width", "2.3");
        path.setAttribute("stroke-opacity", "0.85");
      });
      cableEls.push(path);
    });

    const drawBox = (x, box, isLeft) => {
      svg.append(svgEl("rect", {
        x, y: box.y0, width: BOX_W, height: box.hgt, rx: 6,
        fill: "#181c24", stroke: "#333b48", "stroke-width": 1,
      }));
      svg.append(svgEl("text", {
        x: x + 10, y: box.y0 + 16, fill: "#9ca3af", "font-size": 11, "font-weight": "600",
      }, box.title));

      box.items.forEach((lbl, i) => {
        const cy = box.y0 + HDR_H + i * ROW_H + ROW_H / 2;
        const isSelected = isLeft && selectedSource === lbl;
        const sinkInfo = !isLeft ? sinkByLabel.get(lbl) : null;
        const activeTarget = isSelected ? "#38bdf8" : (sinkInfo && sinkInfo.value && sinkInfo.value.toLowerCase() !== "off" ? "#e5e7eb" : "#94a3b8");

        const g = svgEl("g", { style: "cursor:pointer;" });
        if (isSelected) {
          g.append(svgEl("rect", {
            x: x + 4, y: cy - ROW_H / 2 + 2, width: BOX_W - 8, height: ROW_H - 4,
            rx: 4, fill: "rgba(56,189,248,0.18)", stroke: "#38bdf8", "stroke-width": 1,
          }));
        } else {
          g.append(svgEl("rect", {
            x: x + 4, y: cy - ROW_H / 2 + 2, width: BOX_W - 8, height: ROW_H - 4,
            rx: 4, fill: "transparent",
          }));
        }
        g.append(svgEl("text", {
          x: isLeft ? x + BOX_W - 18 : x + 18,
          y: cy + 4,
          fill: activeTarget,
          "font-size": 11,
          "text-anchor": isLeft ? "end" : "start",
        }, portLabel(lbl, prefs)));
        g.append(svgEl("circle", {
          cx: isLeft ? x + BOX_W : x,
          cy,
          r: isSelected ? 6 : 4.8,
          fill: isSelected ? "#38bdf8" : "#0e1116",
          stroke: isSelected ? "#e0f2fe" : "#94a3b8",
          "stroke-width": 1.8,
        }));

        g.addEventListener("click", async () => {
          if (isLeft) {
            selectedSource = selectedSource === lbl ? null : lbl;
            statusLine.textContent = selectedSource
              ? `Source selected: ${portLabel(selectedSource, prefs)} — now click a sink port on the right to connect (click again to cancel).`
              : "Click a source port (left), then a sink port (right) to connect — or use the dropdowns below.";
            draw();
          } else if (selectedSource && sinkInfo) {
            const match = (sinkInfo.choices || []).find((c) => c.trim() === selectedSource);
            if (!match) {
              toast(`${portLabel(selectedSource, prefs)} is not a valid source for ${portLabel(lbl, prefs)}`, "error");
              return;
            }
            try {
              await setCtrl(dev.card, sinkInfo.control, match);
              toast(`Routed ${portLabel(selectedSource, prefs)} \u2192 ${portLabel(lbl, prefs)}`);
              selectedSource = null;
              onRouteChanged();
            } catch (err) {
              toast(`Routing failed: ${err.message}`, "error");
            }
          } else if (sinkInfo) {
            statusLine.textContent = `Pick a source port on the left first, or change ${portLabel(lbl, prefs)} using the dropdown below.`;
          }
        });

        svg.append(g);
      });
    };

    leftBoxes.forEach((b) => drawBox(LEFT_X, b, true));
    rightBoxes.forEach((b) => drawBox(RIGHT_X, b, false));
    cableEls.forEach((p) => svg.append(p));

    clear(svgHost, svg);

    // Compact dropdown editor grid for every sink (handles large 16i16 routing easily)
    const rows = allSinks.map((s) => {
      const sel = h(
        "select",
        {
          "aria-label": s.control,
          disabled: !s.writable,
          style: "min-width:140px;",
        },
        (s.choices || []).map((c) => h("option", { value: c, selected: c === s.value }, portLabel(c, prefs)))
      );
      sel.addEventListener("change", async () => {
        try {
          await setCtrl(dev.card, s.control, sel.value);
          toast(`${portLabel(s.label, prefs)} \u2190 ${portLabel(sel.value, prefs)}`);
          onRouteChanged();
        } catch (err) {
          sel.value = s.value;
          toast(`Failed: ${err.message}`, "error");
        }
      });
      return h(
        "div",
        {
          style: "display:flex;align-items:center;justify-content:space-between;gap:8px;padding:4px 8px;background:#161a22;border:1px solid #2b3240;border-radius:6px;",
        },
        h("span", { class: "small", style: "font-weight:500;" }, portLabel(s.label, prefs)),
        sel
      );
    });

    clear(
      editorHost,
      h("h4", { style: "margin:4px 0 8px;font-size:12px;color:#9ca3af;text-transform:uppercase;letter-spacing:.04em;" }, "Sink Routing Assignments"),
      h("div", { style: "display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:6px;" }, ...rows)
    );
  }

  const toggleAllBtn = h(
    "button",
    { class: "btn btn-sm", type: "button" },
    "Show all ports"
  );
  toggleAllBtn.addEventListener("click", () => {
    showAll = !showAll;
    toggleAllBtn.textContent = showAll ? "Apply hidden filter" : "Show all ports";
    draw();
  });

  const refreshBtn = h("button", { class: "btn btn-sm", type: "button", onclick: onRouteChanged }, "Refresh routing");

  wrap.append(
    h("div", { class: "buttons", style: "align-items:center;justify-content:space-between;" }, h("div", { class: "buttons" }, refreshBtn, toggleAllBtn)),
    statusLine,
    svgHost,
    editorHost
  );

  draw();
  return wrap;
}

function renderMixerMatrix(mixer, dev, prefs, onSavePrefs) {
  const mixes = mixer?.mixes || [];
  const inputs = mixer?.inputs || [];
  if (!mixes.length || !inputs.length) {
    return h(
      "p",
      { class: "note" },
      dev.profile?.has_mixer === false
        ? `${dev.profile.display_name || dev.model} does not include an internal hardware mixer matrix.`
        : "No Mix A..F matrix controls reported by ALSA for this device."
    );
  }

  const cellMap = new Map();
  for (const c of (mixer.cells || [])) {
    cellMap.set(`${c.mix}:${c.input}`, c);
  }

  let stereoLink = !!prefs.stereoMixPairs;
  const linkChk = h("input", { type: "checkbox", checked: stereoLink });
  linkChk.addEventListener("change", () => {
    stereoLink = linkChk.checked;
    prefs.stereoMixPairs = stereoLink;
    onSavePrefs();
  });

  const pairPartner = (mixId) => {
    const idx = mixes.indexOf(mixId);
    if (idx < 0) return null;
    const partnerIdx = idx % 2 === 0 ? idx + 1 : idx - 1;
    return partnerIdx >= 0 && partnerIdx < mixes.length ? mixes[partnerIdx] : null;
  };

  const sliderEls = new Map();

  const headerRow = h(
    "tr",
    {},
    h("th", { style: "text-align:left;padding:6px 8px;position:sticky;left:0;background:#161a22;z-index:2;border-bottom:1px solid #30363d;" }, "Input"),
    ...mixes.map((m) =>
      h("th", { style: "text-align:center;padding:6px 8px;min-width:96px;border-bottom:1px solid #30363d;color:#e5e7eb;" }, `Mix ${m}`)
    )
  );

  const bodyRows = inputs.map((inp) =>
    h(
      "tr",
      {},
      h("td", { style: "padding:6px 8px;font-weight:600;font-size:12px;position:sticky;left:0;background:#161a22;z-index:1;border-bottom:1px solid #232833;white-space:nowrap;" }, portLabel(inp, prefs)),
      ...mixes.map((m) => {
        const key = `${m}:${inp}`;
        const cell = cellMap.get(key);
        if (!cell || !cell.volume) {
          return h("td", { style: "text-align:center;padding:6px;border-bottom:1px solid #232833;color:#4b5563;" }, "\u2014");
        }
        const vol = cell.volume;
        const curVal = Number(vol.value);
        const lo = Number(vol.min ?? 0);
        const hi = Number(vol.max ?? 100);
        const pct = hi > lo ? Math.round(((curVal - lo) / (hi - lo)) * 100) : 0;

        const readout = h("span", { style: "font-size:10px;font-family:monospace;color:#cbd5e1;" }, `${pct}%`);
        const td = h("td", {
          style: `padding:6px 8px;border-bottom:1px solid #232833;background:${pct > 0 ? "rgba(56,189,248,0.08)" : "transparent"};`,
        });

        const slider = h("input", {
          type: "range",
          min: lo,
          max: hi,
          step: vol.step || 1,
          value: curVal,
          title: `${vol.name} (${curVal}/${hi}) — double-click to mute`,
          style: "width:100%;accent-color:#38bdf8;cursor:pointer;",
        });
        sliderEls.set(key, { slider, readout, vol, td });

        let last = Number(slider.value);
        const show = (el, v) => {
          const np = hi > lo ? Math.round(((v - lo) / (hi - lo)) * 100) : 0;
          el.slider.value = String(v);
          el.readout.textContent = `${np}%`;
          el.td.style.background = np > 0 ? "rgba(56,189,248,0.08)" : "transparent";
        };
        const applyCell = async (newVal, propagate = true) => {
          const nv = Math.max(lo, Math.min(hi, Number(newVal)));
          show({ slider, readout, td }, nv);
          try {
            await setCtrl(dev.card, vol.name, nv);
            last = nv;
          } catch (err) {
            show({ slider, readout, td }, last);
            toast(`Mixer update failed: ${err.message}`, "error");
            return;
          }
          if (propagate && stereoLink) {
            const partner = pairPartner(m);
            if (partner) {
              const pObj = sliderEls.get(`${partner}:${inp}`);
              if (pObj) {
                show(pObj, nv);
                setCtrl(dev.card, pObj.vol.name, nv, true).catch((err) => toast(`Mixer update failed: ${err.message}`, "error")); // the same change, asked about above
              }
            }
          }
        };

        slider.addEventListener("input", () => {
          const nv = Number(slider.value);
          const np = hi > lo ? Math.round(((nv - lo) / (hi - lo)) * 100) : 0;
          readout.textContent = `${np}%`;
          td.style.background = np > 0 ? "rgba(56,189,248,0.08)" : "transparent";
        });
        slider.addEventListener("change", () => applyCell(slider.value, true));
        slider.addEventListener("dblclick", () => applyCell(lo, true));

        td.append(
          h("div", { style: "display:flex;flex-direction:column;align-items:center;gap:2px;" }, slider, readout)
        );
        return td;
      })
    )
  );

  const muteAllBtn = h("button", { class: "btn btn-sm", type: "button" }, "Mute all crosspoints");
  muteAllBtn.addEventListener("click", async () => {
    if (!window.confirm("Set all internal mixer crosspoints to 0?")) return;
    for (const { slider, readout, vol, td } of sliderEls.values()) {
      slider.value = String(vol.min ?? 0);
      readout.textContent = "0%";
      td.style.background = "transparent";
      await setCtrl(dev.card, vol.name, vol.min ?? 0).catch(() => {});
    }
    toast("All mixer crosspoints muted");
  });

  return h(
    "div",
    {},
    h(
      "div",
      { class: "buttons", style: "align-items:center;justify-content:space-between;margin-bottom:8px;" },
      h("label", { style: "display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;" }, linkChk, "Stereo-link Mix pairs (A+B, C+D, ...)"),
      muteAllBtn
    ),
    h("p", { class: "muted small", style: "margin:0 0 8px;" }, "Drag sliders to blend hardware inputs into each mix bus. Double-click a slider to mute it."),
    h(
      "div",
      { style: "overflow-x:auto;border:1px solid #30363d;border-radius:8px;background:#111318;" },
      h("table", { style: "border-collapse:collapse;width:100%;font-size:12px;" }, h("thead", {}, headerRow), h("tbody", {}, ...bodyRows))
    )
  );
}

function renderControlWidget(card, ctrl) {
  const label = ctrl.short_label || ctrl.name;
  if (ctrl.type === "ENUMERATED" && ctrl.choices?.length) {
    const sel = h(
      "select",
      { "aria-label": ctrl.name, disabled: !ctrl.writable, style: "width:100%;" },
      ctrl.choices.map((c) => h("option", { value: c, selected: c === ctrl.value }, c))
    );
    let last = sel.value;
    sel.addEventListener("change", async () => {
      try {
        await setCtrl(card, ctrl.name, sel.value);
        last = sel.value;
        toast(`${ctrl.name} = ${sel.value}`);
      } catch (err) {
        sel.value = last;
        toast(`Failed: ${err.message}`, "error");
      }
    });
    return h("div", { style: "display:flex;flex-direction:column;gap:2px;" }, h("span", { style: "font-size:10px;color:#9ca3af;" }, label), sel);
  }
  if (ctrl.type === "BOOLEAN") {
    let active = String(ctrl.value).toLowerCase() === "on" || String(ctrl.value) === "1";
    const isDanger = /phantom|48v/i.test(ctrl.name);
    const btn = h(
      "button",
      {
        type: "button",
        disabled: !ctrl.writable,
        style: `width:100%;padding:5px 8px;border-radius:6px;border:1px solid ${active ? (isDanger ? "#ef4444" : "#38bdf8") : "#374151"};background:${active ? (isDanger ? "rgba(239,68,68,0.2)" : "rgba(56,189,248,0.2)") : "#111318"};color:${active ? "#f8fafc" : "#9ca3af"};font-size:11px;font-weight:600;cursor:pointer;`,
      },
      `${label}: ${active ? "ON" : "OFF"}`
    );
    btn.addEventListener("click", async () => {
      const next = !active;
      try {
        await setCtrl(card, ctrl.name, next ? "on" : "off");
        active = next;
        btn.textContent = `${label}: ${active ? "ON" : "OFF"}`;
        btn.style.borderColor = active ? (isDanger ? "#ef4444" : "#38bdf8") : "#374151";
        btn.style.background = active ? (isDanger ? "rgba(239,68,68,0.2)" : "rgba(56,189,248,0.2)") : "#111318";
        btn.style.color = active ? "#f8fafc" : "#9ca3af";
      } catch (err) {
        toast(`Failed: ${err.message}`, "error");
      }
    });
    return btn;
  }
  if (ctrl.type === "INTEGER") {
    const lo = Number(ctrl.min ?? 0);
    const hi = Number(ctrl.max ?? 100);
    const cur = Number(ctrl.value ?? lo);
    const pct = hi > lo ? Math.round(((cur - lo) / (hi - lo)) * 100) : 0;
    const valSpan = h("span", { style: "font-family:monospace;font-size:10px;color:#cbd5e1;" }, `${pct}%`);
    const slider = h("input", {
      type: "range",
      min: lo,
      max: hi,
      step: ctrl.step || 1,
      value: cur,
      disabled: !ctrl.writable,
      style: "width:100%;accent-color:#38bdf8;",
    });
    slider.addEventListener("input", () => {
      const nv = Number(slider.value);
      valSpan.textContent = `${hi > lo ? Math.round(((nv - lo) / (hi - lo)) * 100) : 0}%`;
    });
    let last = slider.value;
    slider.addEventListener("change", async () => {
      try {
        await setCtrl(card, ctrl.name, slider.value);
        last = slider.value;
      } catch (err) {
        slider.value = last;
        slider.dispatchEvent(new Event("input"));
        toast(`Failed: ${err.message}`, "error");
      }
    });
    return h(
      "div",
      { style: "display:flex;flex-direction:column;gap:2px;" },
      h("div", { style: "display:flex;justify-content:space-between;" }, h("span", { style: "font-size:10px;color:#9ca3af;" }, label), valSpan),
      slider
    );
  }
  return h("div", { class: "small muted" }, `${label}: ${ctrl.value}`);
}

function renderIoStrips(state, dev, prefs) {
  const inStrips = state?.input_strips || [];
  const outStrips = state?.output_strips || [];
  const monCtrls = state?.monitor_controls || [];

  const drawStripGrid = (title, strips, accent) => {
    if (!strips.length) return null;
    return h(
      "div",
      { style: "margin-bottom:14px;" },
      h("h4", { style: "margin:0 0 8px;font-size:12px;color:#9ca3af;text-transform:uppercase;letter-spacing:.04em;" }, title),
      h(
        "div",
        { style: "display:grid;grid-template-columns:repeat(auto-fill,minmax(175px,1fr));gap:8px;" },
        ...strips.map((strip) =>
          h(
            "div",
            {
              style: `background:#141820;border:1px solid #2b3240;border-top:3px solid ${accent};border-radius:8px;padding:10px;display:flex;flex-direction:column;gap:8px;`,
            },
            h("div", { style: "font-weight:700;font-size:12px;color:#f3f4f6;" }, portLabel(strip.label, prefs)),
            ...(strip.controls || []).map((c) => renderControlWidget(dev.card, c))
          )
        )
      )
    );
  };

  const parts = [
    drawStripGrid("Input Channel Strips", inStrips, "#38bdf8"),
    drawStripGrid("Output / Headphone / Monitor Strips", outStrips, "#4ade80"),
  ].filter(Boolean);

  if (monCtrls.length) {
    parts.push(
      h(
        "div",
        {},
        h("h4", { style: "margin:0 0 8px;font-size:12px;color:#9ca3af;text-transform:uppercase;letter-spacing:.04em;" }, "Monitor Groups & Global Hardware Switches"),
        h(
          "div",
          { style: "display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:8px;background:#141820;border:1px solid #2b3240;border-radius:8px;padding:10px;" },
          ...monCtrls.map((c) => renderControlWidget(dev.card, c))
        )
      )
    );
  }

  if (!parts.length) {
    return h("p", { class: "note" }, "No individual input/output strip controls reported by ALSA for this device.");
  }
  return h("div", {}, ...parts);
}

function renderLevelsPanel(dev, meta) {
  let timer = null;
  const peakHold = new Map();
  const meterHost = h("div", { style: "margin-top:10px;" }, h("p", { class: "muted small" }, "Click 'Start live meters' to poll hardware peak levels."));
  const toggleBtn = h("button", { class: "btn btn-sm btn-primary", type: "button" }, "Start live meters");
  const statusSpan = h("span", { class: "muted small" }, "Stopped");

  const syncBadgeColor = /lock/i.test(meta?.sync_status || "") ? "#22c55e" : "#f59e0b";
  const badges = h(
    "div",
    { style: "display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px;" },
    meta?.clock_source ? h("span", { style: "padding:3px 8px;border-radius:999px;background:#1b202b;border:1px solid #30363d;font-size:11px;" }, `Clock: ${meta.clock_source}`) : null,
    meta?.sync_status ? h("span", { style: `padding:3px 8px;border-radius:999px;background:#1b202b;border:1px solid ${syncBadgeColor};color:${syncBadgeColor};font-size:11px;font-weight:600;` }, `Sync: ${meta.sync_status}`) : null,
    meta?.sample_rate ? h("span", { style: "padding:3px 8px;border-radius:999px;background:#1b202b;border:1px solid #30363d;font-size:11px;" }, `Rate: ${meta.sample_rate}`) : null
  );

  async function poll() {
    try {
      const res = await get(`/api/v2/focusrite/levels?card=${dev.card}`);
      const meters = res?.meters || [];
      if (!meters.length) {
        clear(
          meterHost,
          h("p", { class: "note" }, "This device/driver version does not expose an ALSA 'Level Meter' control. 2nd/3rd Gen Scarletts expose meters with the scarlett2 kernel driver; 4th Gen 16i16 requires fcp-server.")
        );
        stop();
        return;
      }
      const cols = meters.map((m) => {
        const key = `${m.name}:${m.channel}`;
        const prevHold = peakHold.get(key) || 0;
        const hold = m.pct >= prevHold ? m.pct : Math.max(m.pct, prevHold - 2.5);
        peakHold.set(key, hold);
        const fillColor = m.clip ? "#ef4444" : m.pct > 75 ? "#f59e0b" : "#22c55e";
        return h(
          "div",
          { style: "display:flex;flex-direction:column;align-items:center;gap:4px;min-width:34px;" },
          h(
            "div",
            { style: "position:relative;width:16px;height:140px;background:#0e1116;border:1px solid #30363d;border-radius:4px;overflow:hidden;" },
            h("div", { style: `position:absolute;bottom:0;left:0;right:0;height:${Math.max(0, Math.min(100, m.pct))}%;background:${fillColor};transition:height 80ms linear;` }),
            h("div", { style: `position:absolute;left:0;right:0;bottom:${Math.max(0, Math.min(99, hold))}%;height:2px;background:#f8fafc;` })
          ),
          h("span", { style: "font-size:10px;font-family:monospace;color:#cbd5e1;" }, m.db <= -95 ? "-inf" : `${m.db}`),
          h("span", { style: "font-size:10px;color:#9ca3af;" }, m.label)
        );
      });
      clear(
        meterHost,
        h("div", { style: "display:flex;flex-wrap:wrap;gap:10px;padding:12px;background:#111318;border:1px solid #30363d;border-radius:8px;overflow-x:auto;" }, ...cols)
      );
      statusSpan.textContent = `Live (${meters.length} channels)`;
    } catch (err) {
      clear(meterHost, h("p", { class: "note warn" }, `Meter poll failed: ${err.message}`));
      stop();
    }
  }

  function stop() {
    if (timer) {
      window.clearInterval(timer);
      timer = null;
    }
    toggleBtn.textContent = "Start live meters";
    toggleBtn.className = "btn btn-sm btn-primary";
    statusSpan.textContent = "Stopped";
  }

  function start() {
    if (timer) return;
    toggleBtn.textContent = "Stop live meters";
    toggleBtn.className = "btn btn-sm";
    statusSpan.textContent = "Polling\u2026";
    poll();
    timer = window.setInterval(poll, 300);
  }

  toggleBtn.addEventListener("click", () => (timer ? stop() : start()));

  const el = h(
    "div",
    {},
    badges,
    h("div", { class: "buttons", style: "align-items:center;" }, toggleBtn, statusSpan),
    meterHost
  );
  el._stopMeters = stop;
  return el;
}

export function mountFocusrite(host) {
  let busy = false;
  const activeTimers = [];

  function stopAllTimers() {
    while (activeTimers.length) {
      const fn = activeTimers.pop();
      try { fn(); } catch { /* ignore */ }
    }
  }

  async function refresh() {
    stopAllTimers();
    let data;
    let snaps = [];
    try {
      data = await get("/api/v2/focusrite/status");
      const snapRes = await get("/api/v2/focusrite/snapshots").catch(() => ({ snapshots: [] }));
      snaps = snapRes?.snapshots || [];
    } catch {
      clear(host);
      return;
    }
    const devs = data?.devices || [];
    if (!devs.length) {
      clear(host);
      return;
    }

    const cards = devs.map((d) => {
      const prefs = loadPrefs(d);
      const profile = d.profile || {};
      const summary = [
        profile.display_name || d.generation,
        d.clock_source ? `Clock: ${d.clock_source}` : "",
        d.sync_status ? `(${d.sync_status})` : "",
      ].filter(Boolean).join(" \u00b7 ");

      const notes = [];
      if (d.msd_mode) {
        notes.push(
          h(
            "p",
            { class: "note warn" },
            "MSD ('Easy Start') mode is active. Disable it via firmware update or the optional ",
            h("strong", {}, "Focusrite Scarlett2 CLI"),
            " in Maintain \u2192 Updates to unlock all audio channels and mixer controls."
          )
        );
      }
      if (d.needs_fcp && !d.fcp_installed) {
        notes.push(
          h(
            "p",
            { class: "note warn" },
            `${d.model} is a large 4th Gen Scarlett. Install `,
            h("strong", {}, "Focusrite 4th Gen FCP"),
            " from Maintain \u2192 Updates for full mixer/routing control."
          )
        );
      }
      if (profile.notes) {
        notes.push(h("p", { class: "muted small", style: "margin:4px 0 8px;" }, profile.notes));
      }

      // --- Tab state & lazy loader for full mixer state ---
      let mixerState = null;
      let activeTab = "overview";
      let currentMetersEl = null;

      const tabPanel = h("div", { style: "padding-top:10px;" });
      const tabButtons = new Map();

      async function ensureMixerState(force = false) {
        if (mixerState && !force) return mixerState;
        try {
          mixerState = await get(`/api/v2/focusrite/mixer?card=${d.card}`);
          return mixerState;
        } catch (err) {
          toast(`Could not load full Focusrite mixer state: ${err.message}`, "error");
          return null;
        }
      }

      function renderOverviewTab() {
        const fields = [];
        if (d.clock_choices?.length) {
          const sel = h(
            "select",
            { "aria-label": "Focusrite clock source", disabled: busy },
            d.clock_choices.map((c) => h("option", { value: c, selected: c === d.clock_source }, c))
          );
          sel.addEventListener("change", async () => {
            busy = true;
            try {
              await setCtrl(d.card, d.clock_control || "Clock Source", sel.value);
              toast(`Clock source set to ${sel.value}`);
            } catch (err) {
              toast(`Could not set clock source: ${err.message}`, "error");
            } finally {
              busy = false;
              refresh();
            }
          });
          fields.push(
            h(
              "div",
              { class: "field" },
              h("span", { class: "field-label" }, "Clock source"),
              sel,
              d.sync_status ? h("p", { class: "muted small" }, `Sync status: ${d.sync_status}`) : null
            )
          );
        }

        // One-click hardware presets
        const presetTransparentBtn = h("button", { class: "btn", type: "button", disabled: busy }, "Transparent Pass-Through");
        presetTransparentBtn.addEventListener("click", async () => {
          busy = true;
          try {
            const res = await post("/api/v2/focusrite/preset", { card: d.card, preset: "transparent" });
            toast(`Applied Transparent Pass-Through (${res.applied_count || 0} controls)`);
          } catch (err) {
            toast(`Preset failed: ${err.message}`, "error");
          } finally {
            busy = false;
            mixerState = null;
            refresh();
          }
        });

        const presetDirectBtn = h("button", { class: "btn", type: "button", disabled: busy }, "Direct Monitor");
        presetDirectBtn.addEventListener("click", async () => {
          busy = true;
          try {
            const res = await post("/api/v2/focusrite/preset", { card: d.card, preset: "direct_monitor" });
            toast(`Applied Direct Monitor (${res.applied_count || 0} controls)`);
          } catch (err) {
            toast(`Preset failed: ${err.message}`, "error");
          } finally {
            busy = false;
            mixerState = null;
            refresh();
          }
        });

        const presetButtons = [presetTransparentBtn];
        if (profile.has_mixer !== false) presetButtons.push(presetDirectBtn);
        if ((d.clock_choices || []).some((c) => /s\/?pdif/i.test(c))) {
          const spdifBtn = h("button", { class: "btn", type: "button", disabled: busy }, "S/PDIF Clocked");
          spdifBtn.addEventListener("click", async () => {
            try {
              await post("/api/v2/focusrite/preset", { card: d.card, preset: "spdif_clock" });
              toast("Switched Clock Source to S/PDIF");
              refresh();
            } catch (err) {
              toast(`Preset failed: ${err.message}`, "error");
            }
          });
          presetButtons.push(spdifBtn);
        }
        presetButtons.push(h("button", { class: "btn", type: "button", onclick: refresh }, "Refresh"));

        fields.push(
          h(
            "div",
            { class: "field" },
            h("span", { class: "field-label" }, "One-click presets"),
            h("div", { class: "buttons" }, ...presetButtons),
            h("p", { class: "muted small" }, "Transparent Pass-Through maps physical inputs to USB capture and USB playback to outputs with direct monitoring muted so CamillaDSP owns all DSP.")
          )
        );

        // Snapshots (Save / Load / Download / Upload / Delete)
        const snapNameInput = h("input", { type: "text", placeholder: "Snapshot name (e.g. Music 96k)", "aria-label": "Snapshot name" });
        const saveSnapBtn = h("button", { class: "btn btn-sm", type: "button" }, "Save snapshot");
        saveSnapBtn.addEventListener("click", async () => {
          const name = snapNameInput.value.trim();
          if (!name) return toast("Enter a snapshot name first", "error");
          saveSnapBtn.disabled = true;
          try {
            const res = await post("/api/v2/focusrite/snapshots/save", { card: d.card, name });
            toast(`Saved snapshot '${res.name}' (${res.control_count} controls)`);
            refresh();
          } catch (err) {
            toast(`Save failed: ${err.message}`, "error");
            saveSnapBtn.disabled = false;
          }
        });

        const snapSel = h(
          "select",
          { "aria-label": "Saved Focusrite snapshots", disabled: !snaps.length },
          snaps.length
            ? snaps.map((s) => h("option", { value: s.name }, `${s.name} (${s.control_count} ctrls)`))
            : h("option", { value: "" }, "No snapshots saved")
        );
        const loadSnapBtn = h("button", { class: "btn btn-sm btn-primary", type: "button", disabled: !snaps.length }, "Load");
        loadSnapBtn.addEventListener("click", async () => {
          loadSnapBtn.disabled = true;
          try {
            const res = await post("/api/v2/focusrite/snapshots/load", { card: d.card, name: snapSel.value });
            const failed = res.errors?.length || 0;
            toast(`Loaded '${res.name}': ${res.changed_count} setting(s) changed${failed ? `, ${failed} not accepted (${res.errors[0]})` : ""}`, failed ? "error" : undefined);
            mixerState = null;
            refresh();
          } catch (err) {
            toast(`Load failed: ${err.message}`, "error");
            loadSnapBtn.disabled = false;
          }
        });
        const dlSnapBtn = h("button", { class: "btn btn-sm", type: "button", disabled: !snaps.length }, "Download");
        dlSnapBtn.addEventListener("click", () => {
          if (!snapSel.value) return;
          const a = document.createElement("a");
          a.href = `/api/v2/focusrite/snapshots/${encodeURIComponent(snapSel.value)}/download`;
          a.download = `${snapSel.value}.json`;
          document.body.appendChild(a);
          a.click();
          a.remove();
        });

        const fileInput = h("input", { type: "file", accept: ".json,application/json", style: "display:none" });
        fileInput.addEventListener("change", async () => {
          const f = fileInput.files?.[0];
          if (!f) return;
          try {
            const parsed = JSON.parse(await f.text());
            const res = await post("/api/v2/focusrite/snapshots/upload", parsed);
            toast(`Uploaded snapshot '${res.name}' (${res.control_count} controls)`);
            refresh();
          } catch (err) {
            toast(`Upload failed: ${err.message}`, "error");
          } finally {
            fileInput.value = "";
          }
        });
        const upSnapBtn = h("button", { class: "btn btn-sm", type: "button" }, "Upload JSON");
        upSnapBtn.addEventListener("click", () => fileInput.click());

        const delSnapBtn = h("button", { class: "btn btn-sm btn-danger", type: "button", disabled: !snaps.length }, "Delete");
        delSnapBtn.addEventListener("click", async () => {
          if (!window.confirm(`Delete snapshot '${snapSel.value}'?`)) return;
          try {
            await del(`/api/v2/focusrite/snapshots/${encodeURIComponent(snapSel.value)}`);
            toast(`Deleted '${snapSel.value}'`);
            refresh();
          } catch (err) {
            toast(`Delete failed: ${err.message}`, "error");
          }
        });

        fields.push(
          h(
            "div",
            { class: "field" },
            h("span", { class: "field-label" }, "Hardware snapshots"),
            h("div", { class: "buttons" }, snapNameInput, saveSnapBtn, upSnapBtn, fileInput),
            h("div", { class: "buttons", style: "margin-top:6px" }, snapSel, loadSnapBtn, dlSnapBtn, delSnapBtn)
          )
        );

        // Device Config (custom port labels & hidden ports stored locally in browser)
        const cfgBtn = h("button", { class: "btn btn-sm", type: "button" }, "Edit port names & visibility");
        const cfgHost = h("div", { style: "margin-top:8px;" });
        cfgBtn.addEventListener("click", async () => {
          const st = await ensureMixerState(false);
          if (!st) return;
          const allPorts = [
            ...(st.routing?.sources?.hw_in || []),
            ...(st.routing?.sources?.pcm_out || []),
            ...(st.routing?.sinks?.pcm_in || []),
            ...(st.routing?.sinks?.hw_out || []),
            ...(st.routing?.sources?.mix_out || []),
            ...(st.routing?.sinks?.mix_in || []),
          ];
          const unique = [...new Set(allPorts)];
          if (!unique.length) {
            clear(cfgHost, h("p", { class: "muted small" }, "No configurable routing ports reported for this device."));
            return;
          }
          const rows = unique.map((raw) => {
            const inp = h("input", {
              type: "text",
              value: prefs.labels[raw] || "",
              placeholder: raw,
              style: "flex:1;min-width:120px;",
            });
            inp.addEventListener("change", () => {
              if (inp.value.trim()) prefs.labels[raw] = inp.value.trim();
              else delete prefs.labels[raw];
              savePrefs(d, prefs);
            });
            const chk = h("input", { type: "checkbox", checked: !(prefs.hidden || []).includes(raw) });
            chk.addEventListener("change", () => {
              const s = new Set(prefs.hidden || []);
              if (chk.checked) s.delete(raw);
              else s.add(raw);
              prefs.hidden = [...s];
              savePrefs(d, prefs);
            });
            return h(
              "div",
              { style: "display:flex;align-items:center;gap:6px;font-size:12px;" },
              chk,
              h("span", { style: "width:105px;color:#9ca3af;" }, raw),
              inp
            );
          });
          clear(
            cfgHost,
            h("p", { class: "muted small", style: "margin:0 0 6px;" }, "Uncheck to hide unused ports in the Patchbay. Rename ports to match your studio setup (saved in this browser)."),
            h("div", { style: "display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:6px;" }, ...rows)
          );
        });

        fields.push(
          h(
            "div",
            { class: "field" },
            h("span", { class: "field-label" }, "Device config"),
            h("div", { class: "buttons" }, cfgBtn),
            cfgHost
          )
        );

        clear(tabPanel, h("div", { class: "fields" }, ...fields));
      }

      async function selectTab(tabId) {
        activeTab = tabId;
        if (currentMetersEl?._stopMeters) {
          currentMetersEl._stopMeters();
          currentMetersEl = null;
        }
        for (const [id, btn] of tabButtons.entries()) {
          const isAct = id === tabId;
          btn.style.background = isAct ? "#1f2937" : "transparent";
          btn.style.color = isAct ? "#f8fafc" : "#9ca3af";
          btn.style.borderBottom = isAct ? "2px solid #38bdf8" : "2px solid transparent";
        }

        if (tabId === "overview") {
          renderOverviewTab();
          return;
        }

        clear(tabPanel, h("p", { class: "muted small" }, "Loading hardware state\u2026"));
        const st = await ensureMixerState(tabId === "routing");
        if (!st || activeTab !== tabId) return;

        if (tabId === "routing") {
          clear(
            tabPanel,
            renderRoutingPatchbay(st.routing || {}, d, prefs, async () => {
              mixerState = null;
              await selectTab("routing");
            })
          );
        } else if (tabId === "mixer") {
          clear(tabPanel, renderMixerMatrix(st.mixer || {}, d, prefs, () => savePrefs(d, prefs)));
        } else if (tabId === "strips") {
          clear(tabPanel, renderIoStrips(st, d, prefs));
        } else if (tabId === "levels") {
          const mEl = renderLevelsPanel(d, st.meta || {});
          currentMetersEl = mEl;
          activeTimers.push(() => mEl._stopMeters && mEl._stopMeters());
          clear(tabPanel, mEl);
        }
      }

      const tabsDef = [
        ["overview", "Overview & Presets"],
        ["routing", "Routing Patchbay"],
        ["mixer", "Mixer Matrix"],
        ["strips", "I/O Strips"],
        ["levels", "Levels & Meters"],
      ];

      const tabBar = h(
        "div",
        { style: "display:flex;flex-wrap:wrap;gap:4px;border-bottom:1px solid #30363d;margin-top:6px;" },
        ...tabsDef.map(([id, label]) => {
          const btn = h(
            "button",
            {
              type: "button",
              style: "padding:7px 12px;background:transparent;border:none;border-bottom:2px solid transparent;color:#9ca3af;font-size:12px;font-weight:600;cursor:pointer;border-radius:4px 4px 0 0;",
              onclick: () => selectTab(id),
            },
            label
          );
          tabButtons.set(id, btn);
          return btn;
        })
      );

      const body = h("div", { class: "block-body" }, ...notes, tabBar, tabPanel);
      selectTab("overview");

      return h(
        "section",
        { class: "block", id: `block-focusrite-${d.card}` },
        h("header", {}, h("h3", {}, `Focusrite ${d.model}`), h("span", { class: "summary" }, summary)),
        body
      );
    });

    clear(host, ...cards);
  }

  refresh();
  return refresh;
}
