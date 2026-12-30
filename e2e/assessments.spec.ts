import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

const BASE = process.env.BASE_URL || "http://localhost:8010";
const PASS = process.env.SMOKE_PASSWORD || "watch";

test("assessment journey: no issue stays separate; promotion preserves evidence", { tag: "@local" }, async ({ page }) => {
  await page.goto(`${BASE}/api-auth/login/?next=/ui/assessments/`);
  await page.fill("#id_username", process.env.SMOKE_USER || "t1a");
  await page.fill("#id_password", PASS);
  await page.locator("form").filter({ has: page.locator("#id_username") }).evaluate((f: HTMLFormElement) => f.requestSubmit());
  await page.waitForURL((u) => u.pathname === "/ui/assessments/");

  async function create(title: string) {
    await page.goto(`${BASE}/ui/assessments/new/`);
    await page.getByLabel("What needs assessment?").fill(title);
    await page.getByLabel("Customer / partner").fill("Example Customer");
    await page.getByLabel("Service / line of business").fill("Checkout");
    await page.getByLabel("Original signal").fill("Synthetic browser-test concern; establish journey impact.");
    await page.getByRole("button", { name: "Create assessment", exact: true }).click();
    await page.waitForURL(/\/ui\/assessments\/[a-f0-9-]+\/$/);
  }
  async function recordEvidence() {
    await page.getByRole("link", { name: "Record evidence", exact: true }).click();
    await page.getByLabel("Evidence summary").fill("Representative journey checked");
    await page.getByLabel("Evidence source").fill("browser test");
    await page.getByLabel("Query or check performed").fill("Compare successful journeys in matching windows.");
    await page.getByLabel("Recorded result and observation window").fill("Synthetic 15-minute observation; source evidence retained.");
    await page.getByRole("button", { name: "Save evidence" }).click();
  }
  async function conclude(verdict: string) {
    await page.getByText("Record conclusion", { exact: true }).click();
    await page.getByLabel("Verdict").selectOption(verdict);
    await page.getByLabel("Confidence", { exact: false }).selectOption("high");
    await page.getByLabel("Reasoning and evidence limits").fill("Evidence supports the conclusion; this is a synthetic example.");
    await page.getByRole("button", { name: "Save conclusion" }).click();
  }

  await create(`Assessment no issue ${Date.now()}`);
  await recordEvidence();
  await conclude("no_issue");
  await page.getByText("Close · no issue", { exact: true }).click();
  await page.locator("#no_issue-reason").fill("Journey healthy in the recorded observation window.");
  await page.getByRole("button", { name: "Close assessment", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Assessment complete · no incident" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open incident" })).toHaveCount(0);

  const title = `Assessment promotion ${Date.now()}`;
  await create(title);
  const assessmentUrl = page.url();
  await recordEvidence();
  await conclude("degraded");
  await page.getByText("Promote to incident", { exact: true }).click();
  await page.getByLabel("Why does this warrant an incident?").fill("Repeated failed journeys establish customer impact.");
  await page.getByRole("button", { name: "Create incident", exact: true }).click();
  await page.waitForURL(u => /^\/ui\/incidents\/[a-f0-9-]+\/$/.test(u.pathname));
  await expect(page.getByRole("heading", { name: title, exact: true })).toBeVisible();
  await expect(page.getByText("Representative journey checked", { exact: true })).toBeVisible();
  // One case (ADR-069): the same page and history carry on; the incident clock starts here.
  await expect(page.getByText(/^Incident since /)).toBeVisible();
  await page.getByLabel("Add to the history").fill("Post-promotion investigation continues in the same history.");
  await page.getByRole("button", { name: "Add note", exact: true }).click();
  await expect(page.getByText("Post-promotion investigation continues in the same history.", { exact: true })).toBeVisible();

  for (const viewport of [{ width: 390, height: 844 }, { width: 1440, height: 1000 }]) {
    await page.setViewportSize(viewport);
    for (const url of [assessmentUrl, `${BASE}/ui/assessments/`, `${BASE}/ui/assessments/new/`]) {
      await page.goto(url);
      await page.waitForLoadState("networkidle");
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
      const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
      expect(results.violations.map(v => ({ id: v.id, help: v.help, nodes: v.nodes.map(n => n.html) }))).toEqual([]);
    }
  }
  if (process.env.ASSESSMENT_SCREENSHOT_DIR) {
    await page.goto(assessmentUrl);
    await page.waitForLoadState("networkidle");
    await page.screenshot({ path: `${process.env.ASSESSMENT_SCREENSHOT_DIR}/assessment-desktop.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: `${process.env.ASSESSMENT_SCREENSHOT_DIR}/assessment-mobile.png`, fullPage: true });
  }
});

test("the answer: recorded on the case, measured on the reports page (ADR-085)", { tag: "@local" }, async ({ page }) => {
  await page.goto(`${BASE}/api-auth/login/?next=/ui/assessments/`);
  await page.fill("#id_username", process.env.SMOKE_USER || "t1a");
  await page.fill("#id_password", PASS);
  await page.locator("form").filter({ has: page.locator("#id_username") }).evaluate((f: HTMLFormElement) => f.requestSubmit());
  await page.waitForURL((u) => u.pathname === "/ui/assessments/");

  await page.goto(`${BASE}/ui/assessments/new/`);
  await page.getByLabel("What needs assessment?").fill(`Answer journey ${Date.now()}`);
  await page.getByLabel("Customer / partner").fill("Example Customer");
  await page.getByLabel("Service / line of business").fill("Checkout");
  await page.getByLabel("Original signal").fill("Synthetic browser-test concern for the answer.");
  await page.getByRole("button", { name: "Create assessment", exact: true }).click();
  await page.waitForURL(/\/ui\/assessments\/[a-f0-9-]+\/$/);

  await page.getByText("Answer", { exact: true }).click();
  await expect(page.getByText(/Not answered yet/)).toBeVisible();
  await page.locator("#answer-responsibility").selectOption("vendor");
  await page.locator("#answer-impact").selectOption("moderate");
  await page.locator("#answer-fault_domain").selectOption("environment");
  await page.locator("#answer-reason").fill("The payment supplier's API is timing out for a fifth of checkouts.");
  await page.getByRole("button", { name: "Save answer", exact: true }).click();
  await expect(page.getByText("Answer · answered", { exact: true })).toBeVisible();
  await page.getByText("Answer · answered", { exact: true }).click();
  await expect(page.getByText(/a supplier's, moderate impact, environment/).first()).toBeVisible();
  await page.screenshot({ path: "test-results/answer-panel.png", fullPage: false });

  // ADR-086: a supplier's moderate problem routes to the supplier; with no contact on file it's skipped, visibly.
  const routes = page.getByRole("region", { name: "Routes" });
  await expect(routes.getByText(/Tell the supplier/)).toBeVisible();
  // Change the answer to ours: a bug is drafted with a timer, and a person can cancel it.
  // (The Answer panel is still open from the check above.)
  await page.locator("#answer-responsibility").selectOption("internal");
  await page.locator("#answer-impact").selectOption("low");
  await page.locator("#answer-reason").fill("It's our retry loop after all.");
  await page.getByRole("button", { name: "Save answer", exact: true }).click();
  await expect(routes.getByText("Open a bug · draft")).toBeVisible();
  await expect(routes.getByText(/unless someone changes or cancels it/)).toBeVisible();
  await routes.screenshot({ path: "test-results/routes-panel.png" });
  await routes.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("region", { name: "Routes" }).getByText("Open a bug · cancelled")).toBeVisible();

  // ADR-088: lift Watch's own telemetry quiet mode for this case (seeded flag), then restore it.
  const quiet = page.getByRole("region", { name: "Telemetry quiet mode" });
  await quiet.getByLabel("Service").selectOption("watch");
  await quiet.getByRole("button", { name: "Lift quiet mode" }).click();
  const lifted = page.getByRole("region", { name: "Telemetry quiet mode" });
  await expect(lifted.getByText("watch · Active")).toBeVisible();
  await expect(lifted.getByText(/telemetry-quiet-mode-watch: .* → debug, until the case closes/)).toBeVisible();
  await lifted.screenshot({ path: "test-results/quiet-panel.png" });
  expect((await new AxeBuilder({ page }).include('[aria-labelledby="quiet-heading"]').analyze()).violations).toEqual([]);
  await lifted.getByRole("button", { name: "Restore quiet mode" }).click();
  await expect(page.getByRole("region", { name: "Telemetry quiet mode" }).getByText("watch · Restored")).toBeVisible();

  await page.goto(`${BASE}/ui/reports/`);
  const section = page.getByRole("region", { name: "The answer" });
  await expect(section.getByRole("heading", { name: "The answer" })).toBeVisible();
  await expect(section.getByText("Time to answer · median")).toBeVisible();
  await expect(section.getByText("Answer quality")).toBeVisible();
  await expect(section.getByText("Time to act · median")).toBeVisible();
  await section.screenshot({ path: "test-results/answer-report.png" });
  const results = await new AxeBuilder({ page }).include('[aria-label="The answer"]').analyze();
  expect(results.violations).toEqual([]);
});
