// Watch status page (ADR-011, #75): plain JavaScript, no framework and no CDN. Public posture is a
// health banner only (incident counts aren't for public eyes) plus the self-service report/check
// form (ADR-027). Health is pushed live over SSE from /api/status/stream (ADR-024), polling
// /api/status where EventSource is unavailable. Honest degradation (ADR-005): a loud banner and a
// pointer to the team's documented fallback when the backend is unreachable; amber when a
// dependency degrades.
const API = (window.WATCH_API || "http://localhost:8010").replace(/\/$/, "");
const POLL_MS = 10000;
const $ = (id) => document.getElementById(id);

const BANNER = "mb-5 rounded-lg border p-4 font-semibold";
const STATES = {
  ok: `${BANNER} border-status-resolved/50 text-status-resolved`,
  degraded: `${BANNER} border-status-ack/50 text-status-ack`,
  unreachable: `${BANNER} border-status-open/60 text-status-open`,
};

function banner(state, title, detail = "") {
  const node = $("banner");
  node.dataset.state = state;
  node.className = STATES[state];
  node.textContent = title;
  if (detail) {
    const small = document.createElement("small");
    small.className = "mt-1 block text-sm font-normal text-ink";
    small.textContent = detail;
    node.append(small);
  }
}

function show({ reachable, ok, data }) {
  if (!reachable) {
    banner("unreachable", "Backend unreachable — this page may be stale.",
      "Follow your team's documented fallback for live incident work until Watch is back.");
  } else if (!ok || data?.status === "degraded") {
    const down = data?.checks ? Object.entries(data.checks).filter(([, up]) => !up).map(([name]) => name).join(", ") : "a dependency";
    banner("degraded", `Degraded — ${down} unavailable.`, "Intake still captures; the worked-incident view may lag.");
  } else {
    banner("ok", "All systems operational");
  }
  if (data?.generated_at) $("updated").textContent = `updated ${new Date(data.generated_at).toLocaleTimeString()}`;
}

async function fetchStatus() {
  try {
    const res = await fetch(`${API}/api/status`, { cache: "no-store" });
    const data = await res.json().catch(() => null);
    return { reachable: true, ok: res.ok, data };
  } catch {
    return { reachable: false, ok: false, data: null };
  }
}

function watchStatus() {
  if (typeof EventSource === "undefined") {
    const tick = async () => show(await fetchStatus());
    tick();
    setInterval(tick, POLL_MS);
    return;
  }
  // One long-lived SSE connection; EventSource reconnects on its own after a drop (ADR-024).
  const es = new EventSource(`${API}/api/status/stream`);
  es.addEventListener("status", (event) => {
    try {
      const data = JSON.parse(event.data);
      show({ reachable: true, ok: data.status !== "degraded", data });
    } catch { /* ignore a malformed frame */ }
  });
  es.onerror = () => show({ reachable: false, ok: false, data: null });
}

// --- Report an incident / check a session (ADR-027) ---------------------------------------------
let mode = "incident";

function setMode(next) {
  mode = next;
  document.querySelectorAll("[role=tab]").forEach((tab) => tab.setAttribute("aria-selected", String(tab.dataset.mode === next)));
  document.querySelectorAll("[data-for]").forEach((group) => {
    const on = group.dataset.for === next;
    group.classList.toggle("hidden", !on); // a class, not [hidden]: the group's `grid` would win
    group.querySelectorAll("input, textarea").forEach((field) => {
      field.disabled = !on;
      if (field.id === "title" || field.id === "session") field.required = on;
    });
  });
  result("", "");
}

function result(text, tone) {
  const node = $("result");
  node.textContent = text;
  node.className = `text-sm ${tone === "ok" ? "text-status-resolved" : "text-status-open"}`;
}

async function submit(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button[type=submit]");
  const incident = mode === "incident";
  const body = incident ? { title: $("title").value, detail: $("detail").value } : { session: $("session").value.trim() };
  button.disabled = true;
  button.textContent = "Sending…";
  try {
    const res = await fetch(`${API}${incident ? "/api/report/incident" : "/api/report/check"}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => null);
    if (res.status === 429) result("Too many submissions — please wait a moment and retry.", "error");
    else if (!res.ok) result(data ? Object.values(data).flat().join(" ") : "Submission failed.", "error");
    else {
      const ref = (data?.id || "").slice(0, 8);
      result(`Thanks — received${ref ? ` (ref ${ref})` : ""}.`, "ok");
      form.reset();
    }
  } catch {
    result("Could not reach Watch.", "error");
  } finally {
    button.disabled = false;
    button.textContent = "Submit";
  }
}

$("theme").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("watch-theme", next); } catch { /* not saved */ }
});
document.querySelectorAll("[role=tab]").forEach((tab) => tab.addEventListener("click", () => setMode(tab.dataset.mode)));
$("report").addEventListener("submit", submit);
setMode("incident");
watchStatus();
