// Active crossover + tweeter protection in the v2 UI, against a live backend (scratch config).
// Usage: node crossover.mjs <base-url>
import { chromium } from "playwright-core";

const BASE = process.argv[2] || "http://localhost:8765";
const b = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const p = await (await b.newContext({ viewport: { width: 1300, height: 1100 } })).newPage();
const errs = [];
p.on("pageerror", (e) => errs.push(e.message));
p.on("dialog", (d) => d.accept());
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
const api = async (method, path, data) => (await p.request.fetch(`${BASE}${path}`, { method, data })).json();
const cfg = () => api("GET", "/api/v2/config");
const applied = () => p.waitForFunction(() => document.querySelector("#applybar").hidden, null, { timeout: 15000 }).catch(() => {});

// Start from multichannel on with two local buses (tweeters 1-2, woofers 3-4), A -> both.
await api("PUT", "/api/v2/multichannel", {
  multichannel: { enabled: true, device_id: "hw:CARD=DigifaceUSB,DEV=0", matrix: { input_a: ["bus1", "bus2"], input_b: ["bus1", "bus2"] } },
  buses: [{ id: "bus1", name: "Tweeters" }, { id: "bus2", name: "Woofers", channel_offset: 2 }],
});
await p.goto(`${BASE}/v2/#/configure/output`);
await p.waitForSelector('select[data-bus-role="bus1"]');

// Mark bus1 as tweeter: it is muted at once and protection explains why.
await p.selectOption('select[data-bus-role="bus1"]', "tweeter");
await p.waitForSelector("#xo-safety-bus1");
expect(await p.isChecked('input[data-bus-muted="bus1"]'), "tweeter bus is muted when it joins the crossover");
expect(/Tweeter protection: this bus is muted .* no high-pass filter/.test(await p.textContent("#xo-safety-bus1")), "bus card explains the tweeter protection");
await p.selectOption('select[data-bus-role="bus2"]', "woofer");
await p.waitForFunction(() => /will be muted by crossover protection/.test(document.querySelector("#mc-xo-safety")?.textContent || ""), null, { timeout: 8000 }).catch(() => {});
expect(/Tweeters \(tweeter\) will be muted/.test(await p.textContent("#mc-problems")), "live check lists the protected buses");
await p.click("#apply-btn");
await applied();
await p.waitForSelector("#xo-safety-strip:not([hidden])", { timeout: 10000 }).catch(() => {});
expect(/Tweeter protection: .*Tweeters \(tweeter\) is muted — no high-pass filter/.test(await p.textContent("#xo-safety-strip")), "banner on every page while protection is engaged");
let c = await cfg();
expect(c.outputs[0].muted && c.outputs[1].muted, "both crossover buses saved muted");
let st = await api("GET", "/api/status");
expect(st.crossover_safety.map((s) => s.bus_id).join() === "bus1,bus2", `status lists protected buses: ${JSON.stringify(st.crossover_safety)}`);
let yml = await (await p.request.get(`${BASE}/api/v2/multichannel/camilladsp.yml?input=input_a`)).text();
expect(!/dest: [0-3]\b/.test(yml), "no bus is fed while both are protected");

// Test signals page warns about the crossover routing while protection holds.
await p.goto(`${BASE}/v2/#/calibrate/test-signals`);
await p.waitForSelector("#ts-xo-table", { timeout: 10000 }).catch(() => {});
expect(/Speaker crossover loaded/.test(await p.textContent("#ts-xo-routing")), "test signals: crossover routing warning shown");
expect((await p.getAttribute('#ts-xo-table tr[data-bus="bus1"]', "data-state")) === "protected", "test signals: tweeter shown as muted by protection");
await p.goto(`${BASE}/v2/#/configure/output`);
await p.waitForSelector('select[data-bus-role="bus1"]');
// Too-low high-pass still counts as missing.
await p.check('input[data-xo-enabled="bus1:xo_highpass"]');
await p.waitForSelector('input[data-xo-freq="bus1:xo_highpass"]');
await p.fill('input[data-xo-freq="bus1:xo_highpass"]', "300");
await p.press('input[data-xo-freq="bus1:xo_highpass"]', "Tab");
await p.waitForFunction(() => /below 500 Hz/.test(document.querySelector("#xo-safety-bus1")?.textContent || ""), null, { timeout: 5000 }).catch(() => {});
expect(/below 500 Hz/.test(await p.textContent("#xo-safety-bus1")), "high-pass below 500 Hz is refused");
// Proper LR4 at 2.2 kHz on both; Linkwitz-Riley offers even orders only.
await p.fill('input[data-xo-freq="bus1:xo_highpass"]', "2200");
await p.press('input[data-xo-freq="bus1:xo_highpass"]', "Tab");
const lrOrders = await p.$$eval('select[data-xo-order="bus1:xo_highpass"] option', (o) => o.map((x) => x.value).join());
expect(lrOrders === "2,4,6,8", `LR orders: ${lrOrders}`);
await p.check('input[data-xo-enabled="bus2:xo_lowpass"]');
await p.waitForSelector('input[data-xo-freq="bus2:xo_lowpass"]');
await p.fill('input[data-xo-freq="bus2:xo_lowpass"]', "2200");
await p.press('input[data-xo-freq="bus2:xo_lowpass"]', "Tab");
await p.waitForFunction(() => /still muted/.test(document.querySelector("#xo-safety-bus1")?.textContent || ""), null, { timeout: 5000 }).catch(() => {});
expect(/Filter set\. The bus is still muted/.test(await p.textContent("#xo-safety-bus1")), "filter set but still muted until the user unmutes");
await p.uncheck('input[data-bus-muted="bus1"]');
await p.uncheck('input[data-bus-muted="bus2"]');
await p.click("#apply-btn");
await applied();
await p.waitForSelector("#xo-safety-strip[hidden]", { state: "attached", timeout: 10000 }).catch(() => {});
expect(await p.$eval("#xo-safety-strip", (e) => e.hidden), "banner gone once the filters are set");
c = await cfg();
expect(!c.outputs[0].muted && c.outputs[0].xo_highpass.enabled && c.outputs[0].xo_highpass.freq === 2200 && c.outputs[0].xo_highpass.order === 4, "tweeter saved unmuted with LR4 2.2 kHz high-pass");
yml = await (await p.request.get(`${BASE}/api/v2/multichannel/camilladsp.yml?input=input_a`)).text();
expect(/bus1_xo_hp:[\s\S]*LinkwitzRileyHighpass[\s\S]*bus2_xo_lp:[\s\S]*LinkwitzRileyLowpass/.test(yml), "crossover filters in the generated config");
await p.screenshot({ path: "/tmp/xo.png", fullPage: true });

await p.goto(`${BASE}/v2/#/calibrate/test-signals`);
await p.waitForSelector('#ts-xo-table tr[data-bus="bus1"][data-state="plays"]', { timeout: 10000 }).catch(() => {});
expect(/high-pass LR4 2200 Hz/.test(await p.textContent('#ts-xo-table tr[data-bus="bus1"]')) && (await p.getAttribute('#ts-xo-table tr[data-bus="bus2"]', "data-state")) === "plays", "test signals: routing lists the filters once set");
await p.goto(`${BASE}/v2/#/configure/output`);
await p.waitForSelector("#mc-matrix");
// Multichannel cannot be switched off while crossover buses exist.
await p.click("#block-multichannel .switch");
await p.click("#apply-btn");
await p.waitForTimeout(1500);
c = await cfg();
expect(c.multichannel.enabled === true, "refused: multichannel stays on with crossover buses");
expect(/remove their crossover roles/.test(await p.textContent("body")), "the refusal says why");
expect(!errs.length, `page errors: ${errs.join(" | ")}`);
await b.close();
if (bad.length) {
  console.error(`CROSSOVER FAILED:\n- ${bad.join("\n- ")}`);
  process.exit(1);
}
console.log("crossover ok");
