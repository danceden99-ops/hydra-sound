// Audio Path Check card: bit-perfect box for real, then a result with every grade and another unit (made-up answers).
// Then the 16i16 loop tests: choice, cables, the warning about muted outputs, cable steps.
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

await p.waitForSelector("#block-output-check");
expect(!/undefined|NaN|Unsafe/.test(await p.innerText("#block-output-check")), "a fresh box has nothing unsafe");

const checks = [
  { id: "why", name: "DSP in use", grade: "pass", text: "Because of: Multichannel, software volume" },
  { id: "tweeter", name: "Tweeter safety at 44.1 kHz", grade: "fail", text: "Bass up to 100 Hz is 14 dB down (Tweeters left). That is little protection: use a steeper or higher high-pass" },
  { id: "delay", name: "Delays at 44.1 kHz", grade: "warn", text: "SVS left plays 0.05 ms too late" },
];
const state = { test: "dsp", follower: "hydrasound-odroid", seconds: 0, message: "Clipping", progress: 0.6, running: true, elapsed: 0, result: null, lines: ["10:00:00  Clipping"], leader: false, followers: [], units: [{ name: "hydrasound-odroid", ip: "10.0.0.9" }], durations: [30, 300, 3600], adat: null,
  output_check: [
    { place: "Players", ok: false, when: "2026-12-29T10:00:00-05:00", checked: 4, unsafe: 1, findings: ["Tweeters left gets bass at only -3 dB: its high-pass is missing, too weak or undone by a boost"], error: "" },
    { place: "Line input", ok: false, when: "2026-12-29T10:00:00-05:00", checked: 1, unsafe: 0, findings: [], error: "OSError: no file" },
    { place: "Start volume", ok: true, when: "2026-12-29T10:00:00-05:00", checked: 9, unsafe: 0, findings: [], error: "" },
  ] };
const posts = [];
await p.route("**/api/confidence", (r) => r.fulfill({ json: state }));
await p.route("**/api/confidence/start", (r) => { posts.push(r.request().postDataJSON()); r.fulfill({ json: state }); });
await p.waitForSelector("#block-confidence-status progress", { timeout: 8000 });
expect((await p.getAttribute("#block-confidence-status progress", "value")) === "0.6", "progress of the check");
expect(!/undefined|NaN/.test(await p.innerText("#confidence-root")), "no undefined while running");
expect((await p.locator("#output-checks tr").count()) === 3 && /Look here/.test(await p.innerText("#block-output-check header")), "the output checker shows what it found");
expect(/Unsafe[\s\S]*Tweeters left gets bass/.test(await p.innerText("#output-checks")) && /Not checked[\s\S]*OSError/.test(await p.innerText("#output-checks")) && /only reports/.test(await p.innerText("#block-output-check")), "with the reason, and that nothing is stopped");
const switched = [];
await p.route("**/api/confidence/output-check", (r) => {
  const body = r.request().postDataJSON();
  switched.push(body.stop);
  Object.assign(state, { output_stop: body.stop, output_problem: body.stop ? "Players: Tweeters left gets bass" : "" });
  state.output_check[0].stopped = body.stop;
  r.fulfill({ json: { ok: true, stop: body.stop, refused: state.output_problem } });
});
let asked = "";
p.once("dialog", (d) => { asked = d.message(); d.dismiss(); });
await p.click("#output-stop");
await p.waitForFunction(() => !document.querySelector("#output-stop").checked);
expect(/Unsafe now: Players/.test(asked) && switched.length === 0, "it asks first and says what is unsafe now; No changes nothing");
p.once("dialog", (d) => d.accept());
await p.click("#output-stop");
await p.waitForSelector("#output-problem", { timeout: 8000 });
expect(switched[0] === true && /speakers are muted[\s\S]*Tweeters left/.test(await p.innerText("#output-problem")) && /Stopped/.test(await p.innerText("#output-checks")), "switched on: says that the speakers are muted, and why");
if (process.env.SHOT) await p.locator("#block-output-check").screenshot({ path: process.env.SHOT.replace(".png", "-on.png") });
p.once("dialog", (d) => { asked = d.message(); d.accept(); });
await p.click("#output-stop");
await p.waitForSelector("#output-problem", { state: "detached", timeout: 8000 });
expect(switched[1] === false && /amps off/.test(asked), "switched off again, with a warning about the sound coming back");
if (process.env.SHOT) await p.locator("#block-output-check").screenshot({ path: process.env.SHOT });
Object.assign(state, { running: false, result: { ok: false, grade: "fail", summary: checks[1].text, checks, test: "dsp", follower: "hydrasound-odroid", seconds: 0, when: "2026-12-29T10:00:00-05:00" } });
await p.waitForSelector("#confidence-checks", { timeout: 8000 });
expect((await p.locator("#confidence-checks tr").count()) === 3, "one line per check");
expect((await p.locator("#confidence-checks .badge.bad").count()) === 1 && (await p.locator("#confidence-checks .badge.warn").count()) === 1, "Fail and Warning marked");
expect(!/undefined|NaN/.test(await p.innerText("#confidence-root")), "no undefined in the result");
await p.selectOption("#dsp-unit", "10.0.0.9");
await p.click("#start-dsp");
await p.waitForTimeout(300);
expect(posts.length === 1 && posts[0].test === "dsp" && posts[0].address === "10.0.0.9", `the other unit is asked: ${JSON.stringify(posts)}`);

// ---- loop tests with a 16i16: choose, see the cables, the warning, the cable steps
expect((await p.locator("#loop-live").isDisabled()) && /No Scarlett 16i16/.test(await p.innerText("#loop-list")), "without a 16i16 the tests say why they are not possible");
const cable = (from, plays) => ({ title: from, unplug: `the cable that is in ${from}. It goes to ${plays}`, kind: "1/4\u2033 patch cable", from, to: "Line input 5 (back)" });
const both = [cable("Line output 1 (back)", "Woofers left"), cable("Line output 3 (back)", "SVS left")];
const test = (id, name, more) => ({ id, name, about: `About ${name}`, why: "", cables: [], needs_cable: false, minutes: 2, mutes: true, ...more });
const muted = ["Line output 1 (back): Woofers left", "Line output 3 (back): SVS left", "All other outputs of the 16i16, although Hydra does not use them"];
const offer = {
  unit: "Scarlett 16i16 (4th Gen)", borrowed: false, muted, line_about: "S/PDIF input at 96 kHz, profile Home Theater",
  tests: [test("live", "Loop inside the 16i16"), test("rates", "Sample rate changes"), test("line", "Line input path", { mutes: false, minutes: 0.5 }), test("sockets", "Socket check", { needs_cable: true, cables: both }), test("analog", "Analog sound quality", { needs_cable: true, cables: both }), test("rear", "Rear box timing by cable", { needs_cable: true, why: "This unit has no rear DBA box." })],
};
await p.route("**/api/confidence/loop", (r) => r.fulfill({ json: offer }));
await p.route("**/api/confidence/answer", (r) => { posts.push(r.request().postDataJSON()); state.ask = null; r.fulfill({ json: { ok: true } }); });
await p.click("#loop-look");
await p.waitForSelector("#loop-live:not([disabled])");
expect(await p.locator("#loop-rear").isDisabled(), "an impossible test cannot be chosen");
expect((await p.locator("#loop-cables").count()) === 0, "no cables for tests without one");
await p.check("#loop-sockets");
await p.check("#loop-analog");
expect((await p.locator("#loop-cables tbody tr").count()) === 2, "a shared cable is listed once");
expect(/It goes to SVS left/.test(await p.innerText("#loop-cables")) && /Line input 5 \(back\)/.test(await p.innerText("#loop-cables")), "from, to and what to take out");
await p.uncheck("#loop-rates");
await p.click("#start-loop");
await p.waitForSelector("#loop-warning");
expect((await p.locator("#loop-muted li").count()) === 3 && /SVS left/.test(await p.innerText("#loop-muted")), "the warning names every muted output");
if (process.argv[3]) await p.screenshot({ path: process.argv[3].replace(".png", "-warning.png") });
await p.click("#loop-warning-cancel");
expect((await p.locator("#loop-warning").count()) === 0 && posts.length === 1, "Cancel starts nothing");
await p.click("#start-loop");
Object.assign(state, { test: "loop", running: true, message: "Cable 1 of 2", progress: 0, result: null, muted, ask: { kind: "cable", title: "Cable 1 of 2: Line output 1 (back): Woofers left", n: 1, of: 2, cable: both[0], problem: "", unplug: both[0].unplug, tests: ["Socket check"] } });
await p.click("#loop-warning-go");
await p.waitForSelector("#loop-go");
expect(JSON.stringify(posts[1]) === JSON.stringify({ test: "loop", tests: ["live", "sockets", "analog"] }), `only the chosen tests start: ${JSON.stringify(posts[1])}`);
expect(/Muted now: .*SVS left/.test(await p.innerText("#loop-muted-now")), "the muted outputs stay in sight");
expect(!/undefined|NaN/.test(await p.innerText("#confidence-root")), "no undefined in a cable step");
if (process.argv[3]) await p.screenshot({ path: process.argv[3].replace(".png", "-step.png") });
await p.click("#loop-go");
await p.waitForTimeout(300);
expect(posts[2]?.answer === "go", "the answer is sent");
state.ask = { kind: "finish", title: "Put your own cables back", text: "Take the test cable out." };
await p.waitForSelector("#block-loop-step >> text=Put your own cables back", { timeout: 8000 });
Object.assign(state, { running: false, ask: null, muted: [], result: { ok: true, grade: "pass", summary: "2 checks passed.", checks: [{ id: "a", name: "USB both ways", grade: "pass", text: "unchanged", part: "Loop inside the 16i16" }, { id: "b", name: "Noise", grade: "pass", text: "100 dB", part: "Line output 1 (back): Woofers left" }], test: "loop", follower: "hydra", seconds: 0, when: "2026-12-29T10:00:00-05:00" } });
await p.waitForSelector("#confidence-checks tr.part", { timeout: 8000 });
expect((await p.locator("#confidence-checks tr.part").count()) === 2 && (await p.locator("#block-loop-step").count()) === 0, "results by part, and the step is gone");
await p.uncheck("#loop-live"); await p.uncheck("#loop-sockets"); await p.uncheck("#loop-analog"); await p.check("#loop-line");
await p.click("#start-loop");
await p.waitForTimeout(300);
expect((await p.locator("#loop-warning").count()) === 0 && posts[3]?.tests?.[0] === "line", "a test in memory needs no warning");
if (process.argv[3]) await p.screenshot({ path: process.argv[3] });

// ---- USB test and a stress test with a part that was not tested
expect(await p.locator("#start-usb").isEnabled(), "without an answer about the card the button stays usable");
state.adat = { ok: false, card: null, reason: "No Scarlett 16i16 (4th Gen) is connected to this unit." };
await p.waitForFunction(() => document.querySelector("#start-usb")?.disabled, null, { timeout: 8000 });
expect(/No Scarlett 16i16/.test(await p.innerText("#block-confidence-usb")), "it says why the USB test is not possible");
state.adat = { ok: false, card: 1, reason: "The optical port is set to S/PDIF, not ADAT." };
await p.waitForFunction(() => !document.querySelector("#start-usb")?.disabled, null, { timeout: 8000 });
expect(!/optical port/.test(await p.innerText("#block-confidence-usb")), "the USB test does not need the optical port");
await p.selectOption("#usb-seconds", "28800");
p.once("dialog", (d) => { asked = d.message(); d.accept(); });
await p.click("#start-usb");
await p.waitForTimeout(300);
expect(/every output of the 16i16 is off/.test(asked) && posts.at(-1).test === "usb" && posts.at(-1).seconds === 28800, `the USB test starts after a question: ${JSON.stringify(posts.at(-1))}`);
Object.assign(state, { test: "stress", seconds: 3600, result: { ok: true, grade: "stop", summary: "Stopped by you after 12 minutes of 1 hour.", test: "stress", follower: "closet", seconds: 3600, when: "2027-01-01T20:00:00-05:00", checks: [
  { id: "usb", part: "16i16", name: "USB to the 16i16", grade: "warn", text: "1 error(s)", detail: "15:46:23: 10 wrong samples, 0.05 ms, on the way out to the 16i16 (playing)" },
  { id: "adat", part: "16i16", name: "ADAT optical link", grade: "skip", text: "No signal arrives at Optical In." }] } });
await p.waitForSelector("#confidence-checks >> text=Not tested", { timeout: 8000 });
expect(/Stopped/.test(await p.innerText("#block-confidence-result header")), "a stopped run is not a pass");
expect(/on the way out/.test(await p.innerText("#confidence-checks")) && !/undefined|NaN/.test(await p.innerText("#confidence-root")), "the details of an error are shown");
if (process.argv[3]) { await p.locator("#block-confidence-stress").scrollIntoViewIfNeeded(); await p.screenshot({ path: process.argv[3].replace(".png", "-stress.png"), fullPage: true }); }
await b.close();
if (errs.length) bad.push(`page errors: ${errs.join("; ")}`);
if (bad.length) { console.error("confidence: FAIL\n - " + bad.join("\n - ")); process.exit(1); }
console.log("confidence: ok");
