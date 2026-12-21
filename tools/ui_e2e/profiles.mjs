// DSP profiles UI (v6.6.0): turn profiles on, map S/PDIF to Home Theater, set its latency, save,
// switch from the Listen page selector. Runs against a live backend (scratch config).
// Usage: node profiles.mjs <base-url>
import { chromium } from "playwright-core";

const BASE = process.argv[2] || "http://localhost:8765";
const b = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const p = await (await b.newContext({ viewport: { width: 1300, height: 1000 } })).newPage();
const errs = [];
p.on("pageerror", (e) => errs.push(e.message));
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
const api = async (path) => (await (await p.request.get(`${BASE}${path}`)).json());

await p.goto(`${BASE}/v2/#/configure/output`);
await p.waitForSelector("#block-profiles");
expect(/Off/.test(await p.textContent("#block-profiles header")), "profiles off by default");
await p.click("#block-profiles .switch");
await p.waitForSelector("#prof-in-spdif");
await p.selectOption("#prof-in-analog", "music");
await p.selectOption('select[aria-label="Latency of Home Theater"]', "lowest");
await p.click("#prof-save");
await p.waitForFunction(() => { const b = document.querySelector("#prof-save"); return b && b.disabled && !/Saving/.test(b.textContent); }, null, { timeout: 8000 }).catch(() => {});
let s = {};
for (let i = 0; i < 40; i++) {
  s = (await api("/api/v2/profiles")).settings;
  if (s.enabled && s.input_map.analog === "music") break;
  await p.waitForTimeout(200);
}
expect(s.enabled === true && s.input_map.analog === "music" && s.input_map.spdif === "home_theater", `saved map: ${JSON.stringify(s.input_map)}`);
expect(s.profiles.find((x) => x.id === "home_theater").latency_mode === "lowest", "saved latency");

await p.goto(`${BASE}/v2/#/listen/now-playing`);
await p.waitForSelector("#profile-quick");
await p.waitForFunction(() => !document.querySelector("#profile-quick").closest("label").hidden, null, { timeout: 8000 }).catch(() => {});
expect(!(await p.$eval("#profile-quick", (e) => e.closest("label").hidden)), "Listen selector shown when profiles are on");
await p.selectOption("#profile-quick", "home_theater");
await p.waitForTimeout(1500);
const st = await api("/api/status");
expect(st.dsp_profile.active_id === "home_theater" && st.dsp_profile.latency_mode === "lowest", `switched: ${JSON.stringify(st.dsp_profile)}`);
const cfg = await api("/api/v2/config");
expect(cfg.outputs[0].device.latency_mode === "lowest", "live latency follows the profile");

if (errs.length) bad.push(`page errors: ${errs.join(" | ")}`);
await b.close();
if (bad.length) {
  console.log("PROFILES FAILED:\n- " + bad.join("\n- "));
  process.exit(1);
}
console.log("profiles ok");
