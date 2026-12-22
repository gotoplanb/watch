import { test, expect, Page } from "@playwright/test";
import { readFileSync } from "fs";
import { join } from "path";

// Watch's MCP Apps card (ADR-084, F-087) in a stand-in chat host. No server needed: this page plays the
// host's side of MCP Apps (ui/initialize, the tool result, tools/call, ui/message, ui/open-link) around the
// card's real HTML in a sandboxed iframe, the way Claude draws it. Names are invented.
const CARD = readFileSync(join(__dirname, "..", "backend", "incidents", "mcp_cards", "card.html"), "utf8");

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

const DRAFT = {
  id: "c0ffee00-0000-4000-8000-000000000001", case: "CASE-0000-0042", purpose: "update", state: "review", revision: 2,
  auto_send: true, subject: "Checkout degraded: please verify impact", recipients: ["feed:acme"], verify: "impact",
  review_deadline: inMinutes(4), sla_deadline: inMinutes(30), sent_at: null, sent_by: "", is_automatic: false,
  body: "We're seeing checkout errors after our payments supplier degraded.\n\nCould you check your own error rates and tell us whether your customers are affected?",
  revisions: [{ version: 1, actor: "assistant", subject: "Checkout degraded", body: "...", created_at: ago(6) },
              { version: 2, actor: "t1a", subject: "Checkout degraded: please verify impact", body: "...", created_at: ago(2) }],
};

const CASES = [
  { number: "CASE-0000-0042", stage: "incident", tier: "T2", acknowledged: false, title: CASE.title, customer: "acme-co",
    service: "checkout", assignee: "t2a", created_at: ago(40) },
  { number: "CASE-0000-0041", stage: "assessing", tier: null, acknowledged: false, title: "Search latency above baseline",
    customer: "globex", service: "search", assignee: null, created_at: ago(70) },
];

const REVIEWS = [{ ...DRAFT, ai_drafted: false, drafted_by: "t1a" },
  { ...DRAFT, id: "c0ffee00-0000-4000-8000-000000000002", case: "CASE-0000-0041", subject: "Search is slower than usual",
    recipients: ["feed:globex"], verify: "", auto_send: false, review_deadline: inMinutes(22), ai_drafted: true, drafted_by: "assistant" }];

const FEED = { feed: "acme", next: 12, has_more: false, updates: [
  { cursor: 11, case: "CASE-0000-0040", service: "checkout", kind: "resolved", subject: "Resolved: card declines",
    body: "Card declines are back to normal.", sent_at: ago(600),
    request: { verify: "recovery", request_id: "r-1", answered: { verdict: "recovered", at: ago(590) } } },
  { cursor: 12, case: "CASE-0000-0042", service: "checkout", kind: "update", subject: DRAFT.subject, body: DRAFT.body,
    sent_at: ago(1), request: { verify: "impact", request_id: DRAFT.id, answered: null } },
] };

const RECORD = {
  case: "CASE-0000-0042", title: CASE.title, stage: "review", outcome: "resolved", resolved_at: ago(5),
  fixed_at_tier: "T2", resolve_reason: "Supplier recovered; checkout errors back to 0.4%.", tier_roles: {},
  exits: [
    { id: 101, kind: "escalation", from_tier: "T1", to_tier: "T2", at: ago(30), by: "person", actor: "7",
      reason: "Errors at 4% and climbing; needs payments expertise.", seconds_in_tier: 540, tier_limit_seconds: 900,
      mode: "highway", acknowledged_in_tier: true, timing: "on_time", needs_judgment: true, grade: null },
    { id: 102, kind: "resolution", from_tier: "T2", to_tier: "T2", at: ago(5), by: "person", actor: "8",
      reason: "Supplier recovered.", seconds_in_tier: 1500, tier_limit_seconds: 1200, mode: "highway",
      acknowledged_in_tier: true, timing: "on_time", needs_judgment: false, grade: null },
  ],
  triage_decisions: [{ id: "d-1", actor: "assistant", verdict: "real", responsibility: "external", confidence: 0.82,
    rationale: "Supplier status page and our error rate agree.", grade: { grade: "correct", justification: "Matched the evidence.", by: "t2a" } }],
};

const REPORT = {
  days: 14, start: ago(14 * 24 * 60), end: ago(0), assessments: 31, incidents: 12,
  outcomes: { promoted: 12, no_issue: 17, new: 2 }, conversion_percent: 38.7, automatic_no_issue: 9, human_reviewed: 22,
  automation_percent: 29.0, mtta_minutes: 3.4, mttr_minutes: 47.0, communications_sent: 18, auto_sent: 4,
  communication_sla_percent: 94.4, communications_overdue: 1, remediations: 5, remediations_complete: 3,
  remediations_overdue: 1, final_rcas: 2, recurrences: 1,
  daily_incidents: Object.fromEntries([[1, 1], [3, 2], [4, 4], [8, 1], [11, 3], [13, 1]].map(([d, n]) => [ago(d * 24 * 60).slice(0, 10), n])),
  source_counts: { supplier: 5, monitor: 4, operator: 2, wt: 1 },
  service_counts: { checkout: 7, search: 3, payments: 1, login: 1, catalog: 1, Unassigned: 1 },
  customer_counts: { "acme-co": 6, globex: 4, Unassigned: 2 },
};

// What the stand-in host answers when the card calls a tool itself. Lists arrive as {result: [...]}, as the SDK sends them.
const TOOLS: Record<string, object> = {
  get_case: { ...CASE, acknowledged: true },
  get_communication: DRAFT,
  list_cases: { result: CASES },
  list_pending_reviews: { result: REVIEWS },
  list_status_updates: FEED,
  get_escalation_record: RECORD,
  get_report: REPORT,
};

async function host(page: Page, theme: "light" | "dark", data: object = CASE, args: object = {}) {
  await page.setViewportSize({ width: 560, height: 900 });
  await page.setContent(`<!doctype html><body style="margin:0;padding:16px;background:${theme === "dark" ? "#0b0f14" : "#f4f6f9"}">
    <iframe id="card" sandbox="allow-scripts" style="width:100%;border:1px solid #8884;border-radius:12px;height:200px"></iframe></body>`);
  await page.evaluate(({ html, theme, data, tools, args }) => {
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
      if (m.method === "ui/notifications/initialized") {
        notify("ui/notifications/tool-input", { arguments: args });
        notify("ui/notifications/tool-result", { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data });
      }
      if (m.method === "ui/notifications/size-changed") frame.style.height = `${m.params.height}px`;
      if (m.method === "tools/call") reply(m.id, { content: [], structuredContent: tools[m.params.name] });
      if (m.method === "ui/message" || m.method === "ui/open-link") reply(m.id, {});
    });
    frame.srcdoc = html;
  }, { html: CARD, theme, data, tools: TOOLS, args });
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

test("a list of cases opens a case, and Back returns to the list", async ({ page }) => {
  const card = await host(page, "light", { result: CASES });
  await expect(card.getByRole("heading", { name: "2 cases" })).toBeVisible();
  await card.getByRole("button", { name: /Search latency above baseline/ }).isVisible();
  await page.screenshot({ path: "test-results/mcp-card-cases.png", fullPage: true });
  await card.getByRole("button", { name: /CASE-0000-0042/ }).click();
  await expect(card.getByRole("heading", { name: CASE.title })).toBeVisible();
  expect((await sent(page, "tools/call")).map((c: any) => c.params)).toEqual([{ name: "get_case", arguments: { number: "CASE-0000-0042" } }]);
  await card.getByRole("button", { name: "← Back" }).click();
  await expect(card.getByRole("heading", { name: "2 cases" })).toBeVisible();
  await expect(card.getByRole("button", { name: "← Back" })).toHaveCount(0);
});

test("the review queue opens a draft, whose actions go to the chat", async ({ page }) => {
  const card = await host(page, "light", { result: REVIEWS });
  await expect(card.getByRole("heading", { name: "Drafts waiting for review" })).toBeVisible();
  await expect(card.getByText("AI draft")).toBeVisible();
  await expect(card.getByText(/sends in \d+:\d\d/)).toBeVisible();
  await expect(card.getByText(/review window ends in \d+:\d\d/)).toBeVisible();
  await page.screenshot({ path: "test-results/mcp-card-reviews.png", fullPage: true });

  await card.getByRole("button", { name: /Checkout degraded: please verify impact/ }).click();
  await expect(card.getByRole("heading", { name: DRAFT.subject })).toBeVisible();
  await expect(card.getByText("version 2 by t1a", { exact: false })).toBeVisible();
  await expect(card.getByText("Could you check your own error rates", { exact: false })).toBeVisible();
  await expect(card.getByText("until it sends")).toBeVisible();
  await page.screenshot({ path: "test-results/mcp-card-draft.png", fullPage: true });

  await card.getByRole("button", { name: "Send it now" }).click();
  await expect.poll(async () => (await sent(page, "ui/message")).map((m: any) => m.params.content.text)).toEqual([
    `Send the draft "${DRAFT.subject}" on CASE-0000-0042 (communication ${DRAFT.id}, version 2) now.`]);
  await card.getByRole("button", { name: "Open the case" }).click();
  await expect(card.getByRole("heading", { name: CASE.title })).toBeVisible();
  expect((await sent(page, "tools/call")).map((c: any) => c.params.name)).toEqual(["get_communication", "get_case"]);
});

test("a customer's feed puts unanswered verification requests forward", async ({ page }) => {
  const card = await host(page, "light", FEED, { after: 0, limit: 50 });
  await expect(card.getByRole("heading", { name: "Status updates for acme" })).toBeVisible();
  await expect(card.getByText("1 waiting for your answer")).toBeVisible();
  await expect(card.locator(".item.request")).toHaveCount(1);
  await expect(card.locator(".item").first()).toContainText("CASE-0000-0042");  // newest first
  await expect(card.getByText("You answered recovered", { exact: false })).toBeVisible();
  await page.screenshot({ path: "test-results/mcp-card-feed.png", fullPage: true });
  await card.getByRole("button", { name: "Check and answer" }).click();
  await expect.poll(async () => (await sent(page, "ui/message")).map((m: any) => m.params.content.text)).toEqual([
    `Watch asks us to verify impact on CASE-0000-0042 (request ${DRAFT.id}). Check our own systems, tell me what you find, then answer.`]);
  await card.getByRole("button", { name: "Refresh" }).click();
  await expect.poll(async () => (await sent(page, "tools/call")).map((c: any) => c.params)).toEqual([
    { name: "list_status_updates", arguments: { after: 0, limit: 50 } }]);
});

test("a long feed shows the newest eight and every request still waiting", async ({ page }) => {
  const old = Array.from({ length: 12 }, (_, i) => ({ cursor: i + 1, case: `CASE-0000-01${String(i).padStart(2, "0")}`, service: "checkout",
    kind: "update", subject: `Old update ${i}`, body: "Earlier.", sent_at: ago(1000 - i) }));
  old[0].request = { verify: "impact", request_id: "r-old", answered: null } as any;
  const card = await host(page, "light", { feed: "acme", next: 12, has_more: false, updates: old });
  await expect(card.locator(".item")).toHaveCount(9);  // eight newest + the oldest, still unanswered
  await expect(card.getByText("3 older updates not shown")).toBeVisible();
  await expect(card.locator(".item.request")).toContainText("Old update 0");
});

test("the escalation record shows each tier against its limit and asks to grade", async ({ page }) => {
  const card = await host(page, "light", RECORD);
  await expect(card.getByRole("heading", { name: CASE.title })).toBeVisible();
  await expect(card.getByText("fixed at T2")).toBeVisible();
  await expect(card.getByText("9 min in T1 of a 15 min limit")).toBeVisible();
  await expect(card.getByRole("img", { name: "25 min of 20 min in T2" })).toBeVisible();
  await expect(card.getByText("25 min in T2 of a 20 min limit, 5 min over")).toBeVisible();
  await expect(card.getByText("by a person", { exact: false }).first()).toBeVisible();
  await expect(card.getByText("Matched the evidence. (t2a)", { exact: false })).toBeVisible();
  await expect(card.getByRole("button", { name: "Grade this triage" })).toHaveCount(0);  // already graded
  await page.screenshot({ path: "test-results/mcp-card-record.png", fullPage: true });
  await card.getByRole("button", { name: "Grade this escalation" }).click();
  await expect.poll(async () => (await sent(page, "ui/message")).map((m: any) => m.params.content.text)).toEqual([
    "Let's grade the T1 → T2 escalation on CASE-0000-0042 (exit 101). Show me the evidence, propose warranted, premature or undetermined with a one-line justification, and record it only when I agree."]);
  await card.getByRole("button", { name: "Refresh" }).click();
  await expect.poll(async () => (await sent(page, "tools/call")).map((c: any) => c.params)).toEqual([
    { name: "get_escalation_record", arguments: { number: "CASE-0000-0042" } }]);
});

test("the report shows the headline numbers and incidents per day", async ({ page }) => {
  const card = await host(page, "light", REPORT);
  await expect(card.getByRole("heading", { name: "The last 14 days" })).toBeVisible();
  await expect(card.locator(".tile", { hasText: "Time to resolve" })).toContainText("47 min");
  await expect(card.locator(".tile", { hasText: "Time to acknowledge" })).toContainText("3 min");
  await expect(card.locator(".tile", { hasText: "Became incidents" })).toContainText("39%");
  await expect(card.locator("svg.chart path.col")).toHaveCount(6);
  await expect(card.getByRole("img", { name: /Incidents per day: 12 over 1[45] days, peak 4/ })).toBeVisible();
  await expect(card.locator(".hbar", { hasText: "Other" })).toContainText("2");  // the five services after the top four
  await expect(card.getByText("1 recurrence", { exact: false })).toBeVisible();
  await page.screenshot({ path: "test-results/mcp-card-report.png", fullPage: true });
});

test("the report in dark mode", async ({ page }) => {
  const card = await host(page, "dark", REPORT);
  await expect(card.locator("svg.chart path.col")).toHaveCount(6);
  await page.screenshot({ path: "test-results/mcp-card-report-dark.png", fullPage: true });
});

test("a resolved case opens its escalation record", async ({ page }) => {
  const card = await host(page, "light", { ...CASE, stage: "review", outcome: "resolved", sla_deadline_at: null });
  await card.getByRole("button", { name: "Escalation record" }).click();
  await expect(card.getByText("Tier by tier")).toBeVisible();
  await expect.poll(async () => (await sent(page, "tools/call")).map((c: any) => c.params)).toEqual([
    { name: "get_escalation_record", arguments: { number: "CASE-0000-0042" } }]);
  await card.getByRole("button", { name: "← Back" }).click();
  await expect(card.getByRole("button", { name: "Escalation record" })).toBeVisible();
});
