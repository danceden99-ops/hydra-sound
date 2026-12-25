// v7.3 UI: speaker EQ and mono on the single output (multichannel off), the low-cut mute, and a
// profile's fixed volume. Runs against a live backend (scratch config). Usage: node speaker.mjs <base-url>
import { chromium } from "playwright-core";

const BASE = process.argv[2] || "http://localhost:8765";
const b = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const p = await (await b.newContext({ viewport: { width: 1300, height: 1000 } })).newPage();
const errs = [];
p.on("pageerror", (e) => errs.push(e.message));
p.on("dialog", (d) => d.accept());
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
const api = async (path) => (await (await p.request.get(`${BASE}${path}`)).json());
const set = async (selector, value) => { await p.fill(selector, value); await p.press(selector, "Tab"); };
const apply = async () => {
  await p.click("#apply-btn");
  await p.waitForFunction(() => document.querySelector("#applybar").hidden, null, { timeout: 15000 }).catch(() => {});
};

// The earlier scripts leave a crossover and profiles behind: start from one plain output.
const profiles = (await api("/api/v2/profiles")).settings;
await p.request.put(`${BASE}/api/v2/profiles`, { data: { ...profiles, enabled: false } });
const reset = await p.request.put(`${BASE}/api/v2/multichannel`, {
  data: { multichannel: { enabled: false, matrix: { input_a: ["bus1"], input_b: ["bus1"] } }, buses: [{ id: "bus1", name: "Main", crossover_role: "none" }] },
});
expect(reset.ok(), `reset to one plain output: ${reset.status()}`);

await p.goto(`${BASE}/v2/#/configure/output`);
await p.waitForSelector('[data-speaker="bus1"]');
await p.check('[data-bus-mono="bus1"]');
await p.check('[data-bus-speaker="bus1"]');
await p.check('[data-bus-needs-cut="bus1"]');
await p.waitForSelector("#spk-safety-bus1");
expect(/muted/.test(await p.textContent("#spk-safety-bus1")), "warns that the output would be muted");
await apply();
let c = await api("/api/v2/config");
expect(c.outputs[0].mono === true && c.outputs[0].speaker_eq.require_low_cut === true, "speaker settings saved with multichannel off");
const st = await api("/api/status");
expect(st.crossover_safety.length === 1 && st.crossover_safety[0].kind === "low_cut", "server mutes the output");
await p.waitForFunction(() => /Speaker protection/.test(document.body.textContent), null, { timeout: 8000 }).catch(() => {});
expect(/Speaker protection/.test(await p.textContent("body")), "banner shown");

await p.check('[data-spk-cut="bus1"]');
await p.click('[data-spk-add="bus1"]');
await p.waitForSelector('[data-spk-band="bus1:0"]');
await set('input[aria-label$="filter 1 frequency"]', "18");
await set('input[aria-label$="filter 1 gain"]', "6.5");
await set('input[aria-label$="filter 1 Q"]', "1.3");
await set('input[aria-label$="right speaker delay"]', "1.65");
expect(!(await p.$("#spk-safety-bus1")), "warning gone with the low cut on");
await apply();
c = await api("/api/v2/config");
const eq = c.outputs[0].speaker_eq;
expect(eq.enabled && eq.low_cut.enabled && eq.low_cut.freq === 15 && eq.low_cut.order === 3, `low cut saved: ${JSON.stringify(eq.low_cut)}`);
expect(eq.bands.length === 1 && eq.bands[0].gain === 6.5 && eq.bands[0].freq === 18 && eq.right_delay_ms === 1.65, `bands saved: ${JSON.stringify(eq)}`);
expect((await api("/api/status")).crossover_safety.length === 0, "no longer muted");
await p.screenshot({ path: "/tmp/speaker.png", fullPage: true });

await p.waitForSelector("#block-profiles");
if (!(await p.$("#prof-in-spdif"))) await p.click("#block-profiles .switch");
await p.waitForSelector('input[aria-label="Fixed volume in Home Theater"]');
await set('input[aria-label="Fixed volume in Home Theater"]', "80");
await p.screenshot({ path: "/tmp/profiles.png", fullPage: true });
await p.click("#prof-save");
let s = {};
for (let i = 0; i < 40; i++) {
  s = (await api("/api/v2/profiles")).settings;
  if (s.profiles.find((x) => x.id === "home_theater").fixed_volume === 80) break;
  await p.waitForTimeout(200);
}
expect(s.profiles.find((x) => x.id === "home_theater").fixed_volume === 80, "fixed volume saved");

expect(!errs.length, `page errors: ${errs.join(" | ")}`);
await b.close();
if (bad.length) {
  console.error(`SPEAKER FAILED:\n- ${bad.join("\n- ")}`);
  process.exit(1);
}
console.log("speaker ok");
