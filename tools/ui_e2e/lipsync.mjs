// The Lip Sync page with answers of a box that has measured: making a clip, sending a video, the advice.
// The analysis itself is tested in backend/tests/test_lipsync.py. Usage: node lipsync.mjs <base-url>
import { chromium } from "playwright-core";

const [, , BASE = "http://localhost:8765"] = process.argv;
const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const problems = [];
const check = (ok, msg) => ok || problems.push(msg);
const page = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
page.on("dialog", (d) => d.accept());

const clip = { id: "24-dolby-digital", file: "x.mkv", rate: "24", sound: "Dolby Digital", own: true, made_at: "2027-01-01 12:00", bytes: 3e6 };
const row = (player, sound, own, w, more) => ({ player, sound, rate: "23.976 fps", own_delay: own, count: 3, without_delay: w, now: null, player_ms: null, single_ms: null, with_single: null, with_best: { early: 10, late: -10, average: 0, verdict: "good" }, ...more });
const base = await (await fetch(`${BASE}/api/lipsync`)).json();
check(base.rates?.length === 3 && base.advice === null, "the real box does not answer as expected");
let state = { ...base, tools: false, clips: [] };
let job = { what: "", step: "", done: 0, error: "", result: null, running: false };
let polls = 0;
const asked = [];
await page.route("**/api/lipsync**", async (route) => {
  const req = route.request();
  const path = new URL(req.url()).pathname.replace("/api/lipsync", "");
  if (req.method() !== "GET") asked.push([path, path.startsWith("/upload") ? null : req.postDataJSON?.()]);
  const json = (body, status = 200) => route.fulfill({ status, json: body });
  if (path === "/clips") {
    job = { ...job, what: "clip", running: true };
    polls = 0;
    return json({ ...state, job });
  }
  if (path === "/job") {
    if (job.running && ++polls >= 2) {
      job = { ...job, running: false };
      if (job.what === "clip") state = { ...state, clips: [clip] };
      else {
        const late = { early: -104, late: -124, average: -114, verdict: "ok" };
        state = {
          ...state, upload: null, setup: "Movie sound not through Hydra",
          results: [{ id: "a", at: "now", player: "Roku", sound: "DD+ Atmos", rate_label: "23.976 fps", starts: [-104, -124], verdict: "ok", current: true, avr_ms: 0, player_ms: 0, own_delay: false, setup: "Movie sound not through Hydra", plus_minus_ms: 2, front_ms: null, center_ms: null, warnings: [] }],
          advice: {
            avr_ms: null, avr_now_ms: 0, used_ms: 0, limits: { early: 45, late: 125, goal: 25 }, notes: [{ kind: "bad", text: "No single value fits both." }],
            rows: [row("Roku", "DD+ Atmos", false, late, { single_ms: 0, with_single: late }), row("PC with mpv", "TrueHD Atmos", true, late, { player_ms: -54 })],
          },
        };
      }
    }
    return json(job);
  }
  if (path.startsWith("/upload")) return json({ token: "t", kind: "recording", bytes: 5 });
  if (path === "/analyze") {
    job = { ...job, what: "analysis", step: "picture", done: 0.5, running: true };
    polls = 0;
    return json({ ...state, job });
  }
  if (path === "/devices") state = { ...state, ...("mpv_check" in req.postDataJSON() ? req.postDataJSON() : {}), hdfury_ip: req.postDataJSON().hdfury_ip ?? state.hdfury_ip, jellyfin: { ...state.jellyfin, url: req.postDataJSON().jellyfin_url ?? state.jellyfin.url } };
  if (path === "/jellyfin-key") state = { ...state, jellyfin: { ...state.jellyfin, key_set: true } };
  if (path === "/jellyfin-test") return json(req.postDataJSON().key === "abc" ? { ok: true, what: "", text: "Connected to media (Jellyfin 10.11.2). The API key works. 2 players can be controlled now." } : { ok: false, what: "key", text: "Jellyfin refused the API key." });
  if (path === "/hdfury-test") return json(req.postDataJSON().ip === "192.168.1.20" ? { ok: true, text: "Connected to the HDFury at 192.168.1.20. It sees: 4K23.975 422 BT709 12b SDR." } : { ok: false, text: "Nothing answers." });
  if (path === "/players") return json({ players: [{ id: "s2", device: "HTPC", app: "Jellyfin MPV Shim", player: "PC with mpv", own_delay: true, busy: false }, { id: "s1", device: "Roku Ultra", app: "JellyRock", player: "Roku", own_delay: false, busy: false }], clips: [clip.id] });
  if (path === "/cast") {
    polls = 0;
    state = { ...state, cast: { ...state.cast, running: true, step: "playing", start: 1, starts: 3, clip: clip.id, device: "HTPC", player: "PC with mpv", own_delay: true, left_s: 30 }, watch: { ...state.watch, running: true } };
  }
  if (path === "/live") {
    if (state.cast.running && ++polls >= 2) state = { ...state, cast: { ...state.cast, running: false, step: "done", start: 3 }, watch: { running: false, host: "", now: "", failed: 0, changes: [{ at: "18:20:01", signal: "4K23.975 422 BT709 12b SDR" }] }, asked: [{ at: "18:20:02", sound: "Dolby Digital", rate: "23.976 fps", delay_ms: -38, reason: "ok", clip: true }] };
    return json({ cast: state.cast, watch: state.watch, asked: state.asked });
  }
  if (path === "/avr") return json({ lipsync_ms: 0, lipsync_mode: "Manual" });
  return json({ ...state, job });
});

await page.goto(`${BASE}/v2/#/calibrate/lipsync`);
await page.waitForSelector("#ls-install", { timeout: 10000 }).catch(() => problems.push("no button to install ffmpeg"));
check(await page.$eval("#ls-make", (b) => b.disabled), "a clip can be made without ffmpeg");
state = { ...state, tools: true };
await page.reload();
await page.click("#ls-make");
await page.waitForSelector('#ls-cliplist [data-clip="24-dolby-digital"]', { timeout: 10000 }).catch(() => problems.push("the new clip is not listed"));
const pick = () => page.setInputFiles("#ls-video", { name: "a.mov", mimeType: "video/quicktime", buffer: Buffer.from("video") });
await page.click("#ls-choose"); // without the receiver's value
await page.waitForSelector(".toast-error", { timeout: 3000 }).catch(() => problems.push("a missing Lip Sync value is not noticed"));
check(!asked.some(([p]) => p.startsWith("/upload")), "a video was sent without the receiver's value");
await page.fill("#ls-avr-ip", "192.168.1.5");
await page.click("#ls-avr-read");
await page.waitForFunction(() => document.querySelector("#ls-avr-ms")?.value === "0", null, { timeout: 5000 }).catch(() => problems.push("the value that was read is not shown"));
await pick();
await page.waitForSelector("#ls-working progress", { timeout: 5000 }).catch(() => problems.push("no progress while measuring"));
await page.waitForSelector("#ls-table", { timeout: 10000 }).catch(() => problems.push("no result"));
const sent = asked.find(([p]) => p === "/analyze")?.[1];
check(sent?.upload === "t" && sent.taken.clip === clip.id && sent.taken.player === "Roku" && sent.taken.avr_ms === 0 && sent.taken.avr_read === true && sent.taken.phone_ms === 3, `wrong order: ${JSON.stringify(sent)}`);
const text = (await page.textContent("#ls-part-result")) || "";
for (const part of ["No single value fits both", "114 ms late", "104 to 124 ms late", "audio-delay=-0.054", "only while this plays"]) check(text.includes(part), `the result does not say "${part}"`);
check(/Starts: 104 ms late, 124 ms late/.test((await page.textContent("#ls-part-history")) || ""), "the measurement is not listed");

// Jellyfin and HDFury, and mpv that asks by itself
check(!(await page.$("#ls-find")), "players can be searched without an address");
await page.click("#ls-devices summary");
await page.fill("#ls-jf-url", "http://192.168.1.10:8096");
await page.fill("#ls-jf-key", "wrong");
await page.click("#ls-jf-test");
await page.waitForSelector("#ls-jf-result .note.bad >> text=Failed. Jellyfin refused", { timeout: 5000 }).catch(() => problems.push("a failed Jellyfin test is not shown"));
await page.fill("#ls-jf-key", "abc");
check((await page.textContent("#ls-jf-result")) === "", "the result of the old key stays when another is typed");
await page.click("#ls-jf-test");
await page.waitForSelector("#ls-jf-result .note.good >> text=Success. Connected to media", { timeout: 5000 }).catch(() => problems.push("a Jellyfin test that worked is not shown"));
check(/Press Save/.test((await page.textContent("#ls-jf-result")) || "") && !asked.some(([p]) => p === "/jellyfin-key"), "the test saved something, or does not say that Save is still needed");
await page.click("#ls-jf-save");
await page.waitForSelector("#ls-find", { timeout: 5000 }).catch(() => problems.push("no search for players after saving"));
check((await page.inputValue("#ls-jf-key")) === "", "the API key is still on the page");
await page.fill("#ls-hd-ip", "192.168.1.99");
await page.click("#ls-hd-test");
await page.waitForSelector("#ls-hd-result .note.bad >> text=Failed. Nothing answers", { timeout: 5000 }).catch(() => problems.push("a failed HDFury test is not shown"));
await page.fill("#ls-hd-ip", "192.168.1.20");
await page.click("#ls-hd-test");
await page.waitForSelector("#ls-hd-result .note.good >> text=It sees: 4K23.975", { timeout: 5000 }).catch(() => problems.push("the HDFury's answer is not shown"));
check(/Press Save/.test((await page.textContent("#ls-hd-result")) || "") && !asked.some(([, b]) => b?.hdfury_ip), "the HDFury test saved something, or does not say that Save is still needed");
if (process.env.SHOTS) await page.locator("#ls-devices").screenshot({ path: `${process.env.SHOTS}/hdfury-test.png` });
await page.click("#ls-hd-save");
await page.waitForFunction(() => !document.querySelector("#ls-hd-result")?.textContent, null, { timeout: 5000 }).catch(() => problems.push("the HDFury's address was not saved"));
await page.click("#ls-find");
await page.selectOption("#ls-target", "s2");
await page.click("#ls-cast");
await page.waitForSelector("#ls-casting", { timeout: 5000 }).catch(() => problems.push("nothing shows while a clip is cast"));
await page.waitForSelector("#ls-cast-done", { timeout: 8000 }).catch(() => problems.push("the end of casting is not shown"));
check(JSON.stringify(asked.find(([p]) => p === "/cast")?.[1]) === JSON.stringify({ session: "s2", clip: clip.id, starts: 3 }), "wrong order to cast");
await page.waitForFunction(() => document.querySelector("#ls-player")?.value === "PC with mpv" && document.querySelector("#ls-player-ms")?.value === "-38", null, { timeout: 5000 }).catch(() => problems.push("the form was not filled in after casting"));
check(/4K23\.975/.test((await page.textContent("#ls-hd-list")) || ""), "what the HDFury saw is not listed");
check((await page.getAttribute("#ls-script", "href")) === "/api/lipsync/mpv/hydra_lipsync.lua", "no script to download");
await page.check("#ls-mpv-check");
await page.waitForTimeout(300);
check(asked.some(([p, b]) => p === "/devices" && b.mpv_check === true), "check mode was not saved");
if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/lipsync.png`, fullPage: true });

await browser.close();
if (problems.length) {
  console.error(`LIP SYNC PAGE FAILED:\n- ${problems.join("\n- ")}`);
  process.exit(1);
}
console.log("lip sync page ok");
