// Pending changes: edits are held here until the Apply bar applies them.
// Paths are config paths ("outputs.bus1.volume.mode"); the bar groups them by section and
// sends one request per section through the existing endpoints (see apply.js).

import { emit, state, bus } from "./store.js";

export const BUS_PREFIX = "outputs.bus1.";

function lookup(path) {
  if (!path.startsWith(BUS_PREFIX)) return undefined;
  let obj = bus();
  for (const part of path.slice(BUS_PREFIX.length).split(".")) {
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
