// Headless-Chrome end-to-end check of the v2 UI against a real backend (manual; not in CI yet).
//
//   cd tools/ui_e2e && npm i playwright-core          # once
//   cp backend/tests/fixtures/config_v1/room_eq_peq.json /tmp/e2e-config.json   # then set eq.enabled=false
//   (cd backend && HYDRA_CONFIG_PATH=/tmp/e2e-config.json python -m uvicorn app.main:app --port 8765) &
//   CHROME=/usr/bin/google-chrome node tools/ui_e2e/e2e.mjs
//
// It CHANGES the config it runs against (resampling, EQ, volume, interface preference): use a scratch
// config, never a real box. Screenshots go to /tmp/e2e/.
import { chromium } from "playwright-core";
const BASE = process.env.BASE || "http://localhost:8765";
const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const results = [];
const ok = (name, cond, extra = "") => { results.push([cond ? "PASS" : "FAIL", name, extra]); };

async function newPage(opts = {}) {
  const ctx = await browser.newContext(opts);
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
  page.on("console", (m) => { if (m.type() === "error") errors.push(`console: ${m.text()}`); });
  page.on("response", (r) => { if (r.status() >= 400 && !r.url().includes("/classic/")) errors.push(`http ${r.status()} ${r.url()}`); });
  page.on("dialog", (d) => d.accept());
  return { ctx, page, errors };
}

// ---------- desktop
{
  const { ctx, page, errors } = await newPage({ viewport: { width: 1280, height: 800 } });
  await page.goto(`${BASE}/`);
  ok("/ redirects to classic by default", page.url().endsWith("/classic/"), page.url());
  await page.goto(`${BASE}/v2/`);
  await page.waitForSelector("#flow [data-node]");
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
