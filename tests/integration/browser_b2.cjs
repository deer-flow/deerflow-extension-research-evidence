// Optional bridge to TestClient. No mocked action responses.
const { chromium, expect } = require("@playwright/test");
const { createInterface } = require("node:readline");

async function main() {
  const input = createInterface({ input: process.stdin });
  const iterator = input[Symbol.asyncIterator]();
  const config = JSON.parse((await iterator.next()).value);
  const browser = await chromium.launch({ channel: "chrome" });
  try {
    const page = await browser.newPage();
    let id = 0;
    const requests = new Map();
    input.on("line", (line) => {
      const { id, ...result } = JSON.parse(line);
      requests.get(id)(result);
      requests.delete(id);
    });
    await page.route("**/*", (route) => {
      const r = route.request();
      const path = new URL(r.url()).pathname;
      if (path === "/")
        return route.fulfill({
          body: "<main></main>",
          contentType: "text/html",
        });
      if (!path.startsWith("/api/plugins/research-evidence/"))
        return route.abort();
      return new Promise((resolve) => {
        requests.set(++id, (reply) => resolve(route.fulfill(reply)));
        process.stdout.write(
          JSON.stringify({ id, path, method: r.method(), body: r.postData() }) +
            "\n",
        );
      });
    });
    await page.goto("https://sample.invalid/");
    await page.evaluate(async ({ entry, settings }) => {
      const plugin = (await import(entry)).default;
      plugin.surfaces[0].mount(
        document.querySelector("main").attachShadow({ mode: "open" }),
        {
          locale: "zh-CN",
          settings,
          signal: new AbortController().signal,
          async callBackend(name, payload) {
            const r = await fetch(
              "/api/plugins/research-evidence/actions/" + name,
              { method: "POST", body: JSON.stringify(payload) },
            );
            return r.json();
          },
        },
      );
    }, config);
    if (config.settings.claim_checks) {
      await page.locator("#practice summary").click();
      await page.locator("#begin-practice").click();
      await expect(page.locator("#preview")).toContainText("-20%");
      await page.locator("#resolve").click();
      await expect(page.locator("#practice li")).toHaveCount(1);
      await page.locator("#practice select").selectOption("weekly-b");
      await expect(page.locator("#preview")).toContainText("-10%");
      await page.locator("#resolve").click();
      await expect(page.locator("#practice li")).toHaveCount(2);
      await page.locator("#revoke").click();
      await expect(page.locator("#practice")).toContainText("访问已撤销");
    }
    await page.locator("#use-files").check();
    if (config.settings.claim_checks)
      await page.locator("#check-claims").check();
    // Compare a full control with a two-chunk upload beyond the full-read budget.
    await page.locator("#files").setInputFiles({
      name: "weekly.md",
      mimeType: "text/markdown",
      buffer: Buffer.from(config.text),
    });
    const select = async () => {
      await page
        .locator("#slots textarea")
        .evaluate((el) =>
          el.setSelectionRange(
            el.value.indexOf("甲组"),
            el.value.indexOf("甲组"),
          ),
        );
      await page.locator(".table").click();
      await page.locator("[name=question]").fill("Compare the weeks");
      await page.locator("[name=opt]").check();
      await page.locator("[type=submit]").click();
    };
    await select();
    await expect(page.locator("output")).toContainText("2 / 2", {
      timeout: 30000,
    });
    await expect(page.locator("#details")).toContainText("版本依据充分 2 / 2");
    if (config.settings.claim_checks) {
      await expect(page.locator("#checks")).toContainText("本期值抄录不符", {
        timeout: 15000,
      });
      await expect(page.locator("#check-claims")).not.toBeChecked();
      return;
    }
    await page.locator("#files").setInputFiles({
      name: "weekly.md",
      mimeType: "text/markdown",
      buffer: Buffer.from(config.text + "x".repeat(131072)),
    });
    await select();
    await expect(page.locator("output")).toContainText("0 / 2", {
      timeout: 30000,
    });
    await expect(page.locator("#reason")).toContainText("部分结果", {
      timeout: 30000,
    });
  } finally {
    await browser.close();
    input.close();
  }
}
main().catch((e) => {
  console.error(e);
  process.exit(1);
});
