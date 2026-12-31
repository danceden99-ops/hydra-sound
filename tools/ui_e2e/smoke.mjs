// CI smoke test: the web interface loads without errors for one install profile, every page the
// v2 manifest offers renders, and old /classic/ links land on it. Usage: node smoke.mjs <base-url> <expected-profile>
import { chromium } from "playwright-core";

const [, , BASE = "http://localhost:8765", PROFILE = "full"] = process.argv;
const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-sandbox"] });
const problems = [];
const fail = (msg) => problems.push(msg);

async function open() {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
  page.on("console", (m) => { if (m.type() === "error" && !/status of 404/.test(m.text())) errors.push(`console: ${m.text()}`); });
  page.on("response", (r) => { if (r.status() >= 500) errors.push(`http ${r.status()} ${r.url()}`); });
  return { ctx, page, errors };
}

const manifest = await (await fetch(`${BASE}/api/ui/manifest`)).json();
if (manifest.profile !== PROFILE) fail(`manifest profile is ${manifest.profile}, expected ${PROFILE}`);

// ---- v2 UI
{
  const { ctx, page, errors } = await open();
  const pages = manifest.navigation.flatMap((m) => m.pages);
  const shown = pages.filter((p) => p.available);
  await page.goto(`${BASE}/classic/`);
  if (!page.url().endsWith("/v2/")) fail(`old /classic/ link did not redirect to /v2/ (got ${page.url()})`);
  await page.goto(`${BASE}/v2/`);
  await page.waitForFunction(() => document.querySelector("#conn")?.textContent === "live", null, { timeout: 15000 }).catch(() => fail("v2: websocket never went live"));
  const links = await page.$$eval("#nav a", (a) => a.map((x) => x.getAttribute("href").slice(2)));
  if (JSON.stringify(links) !== JSON.stringify(shown.map((p) => p.id))) fail(`v2: menu ${links.join(",")} differs from the manifest ${shown.map((p) => p.id).join(",")}`);
  for (const p of shown) {
    await page.goto(`${BASE}/v2/#/${p.id}`);
    try {
      await page.waitForFunction((id) => location.hash === `#/${id}` && document.querySelector("#view h2"), p.id, { timeout: 10000 });
      await page.waitForTimeout(400); // let the page's first data requests land
      const text = (await page.textContent("#view")) || "";
      if (/Could not load/.test(text)) fail(`v2 ${p.id}: shows a load error`);
      // Every panel heading must be findable by the settings search (backend/app/settings_index.py, PANELS).
      const unfindable = await page.evaluate(async (id) => {
        const { search } = await import("/v2/core/search.js");
        const titles = [...document.querySelectorAll("#view .block > header h3")].map((e) => e.textContent.trim()).filter(Boolean);
        return titles.filter((t) => !search(t.replace(/\(.*?\)/g, " ").trim().split(/\s+/).slice(0, 3).join(" "), 50).some((e) => e.page === id));
      }, p.id);
      if (unfindable.length) fail(`v2 ${p.id}: search does not find ${unfindable.join(", ")}`);
    } catch {
      fail(`v2 ${p.id}: did not render (hash is ${await page.evaluate(() => location.hash)})`);
    }
  }
  const hidden = pages.find((p) => !p.available);
  if (hidden) {
    await page.goto(`${BASE}/v2/#/${hidden.id}`);
    await page.waitForSelector("#route-note, .note", { timeout: 8000 }).catch(() => fail(`v2: hidden page ${hidden.id} gave no explanation`));
    if (page.url().endsWith(`#/${hidden.id}`)) fail(`v2: hidden page ${hidden.id} was not redirected`);
  }
  // Standard and Lite: one plain output, so only its speaker settings; no multichannel or interface boxes.
  if (PROFILE === "standard" || PROFILE === "lite") {
    await page.goto(`${BASE}/v2/#/configure/output`);
    await page.waitForSelector("#block-speaker", { timeout: 10000 }).catch(() => fail("v2: speaker settings missing on Output & DSP"));
    for (const gone of ["#mc-enabled", "#block-multichannel", "#interface-boxes"]) {
      if (await page.$(gone)) fail(`v2: ${gone} should not be on Output & DSP`);
    }
  }
  // The status screen on HDMI: every build has it, and shows its picture without a display.
  await page.goto(`${BASE}/v2/#/maintain/system`);
  await page.waitForSelector("#screen-preview", { timeout: 10000 }).then(async () => {
    await page.click("#screen-preview");
    await page.waitForFunction(() => document.querySelector("#screen-picture img")?.naturalWidth === 1920, null, { timeout: 15000 });
    if (!/display/.test(await page.textContent("#screen-state"))) fail("v2: the System page says nothing about a display");
    if (process.env.SHOTS) await page.locator("#system-screen").screenshot({ path: `${process.env.SHOTS}/system-screen-${PROFILE}.png` });
  }).catch((err) => fail(`v2: no picture of the status screen (${err.message.split("\n")[0]})`));
  if (errors.length) fail(`v2: ${errors.join(" | ")}`);
  await ctx.close();
}

await browser.close();
if (problems.length) {
  console.error(`SMOKE FAILED (${PROFILE}):\n- ${problems.join("\n- ")}`);
  process.exit(1);
}
console.log(`smoke ok (${PROFILE}): ${manifest.navigation.flatMap((m) => m.pages).filter((p) => p.available).length} v2 pages`);
