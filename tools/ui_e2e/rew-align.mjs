// Calibrate -> REW Sweeps with separate outputs, against "rew_server.py ... multi": the list of sweeps mutes
// and gives back, a repeat can be compared, and a delay from REW's Alignment Tool is applied and undone.
// Usage: node rew-align.mjs <base-url>   (the stand-in for REW is on the next port)
import { chromium } from "playwright-core";

const [, , BASE = "http://localhost:8793"] = process.argv;
const REW = `127.0.0.1:${Number(new URL(BASE).port) + 1}`;
const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
const p = await (await browser.newContext({ viewport: { width: 1360, height: 1000 } })).newPage();
const errs = [];
p.on("pageerror", (e) => errs.push(e.message));
p.on("dialog", (d) => d.accept());
const inRew = async (body) => (await fetch(`http://${REW}/test`, { method: "POST", body: JSON.stringify(body) })).json();
const outputs = async () => (await (await fetch(`${BASE}/api/v2/config`)).json()).outputs;
const has = (sel, words, ms = 20000) => p.waitForFunction(([s, w]) => (document.querySelector(s)?.textContent || "").includes(w), [sel, words], { timeout: ms }).then(() => true, () => false);
const shot = (name) => (process.env.SHOTS ? p.screenshot({ path: `${process.env.SHOTS}/${name}.png`, fullPage: true }) : null);
const muted = async () => (await outputs()).filter((b) => b.muted).map((b) => b.name).join(",");

await p.goto(`${BASE}/v2/#/calibrate/rew`);
await p.waitForSelector("#rl-url");
await p.fill("#rl-url", REW);
await p.click(".switch:has(#rl-on)");
expect(await has("#rl-status", "Connected to REW."), "connects");

await p.click("#rl-guidebox summary");
await p.click("#rl-guide-mains");
expect(await has("#rl-guide-now", "Left speaker without subs: press Start in REW."), "the first sweep is named");
expect((await muted()) === "SVS,HSU", "the subs are muted");
expect((await p.inputValue("#rl-next-speaker")) === "left_main", "and the next sweep is labelled");
await shot("rew-7-guide");
await inRew({ add: { title: "One", date: "2026-Dec-28 12:00:00" } });
expect(await has("#rl-guide-now", "Right speaker without subs"), "it goes on by itself");
await p.click("#rl-guide-skip");
expect(await has("#rl-guide-now", "SVS left alone"), "a step can be skipped");
expect((await muted()) === "Woofers,HSU", "now the woofers are muted");
await p.click("#rl-guide-stop");
expect(await has("#rl-guide-note", "The outputs play as before."), "stops");
expect((await muted()) === "", "everything plays again");

expect(await has("#rl-alignbox", "A: W. B: T, 0.60 ms earlier."), "the aligned sum is read");
await p.click("#rl-alignbox [data-check]");
expect(await has("#rl-align-proven", "B plays 0.60 ms earlier."), "and proven");
expect(await p.isChecked('[data-out="bus2"]'), "T is taken for the tweeters");
expect(await has("#rl-align-lines", "Woofers, delay: 0 to 0.6 ms"), "the plan is shown");
expect((await outputs()).every((b) => b.delay_ms === 0), "nothing is changed yet");
await shot("rew-8-align");
await p.click("#rl-align-apply");
expect(await has("#rl-align-done", "Applied."), "applied");
expect((await outputs()).map((b) => b.delay_ms).join() === "0.6,0,0.6,0.6", "all others play later");
await p.click("#rl-align-undo");
await p.waitForFunction(() => !document.querySelector("#rl-align-undo"), null, { timeout: 15000 }).catch(() => bad.push("undo"));
expect((await outputs()).every((b) => b.delay_ms === 0), "undone");
const rew = await inRew({});
expect(rew.writes.length === 0, `REW was only read: ${JSON.stringify(rew)}`);
await p.setViewportSize({ width: 390, height: 800 });
await p.waitForTimeout(300);
expect(await p.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), "no sideways scrolling on a phone");
expect(!errs.length, `page errors: ${errs.join(" | ")}`);
await browser.close();
if (bad.length) { console.error(`REW GUIDE AND ALIGNMENT FAILED:\n- ${bad.join("\n- ")}`); process.exit(1); }
console.log("rew guide and alignment ok");
