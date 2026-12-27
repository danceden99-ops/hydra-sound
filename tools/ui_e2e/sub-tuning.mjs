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
expect(!(await p.$("#st-map")), "no plan, no picture");
const room = JSON.parse((await import("node:fs")).readFileSync(new URL("room.json", import.meta.url), "utf8"));
await p.request.put(`${BASE}/api/room-plan`, { data: room });
await p.waitForSelector("#st-map svg", { timeout: 10000 }).catch(() => bad.push("the plan appears by the sweeps"));
expect(/MLP/.test(await p.textContent("#st-place")), "the main seat needs no click");
await p.selectOption("#st-position", "left");
await p.click('#st-map [data-spot="front2"]');
await p.waitForFunction(() => /Front 2/.test(document.querySelector("#st-position")?.selectedOptions[0]?.textContent || ""), null, { timeout: 5000 }).catch(() => bad.push("a click notes where the microphone is"));
await shot("3c-plan");
await p.selectOption("#st-position", "seat");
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
// One sub at another position: only that one is measured, then the positions are compared.
await p.click("#st-spots summary");
expect(await p.isVisible("#st-spot-name"), "another position for one sub can be tried");
await p.selectOption("#st-spot-sub", "bus4_right");
await p.fill("#st-spot-name", "1 ft back");
await p.click("#st-spot-sweep");
await p.waitForSelector("#st-spot-tried", { timeout: 60000 }).catch(() => bad.push("the tried position is listed"));
await stage("ready");
await p.click("#st-spot-compare");
await p.waitForSelector("#st-spot-result", { timeout: 60000 }).catch(() => bad.push("the positions are compared"));
expect((await (await p.request.get(`${BASE}/api/measure`)).json()).spots.target === "bus4_right", "the chosen subwoofer was measured");
expect((await p.$$("#st-spot-result tbody tr")).length === 2 && /not worth it/.test(await p.textContent("#st-spot-text")), "nothing moved, so no position is better");
await shot("5b-spots");
await p.click("#st-spot-result tbody tr:first-child button");
await p.waitForSelector("#st-spot-tried", { state: "detached", timeout: 10000 }).catch(() => bad.push("putting it back clears the list"));
// Movies for two: a second seat, a check seat, and settings of their own for Home Theater.
for (const place of ["second", "check"]) {
  await p.selectOption("#st-position", place);
  await p.click("#st-sweep");
  await p.waitForFunction((id) => /\u2713/.test(document.querySelector(`#st-position option[value="${id}"]`)?.textContent || ""), place, { timeout: 180000 });
}
const outputs = async () => JSON.stringify((await (await p.request.get(`${BASE}/api/v2/config`)).json()).outputs);
expect((await p.request.post(`${BASE}/api/v2/profiles/activate`, { data: { id: "home_theater" } })).status() === 409, "no profile switch while the session is open");
await p.click("#st-end");
await stage("idle");
for (const id of ["home_theater", "music"]) expect((await p.request.post(`${BASE}/api/v2/profiles/activate`, { data: { id } })).ok(), `switch to ${id}`);
const music = await outputs();
expect(/"bus4"/.test(music), "the outputs can be read");
await p.selectOption("#st-profile", "home_theater");
expect((await p.inputValue("#st-seats")) === "two" && (await p.isChecked("#st-own")), "movies: two seats and own settings are proposed");
await p.click("#st-optimize");
await p.waitForSelector("#st-seat-table", { timeout: 90000 });
expect((await p.$$("#st-seat-table tbody tr")).length === 3 && /check only/.test(await p.textContent('#st-seat-table [data-seat="check"]')), "every seat, before and after");
expect(Boolean(await p.$("#st-check-seat")), "the check seat gets its own line");
expect(/22 to 55 Hz.*to 80 Hz for the LFE|22 to 55 Hz/.test(await p.textContent("#st-tuned-to")) && /15 to 300 Hz/.test(await p.textContent("#st-tuned-to")), "says how far it tuned and which sweeps would help");
await p.click("#st-show-mains");
expect(await p.isVisible("#st-mains-sweeps"), "the guide for the REW sweeps opens");
expect(/Missing/.test(await p.textContent('#st-mains-needed [data-mains="seat"]')) && /Missing/.test(await p.textContent('#st-mains-needed [data-mains="second"]')), "both seats still need them");
await p.selectOption("#st-rew-at", "second");
await p.waitForTimeout(700);
expect((await p.inputValue("#st-rew-at")) === "second" && (await p.isVisible("#st-mains-sweeps")), "the second seat can be chosen, and the guide stays open");
await shot("7-movies");
await p.click("#st-apply");
await p.waitForSelector("#st-undo:not([disabled])");
expect((await outputs()) === music, "Music plays exactly as before");
const saved = (await (await p.request.get(`${BASE}/api/v2/profiles`)).json()).settings.profiles.find((x) => x.id === "home_theater");
expect(saved.own_subs && Boolean(saved.subs.bus4), "Home Theater has its own subwoofer settings");
await p.click("#st-undo");
await p.waitForSelector("#st-undo", { state: "detached" }).catch(() => bad.push("undo takes the movie settings back"));
await p.waitForFunction(() => document.querySelector("#st-bar").hidden);
await p.setViewportSize({ width: 390, height: 844 });
await p.waitForTimeout(500);
expect(await p.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "fits a phone");
await shot("6-phone");
await p.goto(`${BASE}/v2/#/calibrate/plan`);
await p.waitForSelector('a.btn[href="#/calibrate/sub-tuning"]', { timeout: 8000 }).catch(() => bad.push("the plan links to the page"));

// The receiver's EQ next to Hydra's: a saved answer of the read, as there is no receiver here.
const sample = (await import("node:fs")).readFileSync(new URL("avr-eq-sample.json", import.meta.url), "utf8");
await p.route("**/api/v2/avr/eq", (route) => route.fulfill({ contentType: "application/json", body: sample }));
await p.fill("#avr-ip", "192.0.2.1");
await p.click("#avr-read-eq");
await p.waitForSelector("#avr-eq", { timeout: 8000 }).catch(() => bad.push("the EQ comparison appears"));
expect(/add up/.test(await p.textContent("#avr-eq .avr-eq-overlaps")) && Boolean(await p.$("#avr-eq svg")), "the overlap is listed and drawn");
expect(await p.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "the comparison fits a phone");
await shot("8-eq-phone");
await p.setViewportSize({ width: 1280, height: 900 });
await shot("8-eq");
// MIMO-EQ: what is missing, then the filters, then on and off.
await p.goto(`${BASE}/v2/#/calibrate/sub-tuning`);
await p.waitForSelector("#st-mimo-problem", { timeout: 10000 }).catch(() => bad.push("MIMO-EQ says what is missing"));
expect(/REW sweeps of your main speakers/.test(await p.textContent("#st-mimo-problem")) && (await p.isDisabled("#st-mimo-find")), "no filters without the main speakers");
expect((await p.request.post(`${BASE}/api/test/mains`)).ok(), "main speaker sweeps are there");
await p.waitForSelector("#st-mimo-find:not([disabled])", { timeout: 10000 });
await p.click("#st-mimo-find");
await p.waitForSelector("#st-mimo-result", { timeout: 120000 });
expect(/Only measured at one place/.test(await p.textContent("#st-mimo")), "one place is not enough to be sure");
expect(await p.isDisabled("#st-mimo-off"), "finding changes nothing yet");
await p.click("#st-mimo-on");
await p.waitForSelector("#st-mimo-off:not([disabled])", { timeout: 20000 }).catch(() => bad.push("the filters are used"));
expect((await (await p.request.get(`${BASE}/api/measure`)).json()).mimo.plays, "MIMO-EQ plays");
await shot("10-mimo");
await p.setViewportSize({ width: 390, height: 844 });
await p.waitForTimeout(400);
expect(await p.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "MIMO-EQ fits a phone");
await p.setViewportSize({ width: 1280, height: 900 });
await p.click("#st-mimo-off");
await p.waitForSelector("#st-mimo-on:not([disabled])", { timeout: 20000 }).catch(() => bad.push("the normal tuning is back"));
expect(!(await (await p.request.get(`${BASE}/api/measure`)).json()).mimo.plays, "the normal tuning plays");

// With main speaker sweeps the level against them can be chosen. The sweeps are only claimed here; the
// numbers are tested in test_measure_session.py.
await p.route(/\/api\/measure(\?.*)?$/, async (route) => {
  if (route.request().method() !== "GET") return route.continue();
  const res = await route.fetch();
  const view = await res.json();
  view.mains = ["seat"];
  if (view.result) view.result.bass_vs_mains = { now_db: -2.4, then_db: 3.1, target_db: 3, shift_db: 2.5, short_db: 0, levels: {} };
  return route.fulfill({ response: res, json: view });
});
await p.goto(`${BASE}/v2/#/calibrate/sub-tuning`);
await p.waitForSelector("#st-bass", { timeout: 10000 }).catch(() => bad.push("the level against the mains can be chosen"));
expect(/2\.4 dB below.*3\.1 dB above/.test((await p.textContent("#st-bass-result").catch(() => "")) || ""), "the result says where the bass is");
await shot("9-bass");

await b.close();
if (bad.length) {
  console.error(`sub-tuning FAILED:\n- ${bad.join("\n- ")}`);
  process.exit(1);
}
console.log("sub-tuning ok");
