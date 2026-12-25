// Listen -> Now playing: phone-first. Artwork, what is playing, formats in and out,
// what the signal path is doing, and the live volume / EQ / lock controls.

import { clear, h } from "../../core/dom.js";
import { canBeBitPerfect, formatLine, sourceName } from "../../core/format.js";
import { state, subscribe } from "../../core/store.js";
import { eqQuickSelect, movieSwitch, profileQuickSelect, releaseLockButton, volumeControl } from "./controls.js";

export function mount(el) {
  const art = h("img", { class: "art", id: "np-art", alt: "Album cover", hidden: true });
  const title = h("div", { class: "np-title", id: "np-title" }, "Nothing playing");
  const artist = h("div", { class: "np-artist", id: "np-artist" });
  const album = h("div", { class: "np-album muted" });
  const source = h("span", { class: "badge", id: "np-source" }, "IDLE");
  const inLine = h("span", { id: "np-in" });
  const outLine = h("span", { id: "np-out" });
  const path = h("div", { class: "np-path", id: "np-path" });
  const vol = volumeControl();
  const eqq = eqQuickSelect();
  const prof = profileQuickSelect();
  const release = releaseLockButton();
  const movies = movieSwitch();

  clear(
    el,
    h("h2", { class: "sr-only" }, "Now Playing"),
    h(
      "div",
      { class: "nowplaying" },
      art,
      h("div", { class: "np-meta" }, source, title, artist, album),
      h("dl", { class: "np-formats" }, h("dt", {}, "In"), h("dd", {}, inLine), h("dt", {}, "Out"), h("dd", {}, outLine)),
      path,
      h("div", { class: "controls" }, vol?.el, movies.el, prof.el, eqq?.el, release.el)
    )
  );

  function update() {
    const st = state.status;
    if (!st) return;
    const s = st.stream || {};
    title.textContent = s.title || (s.active_source ? sourceName(s.active_source) : "Nothing playing");
    artist.textContent = s.artist || "";
    album.textContent = s.album || "";
    source.textContent = s.active_source ? `${sourceName(s.active_source)} \u00b7 ${s.state}` : "IDLE";
    if (s.artwork_url) {
      if (art.getAttribute("src") !== s.artwork_url) art.src = s.artwork_url;
      art.hidden = false;
    } else art.hidden = true;
    inLine.textContent = formatLine(s, "incoming") || "\u2014";
    outLine.textContent = formatLine(s, "outgoing") || "\u2014";
    const chips = [];
    if (!st.dsp_active) chips.push(h("span", { class: "chip chip-good" }, canBeBitPerfect(s.active_source) ? "Bit-perfect" : "No processing"));
    else {
      chips.push(h("span", { class: "chip chip-dsp" }, "DSP"));
      if (st.audio?.resample_enabled) chips.push(h("span", { class: "chip" }, "Resampling"));
      if (st.eq?.enabled) chips.push(h("span", { class: "chip" }, "Room EQ"));
      if (st.volume?.mode === "software") chips.push(h("span", { class: "chip" }, "Software volume"));
    }
    clear(path, chips);
    vol?.update(st);
    eqq?.update(st);
    release.update(st);
    prof.update(st);
    movies.update();
  }

  update();
  return subscribe((kind) => {
    if (kind === "status") update();
    else if (kind === "config") eqq?.refill();
  });
}
