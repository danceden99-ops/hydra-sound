export function rateLabel(hz) {
  if (!hz) return "";
  const k = hz / 1000;
  return `${Number.isInteger(k) ? k : k.toFixed(1)} kHz`;
}

/** "FLAC 96 kHz / 24-bit" style summary from a status.stream half ("incoming" | "outgoing"). */
export function formatLine(stream, which) {
  if (!stream) return "";
  const fmt = stream[`${which}_format`];
  const rate = stream[`${which}_rate`];
  const bits = stream[`${which}_bit_depth`];
  const parts = [];
  if (fmt) parts.push(fmt);
  if (rate) parts.push(rateLabel(rate));
  if (bits) parts.push(`${bits}-bit`);
  return parts.join(" \u00b7 ");
}

export const SOURCE_NAMES = {
  spotify: "Spotify Connect",
  qobuz: "Qobuz Connect",
  airplay: "AirPlay",
  dlna: "DLNA / UPnP",
  slimproto: "Slimproto",
  googlecast: "Google Cast",
  bluetooth: "Bluetooth",
  vban: "VBAN",
  aes67: "AES67",
  usb_input: "USB input",
  line_input: "Line / S/PDIF",
};

export const sourceName = (id) => SOURCE_NAMES[id] || id || "";

// These change or compress the sound before it reaches Hydra's output, whatever Hydra does.
const NOT_BIT_PERFECT = new Set(["spotify", "bluetooth", "airplay", "googlecast"]);
export const canBeBitPerfect = (source) => !NOT_BIT_PERFECT.has(source);
