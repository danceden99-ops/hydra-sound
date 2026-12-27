// Calibrate -> REW Sweeps and the sweep choices in the DBA wizard, against rew_server.py: sweeps appear
// by themselves, REW's settings are checked, labels are kept, and REW is only read.
// Usage: node rew.mjs <base-url>   (the stand-in for REW is on the next port)
import { chromium } from "playwright-core";

const [, , BASE = "http://localhost:8793"] = process.argv;
const REW = `127.0.0.1:${Number(new URL(BASE).port) + 1}`;
const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
const p = await (await browser.newContext({ viewport: { width: 1360, height: 1000 } })).newPage();
const errs = [];
p.on("pageerror", (e) => errs.push(e.message));
p.on("console", (m) => { if (m.type() === "error") errs.push(m.text()); });
p.on("dialog", (d) => d.accept());
const inRew = async (body) => (await fetch(`http://${REW}/test`, { method: "POST", body: JSON.stringify(body) })).json();
const config = async () => JSON.stringify(await (await fetch(`${BASE}/api/v2/config`)).json());
const has = (sel, words, ms = 15000) => p.waitForFunction(([s, w]) => (document.querySelector(s)?.textContent || "").includes(w), [sel, words], { timeout: ms }).then(() => true, () => false);
const shot = (name) => (process.env.SHOTS ? p.screenshot({ path: `${process.env.SHOTS}/${name}.png`, fullPage: true }) : null);
const before = await config();
const card = "#rl-list .rl-card";

await p.goto(`${BASE}/v2/#/calibrate/rew`);
expect(await has("#rl-status", "Off. Hydra leaves REW alone."), "off by default");
expect(!(await p.$("#rl-nextbox")), "nothing else is shown while off");
await p.fill("#rl-url", REW);
await p.click(".switch:has(#rl-on)");
expect(await has("#rl-status", "Connected to REW."), "connects");
expect(await has("#rl-setup", "REW has no timing reference"), "a missing timing reference is named");
expect(await has(card, "hydra dba testing.mdat"), "an open sweep with its file name");
expect(await has(card, "Left speaker + subs, DBA off"), "the hint from its name");
await p.click(`${card} [data-k="hint"]`);
expect(await has(card, "Kept on Hydra"), "a labelled sweep is kept");
expect(!(await p.isChecked(`${card} [data-k="dba"]`)), "the DBA box follows the name");

await inRew({ settings: { "/measure/timing/reference": "Acoustic" } });
await p.selectOption("#rl-next-speaker", "right_subs");
expect(await has("#rl-setup", "REW is set up well for this sweep."), "a good setup says so");
expect(await p.isChecked("#rl-next-dba"), "the DBA box starts as Hydra is set");
await p.click("#rl-next-dba");
expect(await has("#rl-hydra", "The rear sub is still on in Hydra"), "Hydra's own setting is checked too");
await shot("rew-1-before");
await inRew({ add: { title: "Right 1" } });
expect(await has(card, "Right 1"), "a new sweep appears first, by itself");
expect((await p.inputValue(`${card} [data-k="speaker"]`)) === "right_subs" && !(await p.isChecked(`${card} [data-k="dba"]`)), "with the label chosen before");
expect((await p.inputValue("#rl-next-speaker")) === "", "the choice is used once");
await p.selectOption(`${card} [data-k="position"]`, "other");
await p.fill(`${card} [data-k="place"]`, "rear sofa");
await p.press(`${card} [data-k="place"]`, "Tab");
await p.waitForTimeout(400);
expect((await p.inputValue(`${card} [data-k="place"]`)) === "rear sofa", "a place of your own");
await p.selectOption(`${card} [data-k="position"]`, "seat");
await shot("rew-2-list");

// The DBA wizard: kept, open in REW, or new.
await p.evaluate(() => localStorage.setItem("hydra.dbaWizard", JSON.stringify({ step: 4, skipMeasure: true })));
await p.goto(`${BASE}/v2/#/calibrate/dba`);
await p.waitForSelector("#opt-left optgroup", { state: "attached" });
const chosen = (sel) => p.$eval(sel, (s) => s.selectedOptions[0]?.textContent || "");
expect(/^LEFT with DBA OFF/.test(await chosen("#opt-left")) && /^Right 1/.test(await chosen("#opt-right")), "the wizard picks the labelled sweeps");
expect((await p.$eval("#opt-left optgroup", (g) => g.label)) === "Kept on Hydra", "kept sweeps are grouped");
expect((await p.inputValue("#opt-rear")) === "", "no guess for a sweep that is not there");
await p.click("#opt-rear-take");
expect(await has("#optimizer", "Now press Start in REW."), "asks for a new sweep");
await shot("rew-3-take");
await inRew({ add: { title: "Rear alone" } });
expect(await has("#optimizer", "Got it: Rear alone."), "and takes it when it arrives");
expect(/^Rear alone \(Rear DBA sub alone/.test(await chosen("#opt-rear")), "the new sweep is chosen");
expect((await p.inputValue("#opt-ref-delay")) === "13.28" && (await p.inputValue("#opt-ref-trim")) === "1.5", "with the rear settings it was made at");
await p.selectOption("#opt-left", { index: 0 });
const own = await chosen("#opt-left");
await inRew({ add: { title: "Left 2 DBA off" } });
await p.waitForTimeout(5000);
expect((await chosen("#opt-left")) === own, "your own choice is not changed back");

// The floor plan: added once, then clicked to say where the microphone was and what was measured.
await p.goto(`${BASE}/v2/#/calibrate/rew`);
await p.waitForSelector("#rl-plan-file", { state: "attached" });
await p.setInputFiles("#rl-plan-file", new URL("room.json", import.meta.url).pathname);
await p.waitForSelector("#rl-next-map svg");
await p.click('#rl-next-map [data-spot="front2"]');
expect(await has("#rl-next-map", "Click a seat"), "the plan stays");
await p.waitForFunction(() => document.querySelector("#rl-next-position")?.value === "spot:front2", null, { timeout: 5000 }).catch(() => bad.push("a click on a seat sets the microphone"));
await p.click('#rl-next-map [data-spot="left"]');
await p.click('#rl-next-map [data-speaker="left_subs"]');
await p.waitForFunction(() => document.querySelector("#rl-next-speaker")?.value === "left_subs", null, { timeout: 5000 }).catch(() => bad.push("a click on a speaker asks which, then sets it"));
await p.waitForFunction(() => ["left", "side", "dba"].every((id) => document.querySelector(`#rl-next-map [data-spot="${id}"]`)?.classList.contains("rm-on")), null, { timeout: 5000 }).catch(() => bad.push("a speaker + subs sweep lights every sub that plays"));
expect(!(await p.$('#rl-next-map [data-spot="right"].rm-on')) && await has("#rl-next-map", "Playing in this sweep: Left speaker, DBA rear sub, Side sub."), "and says which they are");
await shot("rew-5-subs");
await p.click('#rl-next-map [data-spot="dba"]');
await p.waitForFunction(() => document.querySelector("#rl-next-speaker")?.value === "rear", null, { timeout: 5000 }).catch(() => bad.push("one choice needs no second click"));
await p.focus('#rl-next-map [data-spot="mlp"]');
await p.keyboard.press("Enter");
await p.waitForFunction(() => document.querySelector("#rl-next-position")?.value === "seat", null, { timeout: 5000 }).catch(() => bad.push("the keyboard works too"));
await p.click(`${card} [data-k="plan"]`);
await p.waitForSelector(`${card} .rm-pic`);
const box = await p.$eval(`${card} .rm-pic`, (s) => { s.scrollIntoView({ block: "center" }); const r = s.getBoundingClientRect(); return { x: r.x, y: r.y, w: r.width, h: r.height }; });
await p.mouse.click(box.x + box.w * 0.3, box.y + box.h * 0.8);
expect(await has(card, "Somewhere else") && await p.waitForFunction(() => /ft from MLP/.test(document.querySelector('#rl-list .rl-card [data-k="place"]')?.value || ""), null, { timeout: 5000 }).then(() => true, () => false), "a click anywhere is noted as such");
await p.click(`${card} [data-spot="front2"]`);
await p.click(`${card} [data-spot="right"]`);
await p.click(`${card} [data-speaker="right_subs"]`);
expect(await has(card, "Microphone to speaker: about"), "the distance on the plan is shown");
await shot("rew-5-plan");
await p.goto(`${BASE}/v2/#/calibrate/dba`);
await p.waitForSelector("#opt-left optgroup", { state: "attached" });
await p.click("#opt-left-plan");
await p.waitForSelector("#opt-left-map svg");
await p.click('#opt-left-map [data-spot="mlp"]');
await p.waitForFunction(() => document.querySelector('#opt-left-map [data-spot="mlp"]')?.getAttribute("aria-pressed") === "true", null, { timeout: 5000 }).catch(() => bad.push("the wizard's sweep can be placed too"));
await shot("rew-6-wizard");
await p.goto(`${BASE}/v2/#/calibrate/rew`);
await p.waitForSelector(card);

// Off again: REW is left alone, Hydra's copies stay usable.
await p.goto(`${BASE}/v2/#/calibrate/rew`);
await p.waitForSelector(card);
await p.click(".switch:has(#rl-on)");
expect(await has("#rl-status", "Off."), "switches off");
expect((await p.$$(card)).length === 4, "the kept sweeps stay on the list");
await p.click(`${card} [data-k="remove"]`);
await p.waitForFunction(() => document.querySelectorAll("#rl-list .rl-card").length === 3, null, { timeout: 5000 }).catch(() => bad.push("a sweep can be deleted from Hydra"));
const rew = await inRew({});
expect(rew.rows === 4 && rew.writes.length === 0, `REW was only read: ${JSON.stringify(rew)}`);
expect((await config()) === before, "no setting was changed");
await p.setViewportSize({ width: 390, height: 800 });
await p.waitForTimeout(300);
expect(await p.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), "no sideways scrolling on a phone");
await shot("rew-4-phone");
expect(!errs.length, `page errors: ${errs.join(" | ")}`);
await browser.close();
if (bad.length) { console.error(`REW SWEEPS FAILED:\n- ${bad.join("\n- ")}`); process.exit(1); }
console.log("rew sweeps ok");
