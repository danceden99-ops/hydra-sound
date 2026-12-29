// Audio Path Check card: bit-perfect box for real, then a result with every grade and another unit (made-up answers).
// Usage: node confidence.mjs <base-url> [screenshot.png]
import { chromium } from "playwright-core";

const BASE = process.argv[2] || "http://localhost:8765";
const b = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const p = await (await b.newContext({ viewport: { width: 1200, height: 1500 } })).newPage();
const errs = [];
p.on("pageerror", (e) => errs.push(e.message));
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };

await p.goto(`${BASE}/v2/#/maintain/confidence`);
await p.waitForSelector("#start-dsp", { timeout: 15000 });
expect((await p.locator("#dsp-unit").count()) === 0, "no unit to choose when there is only this one");
await p.click("#start-dsp");
await p.waitForSelector("#confidence-checks", { timeout: 20000 });
expect(/Bit-perfect/.test(await p.innerText("#block-confidence-result")), "a fresh box is bit-perfect");
expect(/Pass/.test(await p.innerText("#block-confidence-result header")), "graded Pass");

const checks = [
  { id: "why", name: "DSP in use", grade: "pass", text: "Because of: Multichannel, software volume" },
  { id: "tweeter", name: "Tweeter safety at 44.1 kHz", grade: "fail", text: "Bass up to 100 Hz is 14 dB down (Tweeters left). That is little protection: use a steeper or higher high-pass" },
  { id: "delay", name: "Delays at 44.1 kHz", grade: "warn", text: "SVS left plays 0.05 ms too late" },
];
const state = { test: "dsp", follower: "hydrasound-odroid", seconds: 0, message: "Clipping", progress: 0.6, running: true, elapsed: 0, result: null, lines: ["10:00:00  Clipping"], leader: false, followers: [], units: [{ name: "hydrasound-odroid", ip: "10.0.0.9" }], durations: [30, 300, 3600], adat: null };
const posts = [];
await p.route("**/api/confidence", (r) => r.fulfill({ json: state }));
await p.route("**/api/confidence/start", (r) => { posts.push(r.request().postDataJSON()); r.fulfill({ json: state }); });
await p.waitForSelector("#block-confidence-status progress", { timeout: 8000 });
expect((await p.getAttribute("#block-confidence-status progress", "value")) === "0.6", "progress of the check");
expect(!/undefined|NaN/.test(await p.innerText("#confidence-root")), "no undefined while running");
Object.assign(state, { running: false, result: { ok: false, grade: "fail", summary: checks[1].text, checks, test: "dsp", follower: "hydrasound-odroid", seconds: 0, when: "2026-12-29T10:00:00-05:00" } });
await p.waitForSelector("#confidence-checks", { timeout: 8000 });
expect((await p.locator("#confidence-checks tr").count()) === 3, "one line per check");
expect((await p.locator("#confidence-checks .badge.bad").count()) === 1 && (await p.locator("#confidence-checks .badge.warn").count()) === 1, "Fail and Warning marked");
expect(!/undefined|NaN/.test(await p.innerText("#confidence-root")), "no undefined in the result");
await p.selectOption("#dsp-unit", "10.0.0.9");
await p.click("#start-dsp");
await p.waitForTimeout(300);
expect(posts.length === 1 && posts[0].test === "dsp" && posts[0].address === "10.0.0.9", `the other unit is asked: ${JSON.stringify(posts)}`);
if (process.argv[3]) await p.screenshot({ path: process.argv[3] });
await b.close();
if (errs.length) bad.push(`page errors: ${errs.join("; ")}`);
if (bad.length) { console.error("confidence: FAIL\n - " + bad.join("\n - ")); process.exit(1); }
console.log("confidence: ok");
