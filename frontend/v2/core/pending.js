// Pending changes: edits are held here until the Apply bar applies them.
// Paths are config paths ("outputs.bus1.volume.mode"); the bar groups them by section and
// sends one request per section through the existing endpoints (see apply.js).

import { emit, state, bus } from "./store.js";

export const BUS_PREFIX = "outputs.bus1.";

// A path is either a Bus 1 path ("outputs.bus1.volume.mode") or a path from the config root
// ("renderers.spotify.enabled", "ptp.interface", "system.node_role").
function lookup(path) {
  const onBus = path.startsWith(BUS_PREFIX);
  let obj = onBus ? bus() : state.config;
  for (const part of (onBus ? path.slice(BUS_PREFIX.length) : path).split(".")) {
    if (obj === undefined || obj === null) return undefined;
    obj = obj[part];
  }
  return obj;
}

export const savedValue = (path) => lookup(path);
export const value = (path) => (state.pending.has(path) ? state.pending.get(path).value : lookup(path));
export const isPending = (path) => state.pending.has(path);

export function setValue(path, next) {
  const base = lookup(path);
  if (next === base) state.pending.delete(path);
  else state.pending.set(path, { value: next, base });
  emit("pending");
}

export function setMany(entries) {
  for (const [path, next] of Object.entries(entries)) {
    const base = lookup(path);
    if (next === base) state.pending.delete(path);
    else state.pending.set(path, { value: next, base });
  }
  emit("pending");
}

export function clearPending(predicate = () => true) {
  for (const path of [...state.pending.keys()]) if (predicate(path)) state.pending.delete(path);
  emit("pending");
}

export const hasPending = () => state.pending.size > 0;
