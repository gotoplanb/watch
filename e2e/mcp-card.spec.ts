import { test, expect, Page } from "@playwright/test";
import { readFileSync } from "fs";
import { join } from "path";

// The MCP Apps case card (ADR-084, F-087) in a stand-in chat host. No server needed: this page plays the
// host's side of MCP Apps (ui/initialize, the tool result, tools/call, ui/message, ui/open-link) around the
// card's real HTML in a sandboxed iframe, the way Claude draws it. Names are invented.
const CARD = readFileSync(join(__dirname, "..", "backend", "incidents", "mcp_cards", "case.html"), "utf8");

const inMinutes = (m: number) => new Date(Date.now() + m * 60_000).toISOString();
const ago = (m: number) => new Date(Date.now() - m * 60_000).toISOString();

const CASE = {
  number: "CASE-0000-0042",
  title: "Checkout errors at 4% after a payments supplier degraded",
  stage: "incident",
  outcome: "",
  tier: "T2",
  acknowledged: false,
  needs_review: false,
  assignee: "t2a",
  source: "supplier",
  customer: "acme-co",
  service: "checkout",
  sla_deadline_at: inMinutes(12),
  triage: { verdict: "real", fault_domain: "supplier", responsibility: "external" },
  created_at: ago(40),
  link: "http://localhost:8010/ui/cases/42/",
  transitions: [
    { from: "/", to: "OPEN/T1", actor: "system", at: ago(40) },
    { from: "OPEN/T1", to: "OPEN/T2", actor: "system:auto-escalation", at: ago(18) },
  ],
  communications: [
    { id: "c0ffee00-0000-4000-8000-000000000001", state: "review", subject: "Checkout degraded: please verify impact",
      recipients: ["feed:acme"], verify: "impact", review_deadline: inMinutes(4), auto_send: true },
  ],
  customer_verification: [{ feed: "acme", impact: { verdict: "affected", details: "errors at 4%", at: ago(5) }, recovery: null }],
  history: [
    { kind: "feed_answer", actor: "feed:acme", body: "Affected: checkout errors at 4%. <img src=x onerror=alert(1)>", at: ago(5) },
    { kind: "escalated", actor: "system:auto-escalation", body: "Tier SLA deadline expired.", at: ago(18) },
    { kind: "signal", actor: "system", body: "supplier status page: degraded card authorisations", at: ago(40) },
  ],
};

async function host(page: Page, theme: "light" | "dark", data: object = CASE) {
  await page.setViewportSize({ width: 560, height: 900 });
  await page.setContent(`<!doctype html><body style="margin:0;padding:16px;background:${theme === "dark" ? "#0b0f14" : "#f4f6f9"}">
    <iframe id="card" sandbox="allow-scripts" style="width:100%;border:1px solid #8884;border-radius:12px;height:200px"></iframe></body>`);
  await page.evaluate(({ html, theme, data }) => {
    const frame = document.getElementById("card") as HTMLIFrameElement;
    const w = window as any;
    w.__log = [];
    const reply = (id: number, result: object) => frame.contentWindow!.postMessage({ jsonrpc: "2.0", id, result }, "*");
    const notify = (method: string, params: object) => frame.contentWindow!.postMessage({ jsonrpc: "2.0", method, params }, "*");
    window.addEventListener("message", (e) => {
      if (e.source !== frame.contentWindow) return;
      const m = e.data;
      w.__log.push(m);
      if (m.method === "ui/initialize") reply(m.id, { protocolVersion: "2026-01-26", hostCapabilities: {},
        hostInfo: { name: "stand-in", version: "0" }, hostContext: { theme, displayMode: "inline" } });
      if (m.method === "ui/notifications/initialized") notify("ui/notifications/tool-result",
        { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data });
      if (m.method === "ui/notifications/size-changed") frame.style.height = `${m.params.height}px`;
      if (m.method === "tools/call") reply(m.id, { content: [], structuredContent: { ...data, acknowledged: true } });
      if (m.method === "ui/message" || m.method === "ui/open-link") reply(m.id, {});
    });
    frame.srcdoc = html;
  }, { html: CARD, theme, data });
  return page.frameLocator("#card");
}

const sent = (page: Page, method: string) =>
  page.evaluate((method) => (window as any).__log.filter((m: any) => m.method === method), method);

test("the case card draws the incident and asks the chat to act", async ({ page }) => {
  const card = await host(page, "light");
  await expect(card.getByRole("heading", { name: CASE.title })).toBeVisible();
  await expect(card.getByText("not acknowledged")).toBeVisible();
  await expect(card.getByText(/^\d+:\d\d$/).first()).toBeVisible();  // the SLA clock ticks
  await expect(card.getByText("Checkout degraded: please verify impact")).toBeVisible();
  await expect(card.getByText(/sends in \d+:\d\d/)).toBeVisible();
  await expect(card.getByText("impact: affected — errors at 4%")).toBeVisible();
  await expect(card.locator(".rung.now")).toHaveText(/T2\s*now/);  // the escalation ladder: T1 passed, T2 now, T3 ahead
  await expect(card.locator(".rung")).toHaveCount(3);
  await expect(card.locator("dd", { hasText: "acme-co" })).toBeVisible();
  await expect(card.getByText("[object", { exact: false })).toHaveCount(0);
  // customer text is shown as text, never run
  await expect(card.getByText("<img src=x onerror=alert(1)>", { exact: false })).toBeVisible();
  await page.screenshot({ path: "test-results/mcp-card-light.png", fullPage: true });

  const [init] = await sent(page, "ui/initialize");
  expect(init.params.protocolVersion).toBe("2026-01-26");
  expect((await sent(page, "ui/notifications/size-changed")).length).toBeGreaterThan(0);

  // An action goes to the chat as the person's words, with the tier they saw.
  await card.getByRole("button", { name: "Escalate" }).click();
  await expect.poll(async () => (await sent(page, "ui/message")).length).toBe(1);
  const [ask] = await sent(page, "ui/message");
  expect(ask.params.role).toBe("user");
  expect(ask.params.content.text).toBe("Escalate CASE-0000-0042 (expected tier T2). Ask me for the reason first.");

  // A tap only looks: Refresh calls get_case and redraws.
  await card.getByRole("button", { name: "Refresh" }).click();
  await expect(card.getByText("acknowledged", { exact: true })).toBeVisible();
  const calls = await sent(page, "tools/call");
  expect(calls.map((c: any) => c.params.name)).toEqual(["get_case"]);
  expect(calls[0].params.arguments).toEqual({ number: "CASE-0000-0042" });

  await card.getByRole("button", { name: "Open in Watch" }).click();
  await expect.poll(async () => (await sent(page, "ui/open-link")).map((m: any) => m.params.url)).toEqual([CASE.link]);
});

test("the case card follows the host's dark theme", async ({ page }) => {
  const card = await host(page, "dark");
  await expect(card.getByRole("heading", { name: CASE.title })).toBeVisible();
  await expect(card.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.screenshot({ path: "test-results/mcp-card-dark.png", fullPage: true });
});

test("an error result shows the error, not a broken card", async ({ page }) => {
  const card = await host(page, "light", { error: "no case 'CASE-9'" });
  await expect(card.getByText("no case 'CASE-9'")).toBeVisible();
});
