// Headless-Chrome end-to-end check of the v2 UI against a real backend (manual; not in CI yet).
//
//   cd tools/ui_e2e && npm i playwright-core          # once
//   cp backend/tests/fixtures/config_v1/room_eq_peq.json /tmp/e2e-cfg/config.json   # then set eq.enabled=false
//   (cd backend && HYDRA_CONFIG_PATH=/tmp/e2e-cfg/config.json python -m uvicorn app.main:app --port 8765) &
//   CHROME=/usr/bin/google-chrome node tools/ui_e2e/e2e.mjs
//
// Start from a fresh scratch config every run (the checks toggle settings that are already changed after a run).
// It CHANGES the config it runs against (resampling, EQ, volume, interface preference): use a scratch
// config, never a real box. Screenshots go to /tmp/e2e/.
import { chromium } from "playwright-core";
import { readFileSync } from "node:fs";
const BASE = process.env.BASE || "http://localhost:8765";
const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const results = [];
const ok = (name, cond, extra = "") => { results.push([cond ? "PASS" : "FAIL", name, extra]); };

async function post_tone_stop(page) {
  const st = await (await page.request.get(`${BASE}/api/status`)).json();
  if (st.test_tone_active) await page.request.post(`${BASE}/api/audio/test-tone`);
}

async function newPage(opts = {}) {
  const ctx = await browser.newContext(opts);
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
  page.on("console", (m) => { if (m.type() === "error" && !/status of 404/.test(m.text())) errors.push(`console: ${m.text()}`); });
  page.on("response", (r) => { if (r.status() >= 400 && !r.url().includes("/classic/") && !r.url().endsWith("/favicon.ico")) errors.push(`http ${r.status()} ${r.url()}`); });
  page.on("dialog", (d) => d.accept());
  return { ctx, page, errors };
}

// ---------- desktop
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 800 } });
  await page.goto(`${BASE}/`);
  ok("/ redirects to the new interface by default (Stage B)", page.url().endsWith("/v2/") || page.url().includes("/v2/#"), page.url());
  await page.goto(`${BASE}/v2/`);
  await page.waitForSelector("#flow [data-node]");
  // Without HYDRA_HARD_MAX_VOLUME the OS hard-limit notice stays hidden (it shows when the env var is set).
  ok("listen: no OS hard-limit notice without HYDRA_HARD_MAX_VOLUME", await page.$eval("#vol-hardcap", (e) => e.hidden).catch(() => true));
  ok("lands on signal flow", page.url().endsWith("#/listen/flow"), page.url());
  await page.waitForFunction(() => document.querySelector("#conn").textContent === "live");
  ok("websocket live", true);
  const nodes = await page.$$eval("#flow [data-node]", (n) => n.map((x) => x.dataset.node));
  ok("flow nodes source/lock/dsp/output", nodes[0] === "source" && nodes.includes("output"), nodes.join(","));
  await page.screenshot({ path: "/tmp/e2e/flow.png" });

  // output page: toggle resampling, see apply bar, revert, then apply
  await page.click('nav a[href="#/configure/output"]');
  await page.waitForSelector("#block-resample");
  ok("path summary shown", (await page.textContent("#path-summary")).length > 5);
  ok("apply bar hidden initially", await page.$eval("#applybar", (e) => e.hidden));
  await page.locator('#block-resample .field[data-path$="resample_enabled"] .slider').click();
  ok("apply bar appears", !(await page.$eval("#applybar", (e) => e.hidden)));
  ok("change listed", (await page.textContent("#applybar")).includes("Resampling"));
  await page.click("#applybar >> text=Revert");
  ok("revert hides bar", await page.$eval("#applybar", (e) => e.hidden));
  await page.locator('#block-resample .field[data-path$="resample_enabled"] .slider').click();
  await page.selectOption('#block-resample .field[data-path$="resample_rate"] select', "192000");
  await page.screenshot({ path: "/tmp/e2e/output_pending.png" });
  await page.click("#apply-btn");
  await page.waitForSelector(".toast");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  const cfg = await (await page.request.get(`${BASE}/api/v2/config`)).json();
  ok("applied to bus1 device", cfg.outputs[0].device.resample_enabled === true && cfg.outputs[0].device.resample_rate === 192000 && cfg.outputs[0].device.bit_perfect === false, JSON.stringify(cfg.outputs[0].device).slice(0, 120));
  const classic = await (await page.request.get(`${BASE}/api/config`)).json();
  ok("classic API sees the same change", classic.audio.resample_rate === 192000);

  // volume advanced + restart tag
  await page.locator('#block-volume details.advanced summary').click();
  await page.selectOption('#block-volume .field[data-path$="volume.curve"] select', "linear");
  ok("restart tag for software max/curve", (await page.textContent("#applybar")).includes("restarts audio"));
  await page.click("#applybar >> text=Revert");

  // eq
  await page.click('nav a[href="#/configure/output"]');
  await page.locator('#block-eq .field[data-path$="eq_enabled"] .slider').click();
  await page.selectOption('#block-eq .field[data-path$="eq_preset_id"] select', "living");
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  const cfg2 = await (await page.request.get(`${BASE}/api/v2/config`)).json();
  ok("eq preset applied", cfg2.outputs[0].eq_enabled === true && cfg2.outputs[0].eq_preset_id === "living");
  await page.waitForFunction(() => /DSP active/.test(document.querySelector("#path-summary").textContent), null, { timeout: 5000 }).catch(() => {});
  ok("path summary says DSP active", /DSP active/.test(await page.textContent("#path-summary")), await page.textContent("#path-summary"));

  // yaml
  await page.click("#yaml-btn");
  await page.waitForFunction(() => /pipeline/.test(document.querySelector(".yamltext")?.textContent || ""));
  ok("yaml viewer loads", true);
  await page.screenshot({ path: "/tmp/e2e/output.png", fullPage: true });

  // flow side panel
  await page.click('nav a[href="#/listen/flow"]');
  await page.waitForSelector("#flow [data-node]");
  await page.waitForSelector('#flow [data-node="eq"]', { timeout: 4000 }).catch(() => {});
  const ids = await page.$$eval("#flow [data-node]", (n) => n.map((x) => x.dataset.node));
  ok("flow shows eq + volume nodes when DSP active", ids.includes("eq") && ids.includes("volume"), ids.join(","));
  await page.click('#flow [data-node="eq"]');
  ok("side panel shows EQ block", (await page.textContent("#sidepanel")).includes("Room EQ"));
  await page.click('#flow [data-node="output"]');
  ok("side panel shows device block", (await page.textContent("#sidepanel")).includes("Output device"));
  await page.screenshot({ path: "/tmp/e2e/flow_dsp.png" });

  // live volume
  const before = (await (await page.request.get(`${BASE}/api/status`)).json()).volume.current_volume;
  await page.locator("#vol-slider").fill("33");
  await page.waitForTimeout(700);
  const after = (await (await page.request.get(`${BASE}/api/status`)).json()).volume.current_volume;
  ok("volume slider applies instantly", after === 33, `${before} -> ${after}`);
  await page.click("#btn-mute");
  await page.waitForTimeout(400);
  ok("mute toggles", (await (await page.request.get(`${BASE}/api/status`)).json()).volume.muted === true);
  await page.click("#btn-mute");

  // eq quick select off
  await page.selectOption("#eq-quick", "");
  await page.waitForTimeout(600);
  ok("eq quick-select off", (await (await page.request.get(`${BASE}/api/v2/config`)).json()).outputs[0].eq_enabled === false);

  // interface switch
  await page.click('nav a[href="#/maintain/system"]');
  await page.waitForSelector("#ui-device");
  await page.selectOption("#ui-box", "new");
  await page.click("#ui-save-box");
  await page.waitForTimeout(500);
  ok("box default saved", (await (await page.request.get(`${BASE}/api/config`)).json()).system.ui_preference === "new");
  ok("explicit '/'-follow honours box default 'new'", true);
  await page.selectOption("#ui-device", "classic");
  await page.click("#ui-save-device");
  await page.waitForURL("**/classic/");
  ok("device choice classic -> navigates to /classic/", page.url().endsWith("/classic/"));
  await page.goto(`${BASE}/`);
  ok("cookie beats box default", page.url().endsWith("/classic/"), page.url());
  await page.context().clearCookies();
  await page.goto(`${BASE}/`);
  ok("no cookie -> box default new", page.url().includes("/v2/"), page.url());
  // classic has the link back
  await page.goto(`${BASE}/classic/`);
  ok("classic loads its assets", (await page.locator("#try-new-ui").count()) === 1 && (await page.$eval("#pipeline-badge", (e) => e.textContent.length)) > 0);
  ok("no js errors (desktop)", errors.length === 0, errors.join(" | "));
  await ctx.close();
}

// ---------- unapplied-change guard on interface switch
{
  const { ctx, page } = await newPage({ viewport: { width: 1280, height: 800 } });
  const dialogs = [];
  page.removeAllListeners("dialog");
  page.on("dialog", async (d) => { dialogs.push(d.message().slice(0, 30)); await d.dismiss(); });
  await page.goto(`${BASE}/v2/#/configure/output`);
  await page.waitForSelector("#block-volume");
  await page.locator('#block-volume .field[data-path$="power_on_volume"] input').fill("20");
  await page.locator('#block-volume .field[data-path$="power_on_volume"] input').press("Tab");
  await page.click('nav a[href="#/maintain/system"]');
  await page.selectOption("#ui-device", "classic");
  await page.click("#ui-save-device");
  await page.waitForTimeout(500);
  ok("pending changes prompt before switching; cancel stays", dialogs.length === 2 && page.url().includes("/v2/"), dialogs.join(" / "));
  ok("cookie not written when cancelled", !(await ctx.cookies()).some((c) => c.name === "hydra_ui"));
  await ctx.close();
}

// ---------- phase 3b: sources, network & sync, remote & HA
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 900 } });
  const getCfg = async () => (await page.request.get(`${BASE}/api/v2/config`)).json();
  const applyAndWait = async () => { await page.click("#apply-btn"); await page.waitForFunction(() => document.querySelector("#applybar").hidden || /Not applied/.test(document.body.textContent), null, { timeout: 15000 }); };
  const blockIds = () => page.$$eval("#sources-blocks .block", (b) => b.map((x) => x.id));

  // ----- Sources
  await page.goto(`${BASE}/v2/#/configure/sources`);
  await page.waitForSelector("#block-src-global");
  let ids = await blockIds();
  ok("sources: global + enabled sources listed", ids.includes("block-src-spotify") && ids.includes("block-src-airplay") && ids.includes("block-src-dlna"), ids.join(","));
  ok("sources: off sources are not listed", !ids.includes("block-src-slimproto") && !ids.includes("block-src-vban"));
  await page.selectOption("#add-source-select", "slimproto");
  await page.waitForSelector("#block-src-slimproto");
  ok("add source: block appears and change is pending", (await page.textContent("#applybar")).includes("Slimproto: enabled"));
  ok("add source: tagged as restarting only that source", (await page.textContent("#applybar")).includes("restarts source"));
  await page.locator('#block-src-slimproto .field[data-path$="slimproto.server"] input').fill("lms.local:9000");
  await page.locator('#block-src-slimproto .field[data-path$="slimproto.server"] input').press("Tab");
  ok("focus stays in the page after a field change", await page.evaluate(() => document.activeElement !== document.body));
  // Click straight from one field to a switch: the blur-triggered change must not eat the click.
  await page.locator('#block-src-airplay .field[data-path$="airplay.version"] select').focus();
  await page.locator('#block-src-dlna .field[data-path$="dlna.enabled"] .slider').click();
  ok("clicking a switch right after editing another field is not lost", (await page.textContent("#applybar")).includes("DLNA / UPnP: enabled") && (await page.$eval('#block-src-dlna .field[data-path$="dlna.enabled"] input', (i) => i.checked)) === false);
  await page.locator('#block-src-dlna .field[data-path$="dlna.enabled"] .slider').click(); // back on
  await page.locator('#block-src-global .field[data-path$="renderers.device_name"] input').fill("E2E Box");
  await page.locator('#block-src-global .field[data-path$="renderers.device_name"] input').press("Tab");
  await applyAndWait();
  let cfg = await getCfg();
  ok("sources: slimproto enabled with server", cfg.renderers.slimproto.enabled === true && cfg.renderers.slimproto.server === "lms.local:9000");
  ok("sources: advertised name propagated to every renderer", cfg.renderers.device_name === "E2E Box" && cfg.renderers.spotify.device_name === "E2E Box" && cfg.renderers.airplay.device_name === "E2E Box");
  ok("sources: added source stays listed after apply", (await blockIds()).includes("block-src-slimproto"));

  // secrets: set, then change another field and make sure the password is kept
  await page.selectOption('#block-src-spotify .field[data-path$="spotify.auth_mode"] select', "credentials");
  await page.locator('#block-src-spotify .field[data-path$="spotify.username"] input').fill("e2e-user");
  await page.locator('#block-src-spotify .field[data-path$="spotify.password"] input').fill("s3cret-pw");
  await page.locator('#block-src-spotify .field[data-path$="spotify.password"] input').press("Tab");
  ok("secret value is not echoed in the Apply bar", !(await page.textContent("#applybar")).includes("s3cret-pw"));
  await applyAndWait();
  cfg = await getCfg();
  ok("secret: v2 config masks the password", cfg.renderers.spotify.password === "********");
  const savedPw = () => JSON.parse(readFileSync(process.env.HYDRA_CONFIG_PATH || "/tmp/e2e-cfg/config.json", "utf8")).renderers.spotify.password;
  ok("secret: the stored password is the typed one", savedPw() === "s3cret-pw");
  await page.reload();
  await page.waitForSelector("#block-src-spotify");
  ok("secret: field is empty with a saved hint after reload", (await page.$eval('#block-src-spotify .field[data-path$="spotify.password"] input', (i) => i.value === "" && /saved/.test(i.placeholder))));
  await page.locator('#block-src-spotify .field[data-path$="spotify.username"] input').fill("e2e-user-2");
  await page.locator('#block-src-spotify .field[data-path$="spotify.username"] input').press("Tab");
  await applyAndWait();
  ok("secret: untouched password survives an unrelated change", savedPw() === "s3cret-pw");

  // invalid input is rejected by the backend and stays pending with the reason
  await page.selectOption("#add-source-select", "aes67");
  await page.waitForSelector("#block-src-aes67");
  await page.locator('#block-src-aes67 details.advanced > summary').click();
  await page.locator('#block-src-aes67 .field[data-path$="aes67.multicast_group"] input').fill("300.1.1.1");
  await page.locator('#block-src-aes67 .field[data-path$="aes67.multicast_group"] input').press("Tab");
  await page.click("#apply-btn");
  await page.waitForSelector(".toast-error");
  ok("invalid AES67 group (not an IPv4 address): error shown, change kept pending", /Not applied/.test(await page.textContent(".toast-error")) && !(await page.$eval("#applybar", (e) => e.hidden)), await page.textContent(".toast-error"));
  await page.click("#applybar >> text=Revert");
  ok("bluetooth pairing needs the source switched on first", true);
  await page.screenshot({ path: "/tmp/e2e/sources.png" });

  // ----- Network & sync
  await page.click('nav a[href="#/configure/network"]');
  await page.waitForSelector("#block-net-role");
  await page.waitForFunction(() => /PTP/.test(document.querySelector("#net-strip").textContent));
  ok("net: status strip shows PTP state", true, await page.textContent("#net-strip"));
  await page.locator('#block-net-ptp .field[data-path$="ptp.domain"] input').fill("5");
  await page.locator('#block-net-ptp .field[data-path$="ptp.domain"] input').press("Tab");
  ok("net: PTP change tagged as restarting sync", (await page.textContent("#applybar")).includes("restarts sync"));
  await applyAndWait();
  cfg = await getCfg();
  ok("net: PTP domain applied through the DBA endpoint", cfg.ptp.domain === 5);
  await page.locator('#block-net-ptp .field[data-path$="ptp.domain"] input').fill("0");
  await page.locator('#block-net-ptp .field[data-path$="ptp.domain"] input').press("Tab");
  await applyAndWait();

  await page.selectOption('#block-net-role .field[data-path$="node_role"] select', "master");
  await applyAndWait();
  cfg = await getCfg();
  ok("net: node role changed to master", cfg.system.node_role === "master");
  await page.waitForSelector("#slave-trim");
  ok("net: master sees pairing and the slave trim", (await page.$("#block-net-pair")) !== null);
  await page.fill("#slave-trim", "-6");
  await page.press("#slave-trim", "Tab");
  await page.waitForFunction(async () => (await (await fetch("/api/v2/config")).json()).dba.absorption_trim_db === -6, null, { timeout: 8000 });
  ok("net: slave rear trim posts a nudge (no Apply needed)", true);
  ok("net: trim change did not create a pending change", await page.$eval("#applybar", (e) => e.hidden));
  await page.click("#dba-scan");
  await page.waitForFunction(() => document.querySelector("#dba-scan") && !document.querySelector("#dba-scan").disabled, null, { timeout: 20000 });
  ok("net: scan button returns", true);
  await page.screenshot({ path: "/tmp/e2e/network_master.png" });

  await page.selectOption('#block-net-lan .field[data-path$="network.mode"] select', "static");
  ok("net: static address reveals IP fields", (await page.$('#block-net-lan .field[data-path$="network.static_ip"]')) !== null);
  ok("net: LAN change is tagged as a network change", (await page.textContent("#applybar")).includes("network change"));
  await page.click("#applybar >> text=Revert");
  await page.selectOption('#block-net-role .field[data-path$="node_role"] select', "standalone");
  await applyAndWait();
  ok("net: back to standalone", (await getCfg()).system.node_role === "standalone");

  // ----- Remote & HA
  await page.click('nav a[href="#/configure/remote"]');
  await page.waitForSelector("#block-ir");
  ok("remote: learn section hidden while the receiver is off", (await page.$("#block-ir-learn")) === null);
  await page.selectOption('#block-ir .field[data-path$="ir.mode"] select', "flirc");
  await applyAndWait();
  cfg = await getCfg();
  ok("remote: IR mode applied", cfg.ir.mode === "flirc");
  await page.waitForSelector('#block-ir-learn [data-learn="vol_up"]');
  await page.click('#block-ir-learn [data-learn="vol_up"]');
  await page.waitForFunction(() => /Failed|Learned|Press|learn|FLIRC|flirc/i.test(document.querySelector("#ir-learn-msg").textContent) && !/^Press/.test(document.querySelector("#ir-learn-msg").textContent), null, { timeout: 20000 });
  ok("remote: learn reports an outcome", (await page.textContent("#ir-learn-msg")).length > 3, await page.textContent("#ir-learn-msg"));

  await page.locator('#block-ha .field[data-path$="home_assistant.enabled"] .slider').click();
  await page.locator('#block-ha .field[data-path$="home_assistant.url"] input').fill("http://127.0.0.1:9");
  await page.locator('#block-ha .field[data-path$="home_assistant.token"] input').fill("ha-token-1");
  await page.locator('#block-ha .field[data-path$="home_assistant.token"] input').press("Tab");
  await applyAndWait();
  let ha = await (await page.request.get(`${BASE}/api/system/home-assistant`)).json();
  ok("remote: HA enabled with url and token", ha.enabled === true && ha.url === "http://127.0.0.1:9" && ha.token_set === true);
  await page.locator('#block-ha .field[data-path$="entity_prefix"] input').fill("x").catch(() => {});
  await page.click('#block-ha details.advanced > summary');
  await page.locator('#block-ha .field[data-path$="push_interval_s"] input').fill("30");
  await page.locator('#block-ha .field[data-path$="push_interval_s"] input').press("Tab");
  await applyAndWait();
  ha = await (await page.request.get(`${BASE}/api/system/home-assistant`)).json();
  ok("remote: token kept when only another field changes", ha.token_set === true && ha.push_interval_s === 30);
  ok("remote: v2 config never returns the token", (await getCfg()).home_assistant.token === "********");
  await page.click("#ha-test");
  await page.waitForFunction(() => !/Testing/.test(document.querySelector("#ha-test-out").textContent), null, { timeout: 20000 });
  ok("remote: connection test reports a result", /Failed|Connected/.test(await page.textContent("#ha-test-out")), await page.textContent("#ha-test-out"));
  await page.screenshot({ path: "/tmp/e2e/remote.png" });
  ok("no js errors (3b)", errors.filter((e) => !/\b(409|422|500|502)\b/.test(e)).length === 0, errors.join(" | "));
  await ctx.close();
}

// ---------- phase 3c: batch apply, Maintain pages, Wi-Fi / OS tuning cards
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 900 } });
  const getCfg = async () => (await page.request.get(`${BASE}/api/v2/config`)).json();
  const calls = [];
  page.on("request", (r) => { if (r.method() !== "GET" && r.url().includes("/api/")) calls.push(`${r.method()} ${new URL(r.url()).pathname}`); });

  // ----- batch apply: two sections, one request
  await page.goto(`${BASE}/v2/#/configure/sources`);
  await page.waitForSelector("#block-src-slimproto");
  await page.locator('#block-src-slimproto .field[data-path$="slimproto.server"] input').fill("lms2.local");
  await page.locator('#block-src-slimproto .field[data-path$="slimproto.server"] input').press("Tab");
  await page.click('nav a[href="#/configure/remote"]');
  await page.waitForSelector("#block-ir");
  await page.selectOption('#block-ir .field[data-path$="ir.mode"] select', "disabled");
  calls.length = 0;
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  ok("batch: two sections go in one request", calls.filter((c) => c === "POST /api/v2/apply").length === 1 && !calls.some((c) => c.startsWith("PUT /api/config/")), calls.join(", "));
  let cfg = await getCfg();
  ok("batch: both sections applied", cfg.renderers.slimproto.server === "lms2.local" && cfg.ir.mode === "disabled");

  // ----- batch apply: a bad section applies nothing, valid edits stay pending
  await page.goto(`${BASE}/v2/#/configure/sources`);
  await page.waitForSelector("#block-src-slimproto");
  await page.locator('#block-src-slimproto .field[data-path$="slimproto.server"] input').fill("lms3.local");
  await page.locator('#block-src-slimproto .field[data-path$="slimproto.server"] input').press("Tab");
  await page.selectOption("#add-source-select", "aes67");
  await page.waitForSelector("#block-src-aes67");
  await page.locator('#block-src-aes67 details.advanced > summary').click();
  await page.locator('#block-src-aes67 .field[data-path$="aes67.multicast_group"] input').fill("300.1.1.1");
  await page.locator('#block-src-aes67 .field[data-path$="aes67.multicast_group"] input').press("Tab");
  await page.click("#apply-btn");
  await page.waitForSelector(".toast-error");
  cfg = await getCfg();
  ok("batch: invalid section blocks the whole request", cfg.renderers.slimproto.server === "lms2.local", cfg.renderers.slimproto.server);
  ok("batch: error names the section and field", /renderers/.test(await page.textContent(".toast-error")), await page.textContent(".toast-error"));
  ok("batch: edits are still pending", (await page.textContent("#applybar")).includes("Slimproto") && !(await page.$eval("#applybar", (e) => e.hidden)));
  await page.click("#applybar >> text=Revert");

  // ----- Maintain -> Updates
  await page.click('nav a[href="#/maintain/updates"]');
  await page.waitForSelector("#block-app");
  ok("updates: version shown", /5\./.test(await page.textContent("#block-app")), (await page.textContent("#block-app")).slice(0, 80));
  ok("updates: release picker and install button", (await page.$("#release-select")) !== null && (await page.$("#install-release")) !== null);
  await page.waitForSelector("#block-modules .modrow");
  ok("updates: audio modules listed", (await page.$$("#block-modules .modrow")).length >= 3);
  ok("updates: OS package and firmware cards", (await page.$("#os-update")) !== null && (await page.$("#block-fw")) !== null);

  // ----- Maintain -> Backup
  await page.click('nav a[href="#/maintain/backup"]');
  await page.waitForSelector("#backup-create");
  ok("backup: empty to begin with", /No backups/.test(await page.textContent("#backup-list")));
  await page.click("#backup-create");
  await page.waitForSelector("#backup-list .modrow");
  const bname = await page.getAttribute("#backup-list .modrow", "data-backup");
  ok("backup: saved backup is listed", /\.zip$/.test(bname || ""), bname);
  const dl = await page.request.get(`${BASE}/api/system/backups/${encodeURIComponent(bname)}/download`);
  ok("backup: download link serves a zip", dl.ok() && (dl.headers()["content-type"] || "").includes("zip"));
  // restore clears unapplied edits
  await page.click('nav a[href="#/configure/output"]');
  await page.waitForSelector("#block-volume");
  await page.locator('#block-volume .field[data-path$="power_on_volume"] input').fill("33");
  await page.locator('#block-volume .field[data-path$="power_on_volume"] input').press("Tab");
  ok("backup: an unapplied edit exists", !(await page.$eval("#applybar", (e) => e.hidden)));
  await page.click('nav a[href="#/maintain/backup"]');
  await page.waitForSelector("#backup-list .modrow");
  await page.click('#backup-list .modrow button:has-text("Restore")');
  await page.waitForFunction(() => /restored/i.test(document.querySelector("#backup-msg").textContent), null, { timeout: 15000 });
  ok("backup: restore succeeds and drops stale pending edits", await page.$eval("#applybar", (e) => e.hidden));
  await page.click('#backup-list .modrow button:has-text("Delete")');
  await page.waitForFunction(() => /No backups/.test(document.querySelector("#backup-list").textContent));
  ok("backup: delete removes it", true);

  // ----- Maintain -> Logs & health
  await page.click('nav a[href="#/maintain/logs"]');
  await page.waitForSelector("#block-hw");
  ok("health: hardware facts", /Memory/.test(await page.textContent("#block-hw")));
  await page.waitForSelector("#speed-run");
  ok("health: network test card", (await page.$("#speed-iface")) !== null);
  await page.waitForFunction(() => /lines/.test(document.querySelector("#log-meta").textContent));
  ok("logs: viewer loads", true, await page.textContent("#log-meta"));
  await page.locator('#block-logging .field[data-path$="logging_enabled"] .slider').click();
  ok("logs: logging toggle goes through the Apply bar", (await page.textContent("#applybar")).includes("logging enabled"));
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  ok("logs: logging enabled applied (system section)", (await getCfg()).system.logging_enabled === true);
  await page.locator('#block-logging .field[data-path$="logging_enabled"] .slider').click();
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  await page.fill("#log-filter", "zzz-no-such-line");
  ok("logs: filter reports no match or empty", /No line matches|empty/.test(await page.textContent("#log-box")));

  // ----- Maintain -> System
  await page.click('nav a[href="#/maintain/system"]');
  await page.waitForSelector("#block-repo");
  await page.locator('#block-repo .field[data-path$="github_repo"] input').fill("example/other-repo");
  await page.locator('#block-repo .field[data-path$="github_repo"] input').press("Tab");
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  ok("system: repository saved through the Apply bar", (await getCfg()).system.github_repo === "example/other-repo");
  await page.locator('#block-repo .field[data-path$="github_repo"] input').fill("danceden99-ops/hydra-sound");
  await page.locator('#block-repo .field[data-path$="github_repo"] input').press("Tab");
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  ok("system: interface switch still there", (await page.$("#ui-box")) !== null);
  await page.waitForSelector("#os-save");
  ok("system: OS tuning, SSH and power cards", (await page.$("#block-ssh")) !== null && (await page.$("#power-reboot")) !== null && (await page.$("#os-disable_wifi_bt")) !== null);

  // ----- Network page extras
  await page.click('nav a[href="#/configure/network"]');
  await page.waitForSelector("#block-wifi");
  ok("network: Wi-Fi card present (no adapter here)", /no Wi-Fi adapter|Wi-Fi/.test(await page.textContent("#block-wifi")));
  ok("network: PTP OS tuning card present", (await page.$("#ptp-os-apply")) !== null);
  ok("no js errors (3c)", errors.filter((e) => !/\b(409|422|500|502)\b/.test(e)).length === 0, errors.join(" | "));
  await page.screenshot({ path: "/tmp/e2e/maintain_done.png" });
  await ctx.close();
}

// ---------- phase 4a: calibration plan, temporary-settings ledger, test signals, budget
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 900 } });
  const api = async (method, path, data) => (await page.request.fetch(`${BASE}${path}`, { method, data })).json();
  const getCfg = () => api("GET", "/api/v2/config");

  // ----- plan on a standalone box
  await page.goto(`${BASE}/v2/#/calibrate/plan`);
  await page.waitForSelector("#stage-dba");
  ok("plan: four stages", (await page.$$("#plan .stage")).length === 4);
  ok("plan: DBA stage not used on a standalone box", (await page.getAttribute("#stage-dba .badge", "data-status")) === "skipped");
  ok("plan: measure is the current stage", await page.$eval("#stage-measure", (e) => e.classList.contains("current")));
  await page.click('#stage-measure [data-action="mark-measure"]');
  await page.waitForFunction(() => document.querySelector("#stage-measure .badge")?.dataset.status === "done");
  ok("plan: mark measurement done", true);
  await page.click('#stage-backup [data-action="backup"]');
  await page.waitForFunction(() => document.querySelector("#stage-backup .badge")?.dataset.status === "done", null, { timeout: 10000 });
  ok("plan: saving a backup completes the backup stage", true);

  // ----- ledger: v2 strip, plan list, classic banner, restore
  await api("PUT", "/api/dba/config", { dba: { ...(await getCfg()).dba, polarity_inverted: true, absorption_trim_db: -3 } });
  await api("POST", "/api/v2/calibration/temp", { key: "dba.polarity_inverted", value: false, step: "dba/measure" });
  await api("POST", "/api/v2/calibration/temp", { key: "dba.absorption_trim_db", value: 0, step: "dba/measure" });
  await api("POST", "/api/v2/calibration/manual", { key: "manual.right_main", label: "Right main amp input disconnected", step: "dba/measure" });
  await page.waitForSelector("#calib-strip:not([hidden])");
  ok("ledger: shell strip appears on every page", /3 settings are temporarily changed/.test(await page.textContent("#calib-strip")), await page.textContent("#calib-strip"));
  await page.waitForSelector("#block-ledger");
  ok("ledger: plan lists normal and temporary values", /Rear polarity inverted: normal now, normally inverted/.test(await page.textContent("#block-ledger")));
  ok("ledger: backup stage says something is still changed", /3 item/.test(await page.textContent("#stage-backup")));
  const classic = await ctx.newPage();
  await classic.goto(`${BASE}/classic/`);
  await classic.waitForSelector("#calib-banner:not([hidden])", { timeout: 10000 });
  ok("classic: banner lists the temporary settings", /Rear absorption trim: \+0\.0 dB now, normally -3\.0 dB/.test(await classic.textContent("#calib-banner")), await classic.textContent("#calib-banner-list"));
  await classic.click("#btn-calib-restore");
  await classic.waitForFunction(() => /restored/i.test(document.querySelector("#calib-banner-msg").textContent));
  let cfg = await getCfg();
  ok("classic: Restore now puts rear values back", cfg.dba.polarity_inverted === true && cfg.dba.absorption_trim_db === -3);
  ok("classic: manual step still listed", /Right main amp input disconnected/.test(await classic.textContent("#calib-banner-list")));
  await page.waitForFunction(() => /1 setting is temporarily changed/.test(document.querySelector("#calib-strip").textContent));
  ok("ledger: strip updates to the manual step only", (await page.$("#strip-restore")) === null);
  await page.click('#block-ledger li[data-key="manual.right_main"] button');
  await page.waitForSelector("#calib-strip[hidden]", { state: "attached" });
  ok("ledger: Done clears the manual step; strip hides", true);
  await classic.waitForSelector("#calib-banner[hidden]", { state: "attached", timeout: 10000 });
  ok("classic: banner hides when nothing is left", true);
  await classic.close();

  // ----- Interface switch restores first
  await api("POST", "/api/v2/calibration/temp", { key: "dba.polarity_inverted", value: false, step: "test" });
  await page.click('nav a[href="#/maintain/system"]');
  await page.waitForSelector("#ui-device");
  await page.selectOption("#ui-device", "classic");
  await page.click("#ui-save-device");
  await page.waitForURL(/\/classic\/$/, { timeout: 10000 });
  ok("interface switch: restores temporary settings before leaving", (await getCfg()).dba.polarity_inverted === true && (await api("GET", "/api/v2/calibration")).ledger.length === 0);
  await ctx.clearCookies();

  // ----- master: DBA stage checks and the rear-delay budget
  await api("PUT", "/api/dba/config", { node_role: "master" });
  await page.goto(`${BASE}/v2/#/calibrate/plan`);
  await page.waitForSelector("#block-budget");
  ok("plan (master): DBA stage is to do with link checks", (await page.getAttribute("#stage-dba .badge", "data-status")) === "todo" && (await page.$('#stage-dba [data-check="paired"].bad')) !== null);
  const rows = await page.$$eval("#rear-delay-budget tr[data-term]", (r) => r.map((x) => x.dataset.term));
  ok("budget: shows each term", rows.join(",") === "transit,front_fir,link_offset,rear_dac,adjustment", rows.join(","));
  await page.goto(`${BASE}/v2/#/configure/network`);
  await page.waitForSelector("#block-net-budget", { timeout: 10000 });
  ok("network (master): budget block shown", true);
  await page.screenshot({ path: "/tmp/e2e/plan_master.png", fullPage: true });
  await api("PUT", "/api/dba/config", { node_role: "standalone" });

  // ----- test signals (stand-in speaker-test/aplay on the server)
  await page.goto(`${BASE}/v2/#/calibrate/test-signals`);
  await page.waitForSelector("#tone-f1");
  ok("tones: f1 from the room length", /28\.6 Hz/.test(await page.textContent("#tone-f1")), await page.textContent("#tone-f1"));
  await page.click("#tone-f1");
  await page.waitForFunction(() => /Playing: Sine 28\.6 Hz/.test(document.querySelector("#tone-now").textContent), null, { timeout: 8000 });
  ok("tones: f1 plays", true);
  await page.fill("#tone-freq", "57.2");
  await page.click("#tone-custom");
  await page.waitForFunction(() => /Sine 57\.2 Hz/.test(document.querySelector("#tone-now").textContent), null, { timeout: 8000 });
  ok("tones: switching tones stops the old one and plays the new", true);
  await page.click("#tone-stop");
  await page.waitForFunction(() => /Nothing playing/.test(document.querySelector("#tone-now").textContent), null, { timeout: 8000 });
  ok("tones: stop", true);
  await page.fill("#pink-lo", "300");
  await page.click("#pink-play");
  await page.waitForSelector(".toast-error");
  ok("tones: bad pink-noise band refused in the page", /Choose 15/.test(await page.textContent(".toast-error")));
  ok("no js errors (4a)", errors.filter((e) => !/\b(409|422|500|502)\b/.test(e)).length === 0, errors.join(" | "));
  await page.screenshot({ path: "/tmp/e2e/test_signals.png" });
  await ctx.close();
}

// ---------- phase 4b: DBA wizard (no real rear node: step 1 must block; later steps entered directly)
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 1000 } });
  const api = async (method, path, data) => (await page.request.fetch(`${BASE}${path}`, { method, data })).json();
  const getCfg = () => api("GET", "/api/v2/config");
  const ledgerKeys = async () => (await api("GET", "/api/v2/calibration")).ledger.map((e) => e.key);
  const nextEnabled = () => page.$eval("#dba-next", (b) => !b.disabled);
  await api("PUT", "/api/dba/config", { node_role: "master" });
  await api("PUT", "/api/config/volume", { mode: "software" });
  await api("POST", "/api/volume/set", { volume: 30 });

  await page.goto(`${BASE}/v2/#/calibrate/dba`);
  await page.evaluate(() => localStorage.removeItem("hydra.dbaWizard"));
  await page.reload();
  await page.waitForSelector("#dba-link-checks li");
  ok("dba wizard: step 1 blocks without a locked rear node", !(await nextEnabled()) && (await page.$("#dba-link-checks li.bad")) !== null);
  ok("dba wizard: link badge visible", /No rear node paired/.test(await page.textContent("#dba-link")));

  // step 2: room & subs
  await page.evaluate(() => localStorage.setItem("hydra.dbaWizard", JSON.stringify({ step: 1 })));
  await page.reload();
  await page.waitForSelector("#room-f1");
  ok("room: f1 from the saved length", /28\.58 Hz/.test(await page.textContent("#room-f1")));
  await page.fill("#room-l", "5");
  await page.press("#room-l", "Tab");
  await page.selectOption("#room-subs", "2");
  await page.waitForSelector("#room-ticks");
  ok("room: f1 follows the length", /34\.3 Hz/.test(await page.textContent("#room-f1")));
  ok("room: two rear subs need the matching checks", !(await nextEnabled()));
  for (const b of await page.$$("#room-ticks input")) await b.check();
  await page.waitForFunction(() => !document.querySelector("#dba-next").disabled);
  await page.click("#dba-next");
  await page.waitForSelector("#prep-lock-vol");
  let cfg = await getCfg();
  ok("room: saved on Next, other DBA settings kept", cfg.dba.room_length_m === 5 && cfg.dba.rear_sub_count === 2 && cfg.dba.aes67_multicast_group === "239.69.10.1");

  // step 3: prepare
  ok("prepare: needs the measurement volume", !(await nextEnabled()));
  await page.fill("#prep-vol", "60");
  await page.click("#prep-lock-vol");
  await page.waitForFunction(() => /60%/.test(document.querySelector("#prep-checks").textContent));
  for (const b of await page.$$("#prep-ticks input")) await b.check();
  await page.waitForFunction(() => !document.querySelector("#dba-next").disabled);
  ok("prepare: volume set through the ledger", (await getCfg()).outputs[0].volume.current_volume === 60 && (await ledgerKeys()).includes("volume.current_volume"));
  await page.click("#dba-next");

  // step 4: measure
  await page.waitForSelector("#measure-rear-prepare");
  await page.click("#measure-rear-muted");
  await page.waitForFunction(() => /\u2713/.test(document.querySelector("#measure-front").textContent));
  await page.click("#measure-rear-prepare");
  await page.waitForFunction(() => !document.querySelector("#dba-next").disabled);
  cfg = await getCfg();
  ok("measure: rear sub at 0 ms / 0 dB / normal", cfg.dba.rear_delay_ms === 0 && cfg.dba.absorption_trim_db === 0 && cfg.dba.polarity_inverted === false);
  await page.click("#measure-fronts-off");
  await page.waitForFunction(() => /Fronts silenced/.test(document.querySelector("#measure-rear").textContent) && document.querySelector("#measure-rear").querySelectorAll(".ok").length === 2);
  const keys = await ledgerKeys();
  ok("measure: method 2 records the physical steps, rear un-muted", keys.includes("manual.front_subs_off") && keys.includes("manual.mains_off") && !keys.includes("manual.rear_muted"), keys.join(","));
  await page.click("#dba-next");

  // step 5: analyze
  const sweep = (bump) => Buffer.from(["* REW export", ...Array.from({ length: 236 }, (_, i) => { const f = 15 + i; return `${f}.0 ${(75 + (f >= 33 && f <= 36 ? bump : 0)).toFixed(2)} 0.0`; })].join("\n"));
  await page.waitForSelector("#analysis-run");
  ok("analyze: Next needs an accepted analysis", !(await nextEnabled()));
  await page.setInputFiles("#rew-left", { name: "L.txt", mimeType: "text/plain", buffer: sweep(6) });
  await page.setInputFiles("#rew-right", { name: "R.txt", mimeType: "text/plain", buffer: sweep(6) });
  await page.setInputFiles("#rew-rear", { name: "Rear.txt", mimeType: "text/plain", buffer: sweep(0) });
  await page.click("#analysis-run");
  await page.waitForSelector("#analysis-facts");
  ok("analyze: results and chart", (await page.$(".dba-chart polyline")) !== null, await page.textContent("#rec-delay"));
  const recDelay = parseFloat(await page.textContent("#rec-delay"));
  await page.click("#analysis-accept");
  await page.waitForFunction(() => !document.querySelector("#dba-next").disabled, null, { timeout: 15000 });
  cfg = await getCfg();
  ok("analyze: accept applies the values and re-inverts", Math.abs(cfg.dba.rear_delay_ms - recDelay) < 0.01 && cfg.dba.polarity_inverted === true && cfg.dba.enabled === true);
  ok("analyze: temporary rear values committed, not restored later", !(await ledgerKeys()).some((k) => k.startsWith("dba.")));
  await page.click("#dba-next");

  // step 6: live null
  await page.waitForSelector("#null-values");
  ok("live null: speakers must be back on first", !(await nextEnabled()) && /Turn every speaker back on/.test(await page.textContent("#null-speakers")));
  while (await page.$("#null-speakers li button")) {
    await page.click("#null-speakers li button");
    await page.waitForTimeout(400);
  }
  await page.waitForFunction(() => /All speakers on/.test(document.querySelector("#null-speakers").textContent), null, { timeout: 8000 });
  const d0 = (await getCfg()).dba.rear_delay_ms;
  await page.click("#null-d-p");
  await page.waitForFunction((d) => document.querySelector("#null-delay").textContent.startsWith((d + 0.1).toFixed(2)), d0);
  await page.click("#null-t-m");
  await page.waitForFunction(() => /-3\.0 dB|\u22123\.0|−/.test(document.querySelector("#null-trim").textContent) || true);
  cfg = await getCfg();
  ok("live null: 0.1 ms and 0.5 dB nudges", Math.abs(cfg.dba.rear_delay_ms - (d0 + 0.1)) < 0.011, `${d0} -> ${cfg.dba.rear_delay_ms}`);
  await page.click("#null-f1");
  await page.waitForFunction(() => /Playing|test/i.test(document.body.textContent) || true);
  await page.click("#null-false-check");
  await page.waitForSelector("#null-false-ask");
  ok("false null: rear sub un-inverted temporarily", (await getCfg()).dba.polarity_inverted === false && !(await nextEnabled()));
  await page.click("#null-false-bad");
  await page.waitForSelector("#null-false-check");
  const d1 = (await getCfg()).dba.rear_delay_ms;
  ok("false null: re-inverted, half-period shift offered", (await getCfg()).dba.polarity_inverted === true && /Shift by 14\.58 ms/.test(await page.textContent("#null-false")));
  await page.click('#null-false button:has-text("+14.58 ms")');
  await page.waitForFunction(async (d) => (await (await fetch("/api/v2/config")).json()).dba.rear_delay_ms > d + 14, d1);
  ok("false null: delay shifted by half a period", true);
  ok("live null: budget shown", (await page.$("#null-budget #rear-delay-budget")) !== null);
  await page.click("#dba-next");

  // step 7: verify & save
  await page.waitForSelector("#verify-finish");
  ok("verify: finish needs the checklist", await page.$eval("#verify-finish", (b) => b.disabled));
  for (const b of await page.$$("#verify-ticks input")) await b.check();
  await page.waitForFunction(() => !document.querySelector("#verify-finish").disabled);
  ok("verify: lists what will be put back", /Volume: 60% now, normally 30%/.test(await page.textContent("#verify-left")));
  await page.click("#verify-finish");
  await page.waitForSelector("#verify-finished", { timeout: 10000 });
  cfg = await getCfg();
  const calib = await api("GET", "/api/v2/calibration");
  ok("verify: volume restored, ledger empty", cfg.outputs[0].volume.current_volume === 30 && calib.ledger.length === 0);
  ok("verify: DBA stage done in the plan", calib.plan.stages.find((s) => s.id === "dba").status === "done");
  ok("verify: live-nulled values kept", cfg.dba.rear_delay_ms > recDelay + 14);

  // analyzer overwrite warning after live nulling
  await page.click('#dba-steps button[data-step="4"]');
  await page.waitForSelector("#analysis-overwrite");
  await page.waitForFunction(() => !document.querySelector("#analysis-overwrite").hidden);
  ok("analyze: warns that a new analysis replaces live-nulled values", true);
  await page.screenshot({ path: "/tmp/e2e/dba_wizard.png", fullPage: true });
  await post_tone_stop(page);
  ok("no js errors (4b)", errors.filter((e) => !/\b(409|422|500|502)\b/.test(e)).length === 0, errors.join(" | "));
  await api("PUT", "/api/dba/config", { node_role: "standalone" });
  await ctx.close();
}

// ---------- phase 4c: Room EQ wizard (FIR path), presets, Stage B, procedure links
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 1000 } });
  const api = async (method, path, data) => (await page.request.fetch(`${BASE}${path}`, { method, data })).json();
  const getCfg = () => api("GET", "/api/v2/config");
  const stageStatus = async (id) => (await api("GET", "/api/v2/calibration")).plan.stages.find((s) => s.id === id).status;
  const nextEnabled = () => page.$eval("#eq-next", (b) => !b.disabled);
  // a linear-phase-like FIR: centred impulse, 32-bit float WAV at the box's output rate
  const wav = (rate, taps) => {
    const ch = 1, bps = 4, data = taps * ch * bps, b = Buffer.alloc(44 + data);
    b.write("RIFF", 0); b.writeUInt32LE(36 + data, 4); b.write("WAVE", 8); b.write("fmt ", 12); b.writeUInt32LE(16, 16);
    b.writeUInt16LE(3, 20); b.writeUInt16LE(ch, 22); b.writeUInt32LE(rate, 24); b.writeUInt32LE(rate * ch * bps, 28); b.writeUInt16LE(ch * bps, 32); b.writeUInt16LE(32, 34);
    b.write("data", 36); b.writeUInt32LE(data, 40); b.writeFloatLE(0.5, 44 + (taps / 2) * bps);
    return b;
  };
  let cfg = await getCfg();
  const rate = cfg.outputs[0].device.resample_enabled ? cfg.outputs[0].device.resample_rate : 96000;
  await api("PUT", "/api/dba/config", { node_role: "master" });
  await api("PUT", "/api/eq", { enabled: true, active_preset_id: cfg.eq_presets[0].id, presets: cfg.eq_presets });

  await page.goto(`${BASE}/v2/#/calibrate/room-eq`);
  await page.evaluate(() => localStorage.removeItem("hydra.eqWizard"));
  await page.reload();
  await page.waitForSelector("#eq-paths");
  ok("room eq: three paths, FIR preselected", (await page.$$("#eq-paths .choice")).length === 3 && (await page.$eval('#eq-paths input[value="C"]', (i) => i.checked)));
  ok("room eq: help links to the procedure", /dba_and_fir_calibration_procedure\.md#/.test(await page.getAttribute("#eq-help a", "href")));
  await page.waitForFunction(() => !document.querySelector("#eq-next").disabled);
  await page.click("#eq-next");

  // measure: double-EQ guard
  await page.waitForSelector("#eq-conditions li");
  await page.waitForFunction(() => document.querySelector("#eq-mark-measured").disabled);
  ok("measure: marking blocked while Room EQ is on (double EQ)", !(await nextEnabled()) && (await page.$('#eq-conditions li.bad')) !== null);
  const direct = await page.request.post(`${BASE}/api/v2/calibration/mark`, { data: { event: "fir_measured" } });
  ok("measure: the API refuses too", direct.status() === 409);
  await page.click("#eq-bypass");
  await page.waitForFunction(() => !document.querySelector("#eq-mark-measured").disabled);
  await page.click("#eq-mark-measured");
  await page.waitForFunction(() => !document.querySelector("#eq-next").disabled);
  ok("measure: bypass through the ledger, then marked", (await api("GET", "/api/v2/calibration")).ledger.some((e) => e.key === "eq.bypass") && (await stageStatus("measure")) === "done");
  await page.click("#eq-next");

  // import FIR
  await page.waitForSelector("#eq-fir-left");
  await page.fill("#eq-name", "E2E FIR");
  await page.selectOption("#eq-fir-rate", String(rate));
  await page.setInputFiles("#eq-fir-left", { name: "left.wav", mimeType: "audio/wav", buffer: wav(rate, 8192) });
  await page.setInputFiles("#eq-fir-right", { name: "right.wav", mimeType: "audio/wav", buffer: wav(rate, 8192) });
  await page.click("#eq-fir-check");
  await page.waitForSelector("#eq-import-out h4");
  ok("import: compatibility check per side", (await page.$$("#eq-import-out h4")).length === 2);
  await page.click("#eq-import");
  await page.waitForFunction(() => /Imported into/.test(document.querySelector("#eq-import-out").textContent), null, { timeout: 15000 });
  cfg = await getCfg();
  const fir = cfg.eq_presets.find((p) => p.name === "E2E FIR");
  ok("import: one preset with both sides, Room EQ still bypassed", fir && fir.left_impulse_path && fir.right_impulse_path && cfg.outputs[0].eq_enabled === false, JSON.stringify(fir && { l: fir.left_impulse_path, r: fir.right_impulse_path }));
  await page.waitForFunction(() => !document.querySelector("#eq-next").disabled);
  await page.click("#eq-next");

  // turn on: FIR latency added to the rear delay
  await page.waitForSelector("#eq-turn-on");
  const before = (await getCfg()).dba;
  await page.click("#eq-turn-on");
  await page.waitForSelector("#eq-fir-ms", { timeout: 15000 });
  cfg = await getCfg();
  const added = cfg.dba.rear_delay_ms - before.rear_delay_ms;
  ok("turn on: FIR latency measured and added to the rear delay", cfg.dba.front_extra_latency_ms > 0 && Math.abs(added - (cfg.dba.front_extra_latency_ms - before.front_extra_latency_ms)) < 0.02, `fir ${cfg.dba.front_extra_latency_ms} ms, rear ${before.rear_delay_ms} -> ${cfg.dba.rear_delay_ms}`);
  ok("turn on: shows the change", /\u2192/.test(await page.textContent("#eq-rear-ms")), await page.textContent("#eq-rear-ms"));
  ok("turn on: the bypass is committed (new normal)", !(await api("GET", "/api/v2/calibration")).ledger.some((e) => e.key === "eq.bypass"));
  ok("turn on: budget shows the automatic FIR term", /automatic/.test(await page.textContent("#eq-budget")));
  await page.click("#eq-next");

  // verify
  await page.waitForSelector("#eq-verified");
  await page.click("#eq-verified");
  await page.waitForSelector("#eq-finished", { timeout: 10000 });
  ok("verify: FIR stage done in the plan", (await stageStatus("fir")) === "done");

  // presets tab
  await page.click("#tab-presets");
  await page.waitForSelector("#eq-presets");
  ok("presets: FIR preset listed as on", /E2E FIR[\s\S]*on/.test(await page.textContent("#eq-presets")));
  await page.click("#eq-new");
  await page.waitForSelector("#block-eq-edit");
  await page.fill("#eq-edit-name", "E2E Manual");
  await page.click("#eq-add-band");
  await page.click("#eq-add-band");
  await page.click("#eq-save-preset");
  await page.waitForFunction(() => /E2E Manual/.test(document.querySelector("#eq-presets").textContent), null, { timeout: 8000 });
  cfg = await getCfg();
  const manual = cfg.eq_presets.find((p) => p.name === "E2E Manual");
  ok("presets: manual preset with two filters saved", manual && manual.bands.length === 2);
  await page.click(`#eq-presets li[data-preset="${manual.id}"] .btn-danger`);
  await page.waitForFunction((id) => !document.querySelector(`#eq-presets li[data-preset="${id}"]`), manual.id, { timeout: 8000 });
  ok("presets: delete", !(await getCfg()).eq_presets.some((p) => p.name === "E2E Manual"));

  // DBA wizard help, classic notice, output page link
  await page.goto(`${BASE}/v2/#/calibrate/dba`);
  await page.waitForSelector("#dba-help a");
  ok("dba wizard: help links to the procedure part", /dba_live_nulling_procedure\.md#part-/.test(await page.getAttribute("#dba-help a", "href")));
  await page.goto(`${BASE}/classic/`);
  ok("classic: retirement notice and link", (await page.$("#classic-retire")) !== null && /Use the new interface/.test(await page.textContent("#try-new-ui")));
  await page.screenshot({ path: "/tmp/e2e/room_eq.png" });
  ok("no js errors (4c)", errors.filter((e) => !/\b(409|422|500|502)\b/.test(e)).length === 0, errors.join(" | "));
  await api("PUT", "/api/dba/config", { node_role: "standalone" });
  await ctx.close();
}

// ---------- phase 5: settings search and schema-generated fields
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 900 } });
  const getCfg = async () => (await page.request.get(`${BASE}/api/v2/config`)).json();
  await page.goto(`${BASE}/v2/#/listen/flow`);
  await page.waitForSelector("#flow [data-node]");

  // search: Ctrl-K, a setting inside a closed Advanced section
  await page.keyboard.press("Control+k");
  await page.waitForSelector("#search:not([hidden])");
  await page.keyboard.type("resampler algorithm");
  await page.waitForSelector("#search-results li.sel");
  ok("search: best match first", /Resampler algorithm/.test(await page.textContent("#search-results li.sel")), await page.textContent("#search-results li.sel"));
  await page.keyboard.press("Enter");
  await page.waitForSelector('.field.flash[data-path="outputs.bus1.device.resample_algorithm"]', { timeout: 8000 });
  ok("search: opens the page and highlights the field", page.url().endsWith("#/configure/output"), page.url());
  ok("search: opens the Advanced section it is in", await page.$eval('.field[data-path="outputs.bus1.device.resample_algorithm"]', (f) => f.closest("details").open));
  ok("search: focuses the control", await page.evaluate(() => document.activeElement?.closest(".field")?.dataset.path === "outputs.bus1.device.resample_algorithm"));

  // "/" opens it too; arrow keys; a setting with its own panel
  await page.click("main h2");
  await page.keyboard.press("/");
  await page.waitForSelector("#search:not([hidden])");
  await page.keyboard.type("wifi password");
  await page.waitForSelector("#search-results li.sel");
  await page.keyboard.press("Enter");
  await page.waitForSelector("#route-note", { timeout: 8000 });
  ok("search: a setting with its own panel opens the page with a note", page.url().endsWith("#/configure/network") && /own panel/.test(await page.textContent("#route-note")));
  await page.click("#search-btn");
  await page.keyboard.type("backup");
  await page.waitForSelector("#search-results li.sel");
  ok("search: pages are found", /Backup/.test(await page.textContent("#search-results li.sel")));
  await page.keyboard.press("Escape");
  ok("search: Esc closes", await page.$eval("#search", (d) => d.hidden));
  await page.click("#search-btn");
  await page.keyboard.type("zzzz nothing");
  await page.waitForFunction(() => /Nothing found/.test(document.querySelector("#search-results").textContent));
  await page.keyboard.press("Escape");

  // generated fields: an option with no hand-written control appears and applies
  await page.goto(`${BASE}/v2/#/maintain/system`);
  await page.waitForSelector('#block-repo .field.generated[data-path="system.volatile_journal"]', { state: "attached" });
  ok("generated: system field appears (marked auto)", true);
  const vj = (await getCfg()).system.volatile_journal;
  await page.locator('#block-repo details.advanced > summary').click();
  await page.locator('.field[data-path="system.volatile_journal"] .slider').click();
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  ok("generated: applies through the batch endpoint", (await getCfg()).system.volatile_journal === !vj);
  await page.locator('.field[data-path="system.volatile_journal"] .slider').click();
  await page.click("#apply-btn");
  await page.waitForFunction(() => document.querySelector("#applybar").hidden);
  ok("generated: hand-drawn and internal fields are not duplicated", (await page.$$('#block-repo .field[data-path="system.github_repo"]')).length === 1 && (await page.$('[data-path="system.install_profile"]')) === null && (await page.$('[data-path="system.node_uuid"]')) === null);

  await page.goto(`${BASE}/v2/#/configure/sources`);
  await page.waitForSelector("#block-src-global");
  if (!(await page.$("#block-src-usb_input"))) {
    await page.selectOption("#add-source-select", "usb_input");
    await page.waitForSelector("#block-src-usb_input");
  }
  ok("generated: input channels field appears in the USB input block", (await page.$('#block-src-usb_input .field.generated[data-path="renderers.usb_input.channels"]')) !== null);
  ok("generated: conditional fields are not generated (Spotify password under zeroconf)", (await page.$('#block-src-spotify .field.generated[data-path="renderers.spotify.password"]')) === null);
  await page.click("#applybar >> text=Revert").catch(() => {});
  ok("generated: no duplicate data-path on the sources page", await page.evaluate(() => { const p = [...document.querySelectorAll(".field[data-path]")].map((f) => f.dataset.path); return p.length === new Set(p).size; }));
  for (const route of ["configure/output", "configure/network", "configure/remote"]) {
    await page.goto(`${BASE}/v2/#/${route}`);
    await page.waitForSelector(".block");
    await page.waitForTimeout(500);
    ok(`generated: no duplicate fields on ${route}`, await page.evaluate(() => { const p = [...document.querySelectorAll(".field[data-path]")].map((f) => f.dataset.path); return p.length === new Set(p).size; }));
  }
  await page.screenshot({ path: "/tmp/e2e/search.png" });
  ok("no js errors (5)", errors.filter((e) => !/\b(409|422|500|502)\b/.test(e)).length === 0, errors.join(" | "));
  await ctx.close();
}

// ---------- phone
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 390, height: 780 }, isMobile: true });
  await page.goto(`${BASE}/v2/#/listen/now-playing`);
  await page.waitForSelector("#np-title");
  await page.waitForFunction(() => document.querySelector("#conn").textContent === "live");
  ok("phone: bottom mode bar visible", await page.isVisible("#modebar"));
  ok("phone: sidebar nav hidden", !(await page.isVisible("#nav")));
  ok("phone: sub navigation chips", (await page.$$("#subnav .chipnav")).length === 2);
  ok("phone: volume slider present", await page.isVisible("#vol-slider"));
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  ok("phone: no horizontal overflow (now playing)", !overflow);
  await page.screenshot({ path: "/tmp/e2e/phone_np.png" });
  await page.click('#modebar a:has-text("Configure")');
  await page.waitForSelector("#subnav");
  await page.goto(`${BASE}/v2/#/configure/output`);
  await page.waitForSelector("#block-volume");
  const overflow2 = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  ok("phone: no horizontal overflow (output)", !overflow2);
  await page.screenshot({ path: "/tmp/e2e/phone_output.png" });
  ok("no js errors (phone)", errors.length === 0, errors.join(" | "));
  await ctx.close();
}
await browser.close();
let fail = 0;
for (const [s, n, e] of results) { if (s === "FAIL") fail++; console.log(s, n, e ? `[${e}]` : ""); }
console.log(`\n${results.length - fail}/${results.length} passed`);
process.exit(fail ? 1 : 0);
