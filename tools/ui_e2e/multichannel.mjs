// Multichannel (2 in / 4 out) UI: hidden behind one switch, then device, buses, routing grid and
// clock through the Apply bar. Runs against a live backend (scratch config). Usage: node multichannel.mjs <base-url>
import { chromium } from "playwright-core";

const BASE = process.argv[2] || "http://localhost:8765";
const b = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const p = await (await b.newContext({ viewport: { width: 1300, height: 1000 } })).newPage();
const errs = [];
p.on("pageerror", (e) => errs.push(e.message));
p.on("dialog", (d) => d.accept());
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
const DEV = "hw:CARD=DigifaceUSB,DEV=0";
await p.route("**/api/audio/devices", async (r) => {
  const res = await r.fetch();
  let j = await res.json();
  const list = Array.isArray(j) ? j : j.devices || [];
  list.push({ id: DEV, name: "Digiface USB", description: "RME Digiface USB (class compliant)" });
  r.fulfill({ response: res, json: Array.isArray(j) ? list : { ...j, devices: list } });
});
const cfg = async () => (await (await p.request.get(`${BASE}/api/v2/config`)).json());

await p.goto(`${BASE}/v2/#/configure/output`);
await p.waitForSelector("#block-multichannel");
expect(!(await p.$("#mc-matrix")) && /Off: one input plays to one output/.test(await p.textContent("#block-multichannel")), "off by default: only the switch is shown");
await p.click("#block-multichannel .switch");
await p.waitForSelector("#mc-matrix");
expect(/Multichannel routing/.test(await p.textContent("#applybar")), "enabling is a pending change in the Apply bar");
await p.selectOption("#mc-device", DEV);
for (let i = 0; i < 3; i++) await p.click("#mc-add-bus");
expect((await p.$$(".mcbus")).length === 4, "four buses after adding three");
expect(Boolean(await p.$("#mc-add-bus")), "add button still offered below six buses");
// bus4 -> remote node over AES67
await p.selectOption('select[data-bus-transport="bus4"]', "aes67");
await p.waitForSelector('[data-bus="bus4"] input[aria-label$="multicast group"]');
await p.fill('[data-bus="bus4"] input[aria-label$="multicast group"]', "239.69.30.4");
await p.press('[data-bus="bus4"] input[aria-label$="multicast group"]', "Tab");
// AES67 needs a fixed clock: the check must say so
await p.waitForFunction(() => /fixed rate/.test(document.querySelector("#mc-problems")?.textContent || ""), null, { timeout: 8000 }).catch(() => {});
expect(/fixed rate/.test(await p.textContent("#mc-problems")), "live check: AES67 bus needs a fixed clock");
await p.selectOption("#mc-clock", "input_a");
await p.waitForSelector("#mc-rate-a");
await p.selectOption("#mc-rate-a", "48000");
// routing: A -> bus1, bus2, bus4; B -> bus3 only
await p.check('[data-route="input_a:bus2"]');
await p.check('[data-route="input_a:bus4"]');
await p.uncheck('[data-route="input_b:bus1"]');
await p.check('[data-route="input_b:bus3"]');
await p.waitForFunction(() => document.querySelector("#mc-problems") && !document.querySelector("#mc-problems li") && /12 output channels|10 output channels/.test(document.querySelector("#mc-layout").textContent), null, { timeout: 8000 }).catch(() => {});
expect(/10 output channels at 48 kHz/.test(await p.textContent("#mc-layout")), `layout line: ${await p.textContent("#mc-layout")}`);
await p.screenshot({ path: "/tmp/mc.png", fullPage: true });
await p.click("#apply-btn");
await p.waitForFunction(() => document.querySelector("#applybar").hidden, null, { timeout: 15000 }).catch(() => {});
const c = await cfg();
expect(c.multichannel.enabled === true && c.multichannel.device_id === DEV && c.multichannel.clock_source === "input_a" && c.multichannel.input_a_rate === 48000, "settings saved");
expect(JSON.stringify(c.multichannel.matrix) === JSON.stringify({ input_a: ["bus1", "bus2", "bus4"], input_b: ["bus3"] }), `matrix saved: ${JSON.stringify(c.multichannel.matrix)}`);
expect(c.outputs.length === 4 && c.outputs[3].transport === "aes67" && c.outputs[3].aes67_multicast_group === "239.69.30.4", "buses saved");
expect(c.outputs[1].channel_offset === 2 && c.outputs[2].channel_offset === 4, "new buses got free channel pairs");
// signal flow shows the buses
await p.goto(`${BASE}/v2/#/listen/flow`);
await p.waitForSelector(".flowrow");
expect(/Outputs\s*4 output buses/.test(await p.textContent(".flowrow")), "signal flow: Outputs node lists the buses");
// switch it off again: back to 1 in / 1 out, buses kept
await p.goto(`${BASE}/v2/#/configure/output`);
await p.waitForSelector("#mc-matrix");
await p.click("#block-multichannel .switch");
await p.waitForFunction(() => !document.querySelector("#mc-matrix"));
await p.click("#apply-btn");
await p.waitForFunction(() => document.querySelector("#applybar").hidden, null, { timeout: 15000 }).catch(() => {});
const c2 = await cfg();
expect(c2.multichannel.enabled === false && c2.outputs.length === 4, "off again, buses kept for next time");
expect(!errs.length, `page errors: ${errs.join(" | ")}`);
await b.close();
if (bad.length) {
  console.error(`MULTICHANNEL FAILED:\n- ${bad.join("\n- ")}`);
  process.exit(1);
}
console.log("multichannel ok");
