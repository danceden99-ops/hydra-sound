// Configure -> Sources: the advertised name, the lock policy and one block per source.
// Only sources the manifest says exist in this install profile are listed. Sources that are
// off stay out of the way and are added with "+ Add source".

import { get, post } from "../../core/api.js";
import { SOURCE_NAMES } from "../../core/apply.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, number, secret, select, text, textarea, toggle } from "../../core/forms.js";
import { setValue, value } from "../../core/pending.js";
import { rerender } from "../../core/render.js";
import { featureAvailable, state, subscribe } from "../../core/store.js";
import { lineInputControls, pollLineInput } from "./line-input.js";

const R = (id, field) => `@renderers.${id}.${field}`;
const on = (id) => Boolean(value(`renderers.${id}.enabled`));

const AUTH_MODES = [
  { value: "zeroconf", label: "Zeroconf (pick the device in the app)" },
  { value: "credentials", label: "Account login" },
];
const LOCK_MODES = [
  { value: "preempt_paused", label: "A new source can take over once the current one is paused" },
  { value: "strict", label: "Strict: the first source keeps the output until it stops" },
  { value: "last_wins", label: "Last wins: the newest source always takes over" },
];

// Shared by the Sources page and the signal-flow side panel.
export const SOURCE_ORDER = ["spotify", "qobuz", "airplay", "dlna", "slimproto", "googlecast", "bluetooth", "vban", "aes67", "usb_input"];

// Fields a source block draws only in some states; never generate them.
const CONDITIONAL = {
  spotify: ["renderers.spotify.username", "renderers.spotify.password"],
  qobuz: ["renderers.qobuz.email", "renderers.qobuz.password"],
  usb_input: ["renderers.usb_input.device_id", "renderers.usb_input.device_name", "renderers.usb_input.input_port", "renderers.usb_input.sample_rate", "renderers.usb_input.input_type"],
};

let sapStreams = [];

function enabledField(id, extra = {}) {
  return toggle(R(id, "enabled"), `Enable ${SOURCE_NAMES[id]}`, extra);
}

const SOURCES = {
  spotify: {
    summary: () => (on("spotify") ? (value("renderers.spotify.auth_mode") === "credentials" ? "On, account login" : "On") : "Off"),
    build() {
      const creds = value("renderers.spotify.auth_mode") === "credentials";
      return {
        basic: [
          enabledField("spotify"),
          select(R("spotify", "auth_mode"), "Sign-in", AUTH_MODES),
          creds ? text(R("spotify", "username"), "Username") : null,
          creds ? secret(R("spotify", "password"), "Password") : null,
        ],
        advanced: [
          select(R("spotify", "bitrate"), "Bitrate", [96, 160, 320].map((b) => ({ value: b, label: `${b} kbps` })), { advanced: true }),
          toggle(R("spotify", "normalisation"), "Loudness normalisation", { advanced: true, hint: "Evens out track levels inside Spotify. Off keeps tracks at their mastered level." }),
        ],
      };
    },
  },
  qobuz: {
    summary: () => (on("qobuz") ? "On" : "Off"),
    build() {
      const creds = value("renderers.qobuz.auth_mode") === "credentials";
      return {
        basic: [
          enabledField("qobuz"),
          select(R("qobuz", "auth_mode"), "Sign-in", AUTH_MODES),
          creds ? text(R("qobuz", "email"), "E-mail") : null,
          creds ? secret(R("qobuz", "password"), "Password") : null,
        ],
        advanced: [],
      };
    },
  },
  airplay: {
    summary: () => (on("airplay") ? `On, AirPlay ${value("renderers.airplay.version")}` : "Off"),
    build() {
      return {
        basic: [
          enabledField("airplay"),
          select(R("airplay", "version"), "Protocol", [
            { value: "1", label: "AirPlay 1 (RAOP)" },
            { value: "2", label: "AirPlay 2" },
          ]),
        ],
        advanced: [],
      };
    },
  },
  dlna: {
    summary: () => (on("dlna") ? "On" : "Off"),
    build: () => ({ basic: [enabledField("dlna")], advanced: [] }),
  },
  slimproto: {
    summary: () => (on("slimproto") ? value("renderers.slimproto.server") || "On, finds the server itself" : "Off"),
    build() {
      return {
        basic: [
          enabledField("slimproto"),
          text(R("slimproto", "server"), "Server", { hint: "Host or host:port of the Lyrion / Music Assistant server. Leave empty to find it on the LAN." }),
        ],
        advanced: [
          select(R("slimproto", "dsd"), "DSD", [{ value: "off", label: "Off" }, { value: "dop", label: "DSD over PCM (DoP)" }], { advanced: true }),
          number(R("slimproto", "idle_close_seconds"), "Release the DAC after", { min: 1, max: 600, unit: "s", advanced: true }),
          toggle(R("slimproto", "debug_log"), "Verbose log", { advanced: true }),
        ],
      };
    },
  },
  googlecast: {
    summary: () => (on("googlecast") ? "On" : "Off"),
    build: () => ({
      basic: [enabledField("googlecast")],
      advanced: [],
      notes: [h("p", { class: "note" }, "Google Cast has limits because of the proprietary protocol; some apps will not cast to it.")],
    }),
  },
  bluetooth: {
    summary: () => (on("bluetooth") ? "On" : "Off"),
    build() {
      const saved = Boolean(state.config?.renderers?.bluetooth?.enabled);
      const pair = h("button", { class: "btn", type: "button", id: "bt-pair", disabled: !saved || !on("bluetooth") }, "Open pairing window (60 s)");
      pair.addEventListener("click", async () => {
        try {
          await post("/api/bluetooth/pair?timeout_sec=60");
          toast("Pairing window open for 60 seconds");
        } catch (err) {
          toast(`Could not open pairing: ${err.message}`, "error");
        }
      });
      return {
        basic: [enabledField("bluetooth"), toggle(R("bluetooth", "auto_trust"), "Trust devices after pairing"), h("div", { class: "field" }, pair)],
        advanced: [
          toggle(R("bluetooth", "enable_sbc_xq"), "SBC-XQ", { advanced: true }),
          toggle(R("bluetooth", "enable_aac"), "AAC", { advanced: true }),
          toggle(R("bluetooth", "enable_aptx"), "aptX", { advanced: true }),
          toggle(R("bluetooth", "enable_aptx_hd"), "aptX HD", { advanced: true }),
        ],
        notes: saved ? [] : [h("p", { class: "note" }, "Apply the change to turn Bluetooth on before opening a pairing window.")],
      };
    },
  },
  vban: {
    summary: () => (on("vban") ? `On, port ${value("renderers.vban.port")}` : "Off"),
    build() {
      return {
        basic: [
          enabledField("vban"),
          number(R("vban", "port"), "UDP port", { min: 1024, max: 65535 }),
          text(R("vban", "stream_name"), "Stream name", { hint: "Up to 16 characters. Empty accepts any stream name." }),
        ],
        advanced: [
          text(R("vban", "sender_ip"), "Only accept from IP", { advanced: true, hint: "Empty accepts any sender on the network." }),
          number(R("vban", "latency_ms"), "Jitter buffer", { min: 20, max: 1000, unit: "ms", advanced: true }),
        ],
      };
    },
  },
  aes67: {
    summary: () => (on("aes67") ? (value("renderers.aes67.sdp") ? "On, stream from SDP" : `On, ${value("renderers.aes67.multicast_group")}`) : "Off"),
    build() {
      const sdpMode = Boolean(String(value("renderers.aes67.sdp") || "").trim());
      const pick = h(
        "select",
        { id: "aes67-sap-pick", "aria-label": "Streams announced on the network" },
        h("option", { value: "" }, sapStreams.length ? "Pick an announced stream\u2026" : "No announced streams heard"),
        sapStreams.map((s, i) => h("option", { value: String(i) }, `${s.name} \u2014 ${s.group}:${s.port}, ${s.channels} ch`))
      );
      pick.addEventListener("change", () => {
        const s = sapStreams[Number(pick.value)];
        if (s) setValue("renderers.aes67.sdp", s.sdp);
      });
      return {
        basic: [
          enabledField("aes67"),
          h("div", { class: "field" }, h("span", { class: "field-label" }, "Announced streams"), pick),
          textarea(R("aes67", "sdp"), "Stream description (SDP)", { rows: 7, hint: "Paste the sender's SDP or pick an announced stream. When set it overrides the manual fields." }),
          toggle(R("aes67", "sub_receiver"), "Subwoofer receiver (low delay)", {
            hint: "For a subwoofer fed by a Multichannel AES67 output of another Hydra Sound box: it plays a few milliseconds after that box's own speakers. This box then plays nothing else. That box already applies its volume, so set this box's volume to 100%. For an interface with more than two outputs, turn on Multichannel here and choose the outputs there.",
          }),
          number(R("aes67", "latency_ms"), "Jitter buffer", { min: 10, max: 1000, unit: "ms", hint: "Not used by the subwoofer receiver." }),
        ],
        advanced: [
          text(R("aes67", "multicast_group"), "Multicast group", { advanced: true, disabled: sdpMode }),
          number(R("aes67", "port"), "Port", { min: 1024, max: 65535, advanced: true, disabled: sdpMode }),
          select(R("aes67", "encoding"), "Encoding", [{ value: "L16", label: "L16" }, { value: "L24", label: "L24" }], { advanced: true, disabled: sdpMode }),
          select(R("aes67", "sample_rate"), "Sample rate", [44100, 48000, 88200, 96000, 176400, 192000].map((r) => ({ value: r, label: `${r / 1000} kHz` })), { advanced: true, disabled: sdpMode }),
          number(R("aes67", "channels"), "Channels", { min: 1, max: 64, advanced: true, disabled: sdpMode }),
          number(R("aes67", "channel_offset"), "First channel of the pair", { min: 0, max: 62, advanced: true }),
          text(R("aes67", "source_ip"), "Only accept from IP", { advanced: true }),
          text(R("aes67", "interface_ip"), "Receive on NIC address", { advanced: true }),
          toggle(R("aes67", "sap_discovery"), "Listen for SAP announcements", { advanced: true }),
          toggle(R("aes67", "ptp_synced"), "Lock playout to PTP", { advanced: true, hint: "Deterministic playout used by the DBA slave. Needs PTP running (Network & sync)." }),
          number(R("aes67", "ptp_link_offset_ms"), "Play after the front speakers by (PTP link offset)", { min: 0.5, max: 50, step: 0.5, unit: "ms", advanced: true }),
        ],
      };
    },
  },
  usb_input: {
    summary: () => (on("usb_input") ? value("renderers.usb_input.device_name") || "On" : "Off"),
    build() {
      const fwd = value("renderers.usb_input.forward_aes67");
      const known = Boolean(value("renderers.usb_input.input_port"));
      return {
        basic: [lineInputControls()],
        advanced: [
          toggle(R("usb_input", "auto_detect_signal"), "Start when a signal is detected", { advanced: true }),
          number(R("usb_input", "signal_threshold_db"), "Signal threshold", { min: -100, max: -10, unit: "dB", advanced: true }),
          // A known interface says itself which jacks are digital.
          known
            ? null
            : select(R("usb_input", "input_type"), "Input type", [
                { value: "auto", label: "Detect automatically" },
                { value: "analog", label: "Analog line" },
                { value: "spdif", label: "S/PDIF digital (keeps the native rate and bits)" },
              ], { advanced: true }),
          select(R("usb_input", "bit_depth"), "Bit depth", [16, 24, 32].map((b) => ({ value: b, label: `${b}-bit` })), { advanced: true }),
          toggle(R("usb_input", "route_to_output"), "Play through this box's output", { advanced: true }),
          toggle(R("usb_input", "forward_aes67"), "Send to the network as AES67", { advanced: true }),
          text(R("usb_input", "aes67_multicast_group"), "AES67 group", { advanced: true, disabled: !fwd }),
          number(R("usb_input", "aes67_port"), "AES67 port", { min: 1024, max: 65535, advanced: true, disabled: !fwd }),
          select(R("usb_input", "aes67_encoding"), "AES67 encoding", [{ value: "L16", label: "L16" }, { value: "L24", label: "L24" }], { advanced: true, disabled: !fwd }),
          text(R("usb_input", "aes67_stream_name"), "AES67 stream name", { advanced: true, disabled: !fwd }),
          enabledField("usb_input", { advanced: true }),
        ],
        notes: [],
      };
    },
  },
};

function sourceBlock(id) {
  const def = SOURCES[id].build();
  return block({ id: `src-${id}`, title: SOURCE_NAMES[id], summary: SOURCES[id].summary(), basic: def.basic.filter(Boolean), advanced: def.advanced.filter(Boolean), notes: def.notes || [], sections: [`renderers.${id}`], skip: CONDITIONAL[id] || [] });
}

function globalBlock() {
  const netName = value("network.hostname") || "hydrasound";
  return block({
    id: "src-global",
    title: "Network name and lock policy",
    summary: netName,
    basic: [
      h(
        "div",
        { class: "field" },
        h("span", { class: "field-label" }, "Network name"),
        h(
          "p",
          { class: "small", style: "margin:4px 0" },
          h("strong", {}, netName),
          " \u2014 ",
          h("a", { href: "#/configure/network" }, "Change in Network & DBA")
        ),
        h("p", { class: "muted small", style: "margin:0" }, "Single name shared by .local / SSH, AirPlay, Spotify, DLNA, Cast, Bluetooth, and Cluster Manager.")
      ),
      select("@renderers.lock_mode", "When two sources play", LOCK_MODES, { hint: "Decides who gets the output when a second source starts." }),
    ],
    advanced: [number("@renderers.pause_timeout_seconds", "Paused source keeps the output for", { min: 5, max: 3600, unit: "s", advanced: true, hint: "Only used by the first policy." })],
    sections: ["renderers"],
  });
}

export function mount(el) {
  const shown = new Set(); // sources stay listed once enabled, even if switched off again while editing
  const body = h("div", { class: "blocks", id: "sources-blocks" });
  const addHost = h("div", { class: "addsource" });
  clear(el, h("h2", {}, "Sources"), h("p", { class: "muted" }, "What can play on this box. Changes apply when you press Apply; only the sources you change restart."), body, addHost);

  const listed = () => SOURCE_ORDER.filter((id) => featureAvailable(id) && SOURCES[id]);

  function buildBlocks(target = body) {
    const ids = listed();
    for (const id of ids) if (on(id)) shown.add(id);
    const visible = ids.filter((id) => shown.has(id));
    clear(target, globalBlock(), visible.length ? visible.map(sourceBlock) : h("p", { class: "note" }, "No sources are turned on. Use \u201c+ Add source\u201d."));
  }

  function buildAdd(target = addHost) {
    const addable = listed().filter((id) => !shown.has(id));
    const sel = h(
      "select",
      { id: "add-source-select", "aria-label": "Source to add" },
      h("option", { value: "" }, "+ Add source\u2026"),
      addable.map((id) => h("option", { value: id }, SOURCE_NAMES[id]))
    );
    sel.addEventListener("change", () => {
      if (!sel.value) return;
      shown.add(sel.value);
      setValue(`renderers.${sel.value}.enabled`, true);
    });
    clear(target, addable.length ? sel : h("span", { class: "muted small" }, "Every available source is listed above."));
  }

  const refresh = () => {
    rerender(body, buildBlocks);
    rerender(addHost, buildAdd);
  };
  buildBlocks();
  buildAdd();
  pollLineInput();
  const usbTimer = setInterval(pollLineInput, 4000);
  const poll = async () => {
    if (!on("aes67")) return;
    let next = [];
    try {
      next = (await get("/api/aes67/streams")).streams || [];
    } catch {
      next = [];
    }
    if (JSON.stringify(next) === JSON.stringify(sapStreams)) return;
    sapStreams = next;
    // Do not rebuild while the user is typing in the list.
    if (!body.contains(document.activeElement) || document.activeElement.tagName === "BODY") refresh();
  };
  poll();
  const timer = setInterval(poll, 5000);
  const off = subscribe((kind) => {
    if (kind === "pending" || kind === "config") refresh();
  });
  return () => {
    clearInterval(timer);
    clearInterval(usbTimer);
    off();
  };
}
