// Subwoofer Tuning page from Start to Resume music, against sub_tuning_server.py.
// Usage: node sub-tuning.mjs <base-url> [folder for screenshots]
import { chromium } from "playwright-core";

const [, , BASE = "http://localhost:8792", SHOTS = ""] = process.argv;
const b = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const p = await (await b.newContext({ viewport: { width: 1200, height: 1000 } })).newPage();
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
p.on("pageerror", (e) => bad.push(`pageerror: ${e.message}`));
p.on("dialog", (d) => d.accept());
const shot = async (name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true }); };
const stage = (want, ms = 60000) => p.waitForFunction((w) => fetch("/api/measure").then((r) => r.json()).then((v) => v.stage === w), want, { timeout: ms, polling: 300 });
const CAL = ["*1000Hz\t-40.4", "", "20\t0.8", "25\t0.5", "40\t0.1", "100\t0.0", "1000\t0.0", "20000\t2.0"].join("\n");

await p.goto(`${BASE}/v2/#/calibrate/sub-tuning`);
await p.waitForSelector("#st-start");
expect(await p.isHidden("#st-bar"), "no STOP bar before anything runs");
await p.setInputFiles("#st-cal-file", { name: "2832.txt", mimeType: "text/plain", buffer: Buffer.from(CAL) });
await p.waitForFunction(() => /2832\.txt/.test(document.querySelector("#st-mic").textContent));
expect(await p.isDisabled("#st-start"), "Start waits until the outputs were heard");
await p.check("#st-heard");
await p.waitForSelector("#st-start:not([disabled])");
await shot("1-start");
await p.click("#st-start");
await stage("ready");
expect(await p.isVisible("#st-stop"), "STOP is there while the session is open");
await p.click("#st-noise-on");
await stage("noise");
await p.click("#st-louder");
await p.waitForSelector("#st-advice");
for (let i = 0; i < 11 && !(await p.isDisabled("#st-louder")); i++) { await p.click("#st-louder"); await p.waitForTimeout(500); }
await p.waitForTimeout(1500);
await shot("2-noise");
await p.keyboard.press("Escape");
await stage("stopped");
await p.waitForSelector("#st-error-text");
expect(/Stopped by you/.test(await p.textContent("#st-error-text")), "Esc is STOP");
expect(await p.isEnabled("#st-stop"), "STOP works in every stage");
expect((await p.request.post(`${BASE}/api/remote/profile_home_theater`)).status() === 409, "a remote cannot start the music now");
await shot("3-stopped");
await p.click("#st-start");
await stage("ready");
await p.waitForSelector("#st-match-all:not([disabled])");
await p.click("#st-match-all");
await p.waitForTimeout(700);
await stage("ready", 120000);
await p.waitForSelector("#st-levels");
expect((await p.$$("#st-levels tbody tr")).length === 5, "the levels of all five subs are compared");
await shot("3b-levels");
await p.waitForSelector("#st-sweep:not([disabled])");
await p.click("#st-sweep");
await p.waitForSelector("#st-progress");
await p.waitForTimeout(6000);
await shot("4-sweeping");
await stage("ready", 180000);
await p.waitForSelector("#st-quality");
expect((await p.$$("#st-quality tbody tr")).length === 5, "all five subs are listed");
await p.click("#st-optimize");
await p.waitForSelector("#st-settings", { timeout: 60000 });
expect(!(await p.$('#st-settings [data-output="bus2"]')), "the SVS pair is never moved");
await p.click("#st-apply");
await p.waitForSelector("#st-check:not([disabled])");
await p.click("#st-check");
await p.waitForSelector("#st-check-result", { timeout: 60000 });
await stage("ready");
await p.waitForTimeout(800);
await shot("5-result");
expect(/Bass level/.test(await p.textContent("#st-result")), "the change of the bass level is shown");
await p.click("#st-undo");
await p.waitForSelector("#st-undo", { state: "detached" }).catch(() => bad.push("undo leaves nothing to undo"));
await p.click("#st-end");
await stage("idle");
await p.waitForFunction(() => document.querySelector("#st-bar").hidden);
await p.setViewportSize({ width: 390, height: 844 });
await p.waitForTimeout(500);
expect(await p.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "fits a phone");
await shot("6-phone");
await p.goto(`${BASE}/v2/#/calibrate/plan`);
await p.waitForSelector('a.btn[href="#/calibrate/sub-tuning"]', { timeout: 8000 }).catch(() => bad.push("the plan links to the page"));

await b.close();
if (bad.length) {
  console.error(`sub-tuning FAILED:\n- ${bad.join("\n- ")}`);
  process.exit(1);
}
console.log("sub-tuning ok");
