// Optional browser contract tests. The Gateway suite separately exercises the live actions.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium, expect } = require("@playwright/test");

const assets =
  process.env.B1_UI_DIR ||
  path.join(__dirname, "../deerflow_extension_research_evidence/ui");
for (const locale of ["zh-CN", "en-US"]) {
  test(`one-run consent, polling and cancellation in ${locale}`, async (t) => {
    const browser = await chromium.launch({
      channel: process.env.B1_CHROME_CHANNEL,
    });
    t.after(() => browser.close());
    const page = await browser.newPage({
      viewport: { width: locale === "zh-CN" ? 390 : 960, height: 830 },
    });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.route("**/*", (route) => {
      const file = new URL(route.request().url()).pathname.slice(1);
      if (!file)
        return route.fulfill({
          contentType: "text/html",
          body: "<main></main>",
        });
      if (["index.mjs", "study.css"].includes(file))
        return route.fulfill({
          path: path.join(assets, file),
          contentType: file.endsWith(".css") ? "text/css" : "text/javascript",
        });
      return route.abort();
    });
    await page.goto("https://sample.invalid/");
    await page.evaluate(async (locale) => {
      const { default: plugin } = await import("/index.mjs");
      const root = document.createElement("div");
      document
        .querySelector("main")
        .attachShadow({ mode: "open" })
        .append(root);
      window.actions = [];
      let attempts = 0;
      window.component = plugin.surfaces[0].mount(root, {
        locale,
        signal: new AbortController().signal,
        settings: { enabled: true },
        async openConversation(id) {
          window.opened = id;
        },
        async callBackend(name, payload) {
          actions.push({ name, payload });
          if (name === "start_study" && ++attempts === 1)
            throw new Error("dropped acknowledgement");
          const status =
            name === "start_study"
              ? "pending"
              : name === "cancel_study"
                ? "cancelled"
                : "partial";
          return {
            study_id: "s",
            thread_id: "t",
            capture_status: status,
            run_status: "success",
            selected_count: 2,
            covered_count: status === "partial" ? 1 : 0,
            expires_at: 1900000000,
            reason_codes: status === "partial" ? ["truncated"] : [],
          };
        },
      });
    }, locale);
    const opt = page.locator("[name=opt]");
    const start = page.locator("[type=submit]");
    await page.locator("textarea").fill("Compare the quarters");
    for (const value of ["q1", "q2"])
      await page.locator(`[value=${value}]`).check();
    await expect(start).toBeDisabled();
    await expect(opt).not.toBeChecked();
    await opt.check();
    await start.click();
    await expect(page.getByRole("alert")).not.toBeEmpty();
    await start.click();
    await expect(opt).not.toBeChecked();
    await expect(page.locator("output")).toContainText("1 / 2");
    await expect(page.locator("#reason")).toContainText(
      locale === "zh-CN" ? "截断" : "Truncated",
    );
    const calls = await page.evaluate(() => window.actions);
    assert.deepEqual(calls[0], calls[1]);
    assert.deepEqual(calls[0].payload.selected, ["q1", "q2"]);
    assert.equal(calls[0].payload.opt_in, true);
    await page.locator("#open").click();
    assert.equal(await page.evaluate(() => window.opened), "t");
    await opt.check();
    await start.click();
    await page.locator("#cancel").click();
    await expect(page.locator("output")).toContainText(
      locale === "zh-CN" ? "取消" : "cancelled",
    );
    assert.equal(
      await page.evaluate(() => window.actions.at(-1).name),
      "cancel_study",
    );
    assert.equal(
      await page.evaluate(() => document.body.scrollWidth <= innerWidth),
      true,
    );
    await page.evaluate(() => window.component.dispose());
    await expect(page.locator("section")).toHaveCount(0);
    assert.deepEqual(errors, []);
  });
}
