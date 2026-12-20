// Cached lookups of the ALSA devices and their capabilities.

import { get } from "./api.js";

let devices = null;
let devicesPromise = null;
const caps = new Map();

export function loadDevices() {
  if (devices) return Promise.resolve(devices);
  devicesPromise ||= get("/api/audio/devices")
    .then((d) => (devices = Array.isArray(d) ? d : []))
    .catch(() => (devices = []));
  return devicesPromise;
}

export const cachedDevices = () => devices;

export function loadCaps(deviceId) {
  if (!deviceId) return Promise.resolve(null);
  if (!caps.has(deviceId)) {
    caps.set(deviceId, get(`/api/audio/capabilities?device_id=${encodeURIComponent(deviceId)}`).catch(() => null));
  }
  return caps.get(deviceId);
}

export function resetAudioInfo() {
  devices = null;
  devicesPromise = null;
  caps.clear();
}
