// Shared state for the v2 UI. Views subscribe to the kinds of change they care about:
//   "manifest" | "config" | "pending" | "status" | "ws"
// "status" fires once a second, so views must update in place on it, never re-render forms.

import { getConfig } from "./api.js";

export const state = {
  manifest: null,
  config: null, // GET /api/v2/config
  status: null, // latest /ws/status frame
  wsUp: false,
  pending: new Map(), // path -> {value, base}
};

const subs = new Set();

export function subscribe(fn) {
  subs.add(fn);
  return () => subs.delete(fn);
}

export function emit(kind) {
  for (const fn of [...subs]) {
    try {
      fn(kind);
    } catch (err) {
      console.error("subscriber failed", err);
    }
  }
}

export async function refreshConfig() {
  state.config = await getConfig();
  emit("config");
}

export function setStatus(frame) {
  state.status = frame;
  emit("status");
}

export function setWsUp(up) {
  state.wsUp = up;
  emit("ws");
}

export function feature(id) {
  return (state.manifest?.features || []).find((f) => f.id === id) || null;
}

export function featureAvailable(id) {
  return Boolean(feature(id)?.available);
}

export const bus = () => state.config?.outputs?.[0] || null;
