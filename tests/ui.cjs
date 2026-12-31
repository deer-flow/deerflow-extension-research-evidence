// Browser contract tests. The Gateway suite separately exercises the live actions.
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
      if (
        ["index.mjs", "uploads.mjs", "checks.mjs", "study.css"].includes(file)
      )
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
      const studies = new Map();
      let cancels = 0;
      window.mountStudy = () =>
        plugin.surfaces[0].mount(root, {
          locale,
          signal: new AbortController().signal,
          settings: { enabled: true },
          async openConversation(id) {
            window.opened = id;
          },
          async callBackend(name, payload) {
            actions.push({ name, payload });
            if (name === "list_studies")
              return {
                items: [...studies.values()].map(
                  ({ study_id, capture_status, expires_at }) => ({
                    study_id,
                    capture_status,
                    expires_at,
                  }),
                ),
                has_more: false,
              };
            if (name === "start_study" && ++attempts === 1)
              throw new Error("dropped acknowledgement");
            if (name === "get_study" && window.threadDeleted)
              throw new Error("unavailable");
            const id = payload.study_id ?? "study-" + attempts;
            const status = {
              start_study: "pending",
              get_study: window.completed ? "complete" : "partial",
              cancel_study: "cancelled",
              delete_excerpts: "deleted",
            }[name];
            const response = {
              study_id: id,
              thread_id: "t",
              capture_status: status,
              run_status: status === "cancelled" ? "running" : "success",
              selected_count: 2,
              covered_count:
                status === "complete" ? 2 : status === "partial" ? 1 : 0,
              expires_at: 1900000000,
              reason_codes: status === "partial" ? ["truncated"] : [],
            };
            if (name === "cancel_study")
              response.host_cancel =
                ++cancels === 1 ? "unconfirmed" : "stopped";
            studies.set(id, response);
            return response;
          },
        });
      window.component = window.mountStudy();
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
    const calls = await page.evaluate(() =>
      window.actions.filter((a) => a.name === "start_study"),
    );
    assert.deepEqual(calls[0], calls[1]);
    assert.deepEqual(calls[0].payload.selected, ["q1", "q2"]);
    assert.equal(calls[0].payload.opt_in, true);
    await page.locator("#open").click();
    assert.equal(await page.evaluate(() => window.opened), "t");
    await expect(page.locator("#delete")).toBeVisible();
    // A completed study survives navigation. Removing the host thread blocks
    // its details but must leave the local deletion control available.
    await page.evaluate(() => {
      window.completed = true;
      window.component.dispose();
      window.component = window.mountStudy();
    });
    await page.locator("#recent").selectOption("study-2");
    await expect(page.locator("output")).toContainText("2 / 2");
    await page.locator("#delete").click();
    await page.locator("#keep").click();
    assert.ok(
      await page.evaluate(
        () => !actions.some((a) => a.name === "delete_excerpts"),
      ),
    );
    await page.evaluate(() => {
      window.threadDeleted = true;
      window.component.dispose();
      window.component = window.mountStudy();
    });
    await page.locator("#recent").selectOption("study-2");
    await expect(page.getByRole("alert")).not.toBeEmpty();
    await page.locator("#delete").click();
    await page.locator("#erase").click();
    await expect(page.locator("output")).toContainText(
      locale === "zh-CN" ? "已删除" : "deleted",
    );
    await expect(page.locator("#delete")).toBeHidden();
    assert.deepEqual(
      await page.evaluate(() =>
        actions.filter((a) => a.name === "delete_excerpts"),
      ),
      [{ name: "delete_excerpts", payload: { study_id: "study-2" } }],
    );
    await page.evaluate(() => {
      window.threadDeleted = false;
    });
    await page.locator("textarea").fill("A new study");
    await page.locator("[value=q1]").check();
    await opt.check();
    await start.click();
    await page.locator("#cancel").click();
    await expect(page.locator("output")).toContainText(
      locale === "zh-CN" ? "取消" : "cancelled",
    );
    await expect(page.locator("#cancel")).toContainText(
      locale === "zh-CN" ? "重试" : "Retry",
    );
    await page.locator("#cancel").click();
    await expect(page.locator("#cancel")).toBeHidden();
    const stops = await page.evaluate(() =>
      actions.filter((a) => a.name === "cancel_study"),
    );
    assert.equal(stops.length, 2);
    assert.deepEqual(stops[0].payload, stops[1].payload);
    assert.equal(
      await page.evaluate(() => document.body.scrollWidth <= innerWidth),
      true,
    );
    await page.evaluate(() => window.component.dispose());
    await expect(page.locator("section")).toHaveCount(0);
    assert.deepEqual(errors, []);
  });
}

async function uploadPage(t, locale) {
  const browser = await chromium.launch({
    channel: process.env.B1_CHROME_CHANNEL,
  });
  t.after(() => browser.close());
  const page = await browser.newPage({
    viewport: { width: locale === "zh-CN" ? 390 : 960, height: 830 },
  });
  await page.route("**/*", (route) => {
    const name = new URL(route.request().url()).pathname.slice(1);
    if (!name)
      return route.fulfill({
        contentType: "text/html",
        body: "<main></main>",
      });
    if (["index.mjs", "uploads.mjs", "checks.mjs", "study.css"].includes(name))
      return route.fulfill({
        path: path.join(assets, name),
        contentType: name.endsWith("css") ? "text/css" : "text/javascript",
      });
    return route.abort();
  });
  await page.goto("https://sample.invalid/");
  return page;
}

for (const locale of ["zh-CN", "en-US"]) {
  test(`rejected uploads can be edited, retried or closed in ${locale}`, async (t) => {
    const page = await uploadPage(t, locale);
    await page.evaluate(async (locale) => {
      const { default: plugin } = await import("/index.mjs");
      window.begins = 0;
      window.discards = [];
      window.pageView = plugin.surfaces[0].mount(
        document.querySelector("main").attachShadow({ mode: "open" }),
        {
          settings: { controlled_uploads: true },
          locale,
          signal: new AbortController().signal,
          async callBackend(name, payload) {
            if (name === "list_studies") return { items: [] };
            if (name === "discard_upload") {
              discards.push(payload.batch_id);
              if (discards.length === 1)
                await new Promise((resolve) => {
                  window.release = resolve;
                });
              return { discarded: true };
            }
            if (name === "begin_upload")
              return { batch_id: String(++window.begins), source_ids: ["one"] };
            if (name === "append_upload_chunk") return { next_index: 1 };
            if (name === "seal_upload") {
              if (begins === 2) throw Error("Plugin action unavailable (422)");
              return {};
            }
            if (name === "start_study") {
              if (begins === 3) throw Error("Plugin action unavailable (404)");
              if (begins === 4) throw Error("Plugin action unavailable (429)");
              throw Error("Lost response");
            }
            throw Error(name);
          },
        },
      );
    }, locale);
    await page.locator("#use-files").check();
    await page.locator("#files").setInputFiles({
      name: "retry.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("sample"),
    });
    await page.locator(".text").click();
    const question = page.locator("[name=question]");
    const start = page.locator("[type=submit]");
    await question.fill("Original");
    await page.locator("[name=opt]").check();
    await start.click();
    await expect(start).toBeEnabled();
    await question.fill("Edited");
    await start.click();
    assert.deepEqual(await page.evaluate(() => [begins, discards]), [1, ["1"]]);
    await page.evaluate(() => window.release());
    for (let n = 2; n <= 4; n++) {
      await expect(start).toBeEnabled();
      assert.equal(await page.evaluate(() => discards.length), n);
      await start.click();
    }
    await expect(start).toBeEnabled();
    await page.evaluate(() => window.pageView.dispose());
    assert.deepEqual(await page.evaluate(() => discards), [
      "1",
      "2",
      "3",
      "4",
      "5",
    ]);
  });

  test(`controlled upload, duplicate chunks, lost start response and privacy in ${locale}`, async (t) => {
    const page = await uploadPage(t, locale);
    await page.evaluate(async (locale) => {
      const { default: plugin } = await import("/index.mjs");
      window.calls = [];
      const root = document
        .querySelector("main")
        .attachShadow({ mode: "open" });
      window.pageView = plugin.surfaces[0].mount(root, {
        settings: { controlled_uploads: true },
        locale,
        signal: new AbortController().signal,
        async callBackend(name, payload) {
          calls.push([name, structuredClone(payload)]);
          switch (name) {
            case "list_studies":
              return { items: [] };
            case "begin_upload":
              return { batch_id: "batch", source_ids: ["one", "two"] };
            case "discard_upload":
              return { discarded: true };
            case "append_upload_chunk":
              if (window.slow)
                await new Promise((resolve) => {
                  window.resume = resolve;
                });
              if (calls.filter(([n]) => n === name).length === 1) throw Error();
              return { next_index: payload.index + 1 };
            case "seal_upload":
              return {};
            case "start_study":
              if (calls.filter(([n]) => n === name).length === 1) throw Error();
              return {
                study_id: "study",
                selected_count: 3,
                covered_count: 2,
                context_count: 1,
                revision_count: 0,
                capture_status: "partial",
                expires_at: 1900000000,
                replay_status: "access_unverifiable",
                reason_codes: ["missing_operand"],
              };
            default:
              throw Error(name);
          }
        },
      });
    }, locale);
    await page.locator("#use-files").check();
    const md = Buffer.from(
      "# M (ms)\r\n\r\n| Team | W1 | W2 |\r\n| --- | --- | --- |\r\n| A | 10 | 8 |\r\n" +
        "x".repeat(131072),
    );
    const txt = Buffer.from("\ufeff😀abcd123\r\n");
    await page.locator("#files").setInputFiles(
      [md, txt].map((buffer, i) => ({
        name: i ? "input.txt" : "input.md",
        mimeType: "text/plain",
        buffer,
      })),
    );
    const previews = page.locator("#slots textarea");
    await expect(previews).toHaveCount(2);
    await previews
      .nth(0)
      .evaluate((el) =>
        el.setSelectionRange(el.value.indexOf("| A"), el.value.indexOf("| A")),
      );
    await page.locator(".table").first().click();
    await page.locator(".context").first().uncheck();
    await page.locator(".table").first().click();
    await expect(page.locator("#slots li")).toHaveCount(1);
    await expect(page.locator("#slots li")).toContainText(
      locale === "zh-CN" ? "缺少上下文" : "missing context",
    );
    await page.locator(".context").first().check();
    await page.locator(".table").first().click();
    await previews
      .nth(1)
      .evaluate((el) =>
        el.setSelectionRange(
          el.value.indexOf("123"),
          el.value.indexOf("123") + 3,
        ),
      );
    await page.locator(".text").last().click();
    await page.locator("[name=question]").fill("Compare the weeks");
    const start = page.locator("[type=submit]");
    await expect(start).toBeDisabled();
    assert.deepEqual(await page.evaluate(() => calls.map((c) => c[0])), [
      "list_studies",
    ]);
    await page.locator("[name=opt]").check();
    for (let i = 0; i < 3; i++) {
      await start.click();
      if (i !== 2) await expect(start).toBeEnabled();
    }
    await expect(page.locator("output")).toContainText("2 / 3");
    await expect(page.locator("#details")).toContainText("1 / 3");
    await expect(page.locator("#reason")).toContainText(
      locale === "zh-CN" ? "缺少操作数" : "Missing operand",
    );
    await expect(previews).toHaveCount(0);
    const calls = await page.evaluate(() => window.calls);
    const on = (name) => calls.filter((c) => c[0] === name).map((c) => c[1]);
    assert.equal(on("begin_upload").length, 1);
    const [one, two] = on("begin_upload")[0].files;
    assert.deepEqual(one.selections, [
      { kind: "table", line: 5, context: true },
    ]);
    assert.deepEqual(two.selections, [
      { kind: "text", line: 1, start_column: 7, end_column: 10 },
    ]);
    const [a, retry, b, c] = on("append_upload_chunk");
    assert.deepEqual(a, retry);
    assert.deepEqual(
      Buffer.concat([a, b].map((x) => Buffer.from(x.data, "base64"))),
      md,
    );
    assert.deepEqual(Buffer.from(c.data, "base64"), txt);
    assert.ok(JSON.stringify(a).length < 256 * 1024);
    assert.equal(on("seal_upload").length, 1);
    const starts = on("start_study");
    assert.equal(starts.length, 2);
    assert.deepEqual(starts[0], starts[1]);
    assert.equal(starts[0].batch_id, "batch");
    assert.ok(!starts[0].fixture_id);
    await page.evaluate(() => (window.slow = true));
    await page.locator("#files").setInputFiles({
      name: "again.md",
      mimeType: "text/markdown",
      buffer: md,
    });
    await page.locator(".text").click();
    await page.locator("[name=opt]").check();
    await start.click();
    await page.waitForFunction(() => !!window.resume);
    await page.locator("#abort-upload").click();
    await page.evaluate(() => window.resume());
    await expect(page.locator("[name=opt]")).not.toBeChecked();
    assert.deepEqual(
      await page.evaluate(() =>
        calls.filter((c) => c[0] === "discard_upload").map((c) => c[1]),
      ),
      [{ batch_id: "batch" }],
    );
    assert.equal(
      await page.evaluate(
        () => calls.filter((c) => c[0] === "start_study").length,
      ),
      2,
    );
    await page.evaluate(() => window.pageView.dispose());
  });
}

for (const locale of ["zh-CN", "en-US"]) {
  test(`claim checks and revocable practice in ${locale}`, async (t) => {
    const page = await uploadPage(t, locale);
    await page.clock.install();
    await page.evaluate(async (locale) => {
      const { default: plugin } = await import("/index.mjs");
      const history = [];
      window.calls = [];
      plugin.surfaces[0].mount(
        document.querySelector("main").attachShadow({ mode: "open" }),
        {
          settings: { controlled_uploads: true, claim_checks: true },
          locale,
          signal: new AbortController().signal,
          async callBackend(name, payload) {
            calls.push({ name, payload });
            if (name === "list_studies")
              return {
                items: [
                  {
                    study_id: "checked",
                    capture_status: "complete",
                    expires_at: Date.now() / 1000 + 600,
                  },
                ],
              };
            if (name === "revoke_practice") return { revoked: true };
            if (name === "resolve_operand")
              history.push({
                selected: payload.candidate,
                previous: history.at(-1)?.selected,
              });
            if (["begin_practice", "resolve_operand"].includes(name)) {
              return {
                review_id: "practice",
                version: history.length,
                history,
                selected: history.at(-1)?.selected,
                expires_at: Math.floor(Date.now() / 1000) + 60,
                candidates: {
                  "weekly-a": {
                    baseline: "10",
                    current: "8",
                    draft: "-40",
                    source: "-20",
                  },
                  "weekly-b": {
                    baseline: "10",
                    current: "9",
                    draft: "-40",
                    source: "-10",
                  },
                },
              };
            }
            if (name === "begin_upload")
              return { batch_id: "batch", source_ids: ["source"] };
            if (name === "append_upload_chunk") return { next_index: 1 };
            if (name === "seal_upload") return {};
            if (name === "start_study")
              return {
                study_id: "checked",
                capture_status: "pending",
                check_status: "pending",
                expires_at: Date.now() / 1000 + 600,
              };
            if (name === "wait_for_checks") {
              const count = calls.filter((c) => c.name === name).length;
              if (count < 3)
                return {
                  study_id: "checked",
                  capture_status: count === 1 ? "pending" : "truncated",
                  check_status: "pending",
                  expires_at: Date.now() / 1000 + 600,
                };
            }
            if (name === "wait_for_checks" || name === "get_study")
              return {
                study_id: "checked",
                live_checks:
                  name === "wait_for_checks"
                    ? [
                        {
                          occurrence: [10, 35],
                          inputs: ["10", "8"],
                          unit: "min",
                          draft: "-40",
                          source: "-20",
                          operation: "percent_change",
                          lines: [5, 5],
                        },
                        {
                          occurrence: [40, 64],
                          inputs: ["10", "8"],
                          unit: "min",
                          draft: "4",
                          source: "2",
                          operation: "absolute_difference",
                          lines: [5, 5],
                        },
                      ]
                    : undefined,
                capture_status: "truncated",
                check_status: "completed",
                checks: {
                  source_match: { matched: 1 },
                  operand_comparison: { mismatch: 1, match: 1 },
                  draft_arithmetic: { match: 1 },
                  source_arithmetic: { mismatch: 1 },
                  semantic_review: { unreviewed: 1 },
                },
                findings: { current_miscopied: 1 },
                expires_at: Date.now() / 1000 + 600,
              };
            throw Error(name);
          },
        },
      );
    }, locale);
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
    await expect(page.locator("#preview")).toHaveCount(0);
    await page.locator("#use-files").check();
    await expect(page.locator("#check-claims")).not.toBeChecked();
    await page.locator("#files").setInputFiles({
      name: "weekly.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("Example"),
    });
    await page.locator("#slots .text").first().click();
    await page.locator("#check-claims").check();
    await page.locator("[name=question]").fill("Compare");
    await page.locator("[name=opt]").check();
    await page.locator("[type=submit]").click();
    await expect(page.locator("#checks dt")).toHaveCount(5);
    const live = page.locator("#live-results");
    await expect(live).toContainText("10 → 8");
    await expect(live).toContainText("-40%");
    await expect(live).toContainText("-20%");
    await expect(live).toContainText("11–35");
    await expect(live).toContainText("41–64");
    await expect(live).toContainText("4 min");
    await expect(live).toContainText("2 min");
    await expect(page.locator("#delete")).toBeVisible();
    assert.equal(
      await page.evaluate(
        () => calls.filter((c) => c.name === "list_studies").length,
      ),
      3,
    );
    assert.equal(
      await page.evaluate(
        () =>
          calls.find((c) => c.name === "wait_for_checks").payload.request_id ===
          calls.find((c) => c.name === "start_study").payload.request_id,
      ),
      true,
    );
    await page.clock.fastForward(61000);
    await expect(live).toHaveCount(0);
    await expect(page.locator("#checks dt")).toHaveCount(5);
    await page.locator("#recent").selectOption("checked");
    await expect(live).toHaveCount(0);
    await expect(page.locator("#checks dt")).toHaveCount(5);
    await expect(page.locator("#checks")).toContainText(
      locale === "zh-CN" ? "本期值抄录不符" : "Current value differs",
    );
    assert.equal(
      await page.evaluate(
        () => calls.find((c) => c.name === "start_study").payload.claim_checks,
      ),
      true,
    );
    await expect(page.locator("#check-claims")).not.toBeChecked();
  });
}
