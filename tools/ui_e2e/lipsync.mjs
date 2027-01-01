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
const text = (await page.textContent("#ls-result")) || "";
for (const part of ["No single value fits both", "114 ms late", "104 to 124 ms late", "audio-delay=-0.054", "only while this plays"]) check(text.includes(part), `the result does not say "${part}"`);
check(/Starts: 104 ms late, 124 ms late/.test((await page.textContent("#ls-history")) || ""), "the measurement is not listed");
if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/lipsync.png`, fullPage: true });

await browser.close();
if (problems.length) {
  console.error(`LIP SYNC PAGE FAILED:\n- ${problems.join("\n- ")}`);
  process.exit(1);
}
console.log("lip sync page ok");
