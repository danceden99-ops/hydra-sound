import { chromium } from "playwright-core";
// v2 features ported from the retired classic interface (input controls, DBA actions and filter package,
// Room EQ preview, USB safety banner, CamillaDSP inspector, update notices)
// against a live backend with a few API responses mocked. Usage: node parity.mjs <base-url>
const BASE = process.argv[2] || "http://localhost:8765";
const b = await chromium.launch({ executablePath: "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const ctx = await b.newContext({ viewport: { width: 1300, height: 900 } });
const p = await ctx.newPage();
const errs = []; p.on("pageerror", e => errs.push(e.message)); p.on("dialog", d => d.accept());
const posts = [];
let routing = false, fwRefresh = 0;
const bad = [];
const expect = (ok, what) => { if (!ok) bad.push(what); };
await p.route("**/api/audio/capture-devices", r => r.fulfill({ json: { devices: [{ alsa_device: "hw:2,0", description: "Scarlett Solo USB", input_kind: "analog", usb_serial: "x" }] } }));
await p.route("**/api/inputs/usb/status", r => r.fulfill({ json: { enabled: true, hardware_present: true, routing, mode: routing ? "relay_bypass" : "", capture_device: "hw:2,0", sample_rate: 96000, bit_depth: 24, aes67_tx: routing ? { running: true, packets_sent: 4242 } : null, detected_device: "Scarlett Solo USB", detected_kind: "analog" } }));
await p.route("**/api/inputs/usb/toggle", async r => { const j = r.request().postDataJSON(); posts.push(["toggle", j]); routing = j.active; r.fulfill({ json: { status: "ok", routing } }); });
await p.route("**/api/dba/confidence-test", r => { posts.push(["conf"]); r.fulfill({ json: { ok: true, verdict: "PASS", target_ip: "192.168.121.112", target_port: 8000, checks: [{ status: "PASS", name: "RTT", detail: "0.8 ms" }] } }); });
await p.route("**/api/dba/clear", r => { posts.push(["clear"]); r.fulfill({ json: { ok: true } }); });
await p.route("**/api/dba/apply", r => { posts.push(["apply"]); r.fulfill({ json: { ok: true, slave: { ok: true } } }); });
await p.route("**/api/v2/config", async r => { const res = await r.fetch(); const j = await res.json(); j.system.node_role = "master"; r.fulfill({ response: res, json: j }); });
await p.route("**/api/dba/status", r => r.fulfill({ json: { node_role: "master", ptp: { status: { lock_state: "MASTER_GM", running: true } }, dba: { paired_slave_ip: "192.168.121.112", absorption_trim_db: 0 }, slave_health: { online: true }, discovered_nodes: [] } }));
await p.route("**/api/audio/camilladsp/inspect", r => r.fulfill({ json: { ok: true, running: true, source: "alsa_cdsp", dsp_active: true, dba_enabled: true, eq_active: false, volume_mode: "software", volume_percent: 40, volume_muted: false, resample_enabled: false, devices: { samplerate: 96000, playback_format: "S32LE", playback_device: "hw:2,0", enable_rate_adjust: false }, filters: [{ name: "dba_delay", type: "Delay", detail: "105.45 ms" }, { name: "dba_lpf", type: "BiquadCombo", detail: "LR4 lowpass 50 Hz" }] } }));
await p.route("**/api/modules/vban-upstream", r => r.fulfill({ json: { newer_available: true, repo: "quiniouben/vban", latest_version: "v9.9", reviewed_version: "v1.0" } }));
await p.route("**/api/system/firmware**", r => { if (r.request().url().includes("refresh=true")) fwRefresh++; r.fulfill({ json: { supported: true, status: "up to date", model: "Pi 5", current: "a", latest: "a", update_available: false } }); });

// 1 sources
await p.goto(`${BASE}/v2/#/configure/sources`); await p.waitForSelector("#add-source-select");
await p.selectOption("#add-source-select", "usb_input");
await p.waitForSelector("#usb-in-toggle");
expect((await p.innerText("#usb-in-toggle")) === "Activate Input (Override)", "usb: activate button label");
await p.waitForFunction(() => document.querySelector("#usb-in-status")?.textContent);
expect(/detected: Scarlett/.test(await p.innerText("#usb-in-status")), "usb: idle status text");
expect(await p.$eval('select option[value="spdif"]', o => o.disabled), "usb: S/PDIF disabled on analog-only device");
await p.click("#usb-in-toggle"); await p.waitForFunction(() => /Release/.test(document.querySelector("#usb-in-toggle")?.textContent));
expect(/4242 packets/.test(await p.innerText("#usb-in-status")) && posts.some(x => x[0] === "toggle" && x[1].active === true), "usb: toggle posts active:true and shows the AES67 TX counter");
await p.click("#usb-in-refresh");
// 2 network
await p.goto(`${BASE}/v2/#/configure/network`); await p.waitForSelector("#dba-confidence", { timeout: 15000 });
await p.click("#dba-confidence"); await p.waitForSelector("#dba-verdict");
expect(/PASS/.test(await p.innerText("#dba-action-out")), "dba: confidence verdict shown");
expect((await p.getAttribute("#dba-package", "href")) === "/api/dba/package", "dba: filter package download link");
await p.click("#dba-apply"); await p.click("#dba-clear"); await p.waitForTimeout(300);
expect(["conf", "apply", "clear"].every(k => posts.some(x => x[0] === k)), "dba: confidence/apply/clear all posted");
// 3 room eq
await p.goto(`${BASE}/v2/#/calibrate/room-eq`); await p.waitForSelector("#tab-presets");
await p.click("#tab-presets"); await p.click("#eq-new"); await p.click("#eq-add-band"); await p.waitForSelector("#eq-preview svg polyline", { timeout: 8000 });
expect((await p.$$eval("#eq-preview polyline", e => e.length)) >= 2, "room eq: preview chart drawn");
// 4 usb banner
await p.goto(`${BASE}/v2/#/listen/flow`); await p.waitForSelector("#conn");
await p.evaluate(async () => { const s = await import("/v2/core/store.js"); s.setStatus({ ...(s.state.status || {}), usb_safety_muted: true }); });
await p.waitForSelector("#usb-safety-confirm", { timeout: 3000 });
// 5 logs & health: CamillaDSP inspector
await p.goto(`${BASE}/v2/#/maintain/logs`); await p.waitForSelector("#cdsp-inspect");
await p.click("#cdsp-inspect"); await p.waitForSelector("#cdsp-filters li", { timeout: 8000 }).catch(() => null);
expect(/105\.45 ms/.test(await p.textContent("#cdsp-inspect-out")) && /DSP active/.test(await p.textContent("#cdsp-inspect-out")), "logs: CamillaDSP inspector lists the loaded filters");
// 6 updates
await p.goto(`${BASE}/v2/#/maintain/updates`); await p.waitForSelector("#fw-recheck", { timeout: 10000 });
expect(await p.waitForSelector("#vban-upstream-note", { timeout: 20000 }).catch(() => null), "updates: VBAN upstream-newer notice");
await p.click("#fw-recheck"); await p.waitForTimeout(500);
expect(fwRefresh === 1, "updates: firmware Check again calls ?refresh=true");
expect(!errs.length, `page errors: ${errs.join(" | ")}`);
await b.close();
if (bad.length) { console.error(`PARITY FAILED:\n- ${bad.join("\n- ")}`); process.exit(1); }
console.log("parity ok");
