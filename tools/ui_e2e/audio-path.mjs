// Configure -> Audio Path -> "What plays": the picture follows the settings, the profile and the
// edits, warns about wiring, and changes no audio setting by itself. Needs audio_path_server.py.
// Usage: node audio-path.mjs <base-url>
import { chromium } from "playwright-core";

const [, , BASE = "http://localhost:8793"] = process.argv;
const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
const p = await (await browser.newContext({ viewport: { width: 1360, height: 1000 } })).newPage();
const errs = [];
const writes = [];
p.on("pageerror", (e) => errs.push(e.message));
p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
p.on("request", (r) => { if (r.method() !== "GET" && !r.url().endsWith("/api/kiosk/activity")) writes.push(new URL(r.url()).pathname); });
p.on("dialog", (d) => d.accept());
const config = async () => JSON.stringify(await (await fetch(`${BASE}/api/config`)).json());
const text = async (sel) => (await p.textContent(sel)) || "";
const until = (fn, arg) => p.waitForFunction(fn, arg, { timeout: 8000 }).then(() => true, () => false);
const shot = (name) => (process.env.SHOTS ? p.screenshot({ path: `${process.env.SHOTS}/${name}.png`, fullPage: true }) : null);
const before = await config();
const row = (id) => `[data-output="${id}"]`;

await p.goto(`${BASE}/v2/#/configure/setup`);
await p.waitForSelector("#ap-outputs .ap-row");
expect((await p.$$("#ap-outputs .ap-row")).length === 5, "four outputs and the rear sub");
expect(/Woofers.*Channels 1–2.*Line outputs 1–2/.test(await text(row("bus1"))), "woofers: channels and socket");
expect(/S\/PDIF output/.test(await text(row("bus3"))) && /ADAT 1–2/.test(await text(row("bus4"))), "tweeters and HSU sockets");
expect((await p.$$(".ap-wire")).length === 5, "a line to every output");
await p.click(row("bus1"));
expect(/High-pass 120 Hz, 24 dB\/oct/.test(await text("#ap-detail")), "the real crossover is shown");
await shot("1-music");

// The chosen part's controls are on the same page, and editing them marks the picture.
await p.waitForSelector('#ap-controls [data-bus="bus1"]');
expect(/Change /.test(await text("#ap-controls-title")), "the controls say what they change");
await p.click('#ap-outputs [data-output="bus2"]');
await p.waitForSelector('#ap-controls [data-bus="bus2"]');
expect(!(await p.$('#ap-controls [data-bus="bus1"]')), "only the chosen output's controls");
await p.click('#ap-controls [data-bus-muted="bus2"]');
await until(() => document.querySelectorAll(".ap-changed").length === 1);
expect((await p.$$(".ap-changed")).length === 1, "an edit below is drawn in the picture as not applied");
expect(await p.isVisible("#applybar"), "it goes through the Apply bar");
expect(await p.evaluate(() => Boolean(document.activeElement?.closest("#ap-controls"))), "the focus stays in the control");
await p.click('#ap-controls [data-bus-muted="bus2"]');
await until(() => !document.querySelector(".ap-changed"));
expect((await p.$$(".ap-changed")).length === 0, "undoing the edit clears the mark");
await p.click('[data-source="input_b"]');
await p.waitForSelector("#ap-controls #line-input");
expect(Boolean(await p.$("#ap-controls .mcgrid")), "the routing is under an input");
await p.click('[data-source="input_a"]');
await p.click(row("bus1"));
expect((await config()) === before, "looking and undoing saves nothing");

// The input decides what the HSU subs play.
await p.click('[data-source="input_b"]');
expect(/LFE only/.test(await text(row("bus4"))) && /Left and right/.test(await text(row("bus2"))), "with the line input the HSU subs play only the LFE");
await p.click(row("bus4"));
expect(/Low-pass 120 Hz, 24 dB\/oct \(for the LFE\)/.test(await text("#ap-detail")), "and get the LFE low-pass");
await p.click('[data-source="input_a"]');
expect(/mixed to mono/.test(await text(row("bus4"))), "with streaming they play left and right");

// The wiring list: cable numbers and warnings.
await p.click("#as-view-cables");
await p.waitForSelector("#as-speakers");
expect(!(await p.$("#as-wiring")), "a layout without a main box cannot be the wiring list");
await p.click('[data-layout="planned-16i16"]');
await p.check("#as-wiring-on");
await p.click("#as-view-path");
expect(await until((s) => /Cables 3, 4/.test(document.querySelector(s)?.textContent || ""), row("bus1")), "cable numbers after choosing the wiring list");
expect(/Cable 14, then 11, 12/.test(await text(row("bus4"))) && /HSU front and HSU rear/.test(await text(row("bus4"))), "the HSU cables and speakers");
expect(/match your wiring list/.test(await text("#ap-check")), "no warning when they match");
await shot("2-wiring");

// To the settings of one output, and an edit that is not applied.
await p.click(row("bus1"));
// A slow box: the page draws itself again after the jump, and the highlight must survive that.
await p.route("**/api/v2/audio-path/visibility", async (r) => { await new Promise((done) => setTimeout(done, 700)); await r.continue(); });
await p.click("#ap-open");
await p.waitForSelector('#block-multichannel [data-bus="bus1"].flash');
await p.waitForTimeout(1200);  // past the delayed redraw, well inside the 2.5 s highlight
expect(Boolean(await p.$('#block-multichannel [data-bus="bus1"].flash')), "the highlight is still there after the page draws itself again");
expect(await p.evaluate(() => { const r = document.querySelector('[data-bus="bus1"]').getBoundingClientRect(); return r.top >= 0 && r.top < innerHeight; }), "the output's settings are in view");
await p.selectOption('[data-bus-channels="bus1"]', "4");
await p.selectOption('[data-bus-channels="bus3"]', "0");
await p.goto(`${BASE}/v2/#/configure/setup`);
await until(() => document.querySelectorAll(".ap-changed").length === 2);
expect((await p.$$(".ap-changed")).length === 2, "two outputs have changes that are not applied");
expect(/Not applied yet/.test(await text(row("bus3"))) && /Line outputs 1–2/.test(await text(row("bus3"))), "the draft is drawn on its new socket");
expect(/“Tweeters” is set up as a tweeter and plays on Line outputs 1–2, but your wiring list has the Woofers there/.test(await text("#view .note.bad")), "a tweeter on the woofer socket is a red warning");
await shot("3-draft");
expect((await config()) === before, "a draft is not saved");

// Another profile: only looking.
await p.click('[data-profile="home_theater"]');
await p.waitForSelector("#ap-preview");
expect(/Preview: Home Theater/.test(await text("#ap-preview")) && /Music is in use/.test(await text("#ap-preview")), "the preview says which profile is in use");
expect(!(await p.$("#ap-open")) && Boolean(await p.$("#ap-readonly")), "a preview is read-only");
expect(await p.isDisabled("#ap-switch"), "no switch while there are changes to apply");
expect((await p.$$(".ap-changed")).length === 0, "a preview does not show the draft");
expect((await p.getAttribute('[data-source="input_b"]', "aria-pressed")) === "true", "Home Theater is shown with the line input");
await shot("4-preview");
await p.click('[data-profile="music"]');
await p.waitForSelector("#ap-preview", { state: "detached" });
expect((await config()) === before, "looking at a profile does not switch it");
const allowed = /^\/api\/v2\/audio-path\/(draft|wiring)$|^\/api\/v2\/multichannel\/check$/;
expect(writes.every((x) => allowed.test(x)), `nothing that changes sound was called: ${writes.filter((x) => !allowed.test(x)).join(", ")}`);

// Switching is its own button.
await p.click('#applybar button:text("Revert")');
await until(() => !document.querySelector(".ap-changed"));
await p.click('[data-profile="home_theater"]');
await p.click("#ap-switch");
expect(await until(() => /Home Theater in use/.test(document.querySelector('[data-profile="home_theater"]')?.textContent || "")), "the button switches the profile");

await p.setViewportSize({ width: 390, height: 800 });
await p.waitForTimeout(300);
expect(await p.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), "no sideways scrolling on a phone");
await shot("5-phone");
expect(!errs.length, `page errors: ${errs.join(" | ")}`);
await browser.close();
if (bad.length) { console.error(`AUDIO PATH FAILED:\n- ${bad.join("\n- ")}`); process.exit(1); }
console.log("audio path ok");
