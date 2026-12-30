"""The issue tracker behind the answer's "open a bug" route (ADR-086): Jira's REST API v2, the subset Watch
needs (create an issue). Locally it talks to the stand-in in `local/jira-standin/`, which speaks the same
subset, so the whole route runs without a Jira account. No URL configured means no tracker: the route
fails with a reason a person can see, never silently."""
import requests
from django.conf import settings

PRIORITY = {"low": "Low", "moderate": "Medium", "high": "High"}
TIMEOUT = 10


class TrackerError(Exception):
    pass


def configured() -> bool:
    return bool(settings.JIRA_URL)


def _auth():
    return (settings.JIRA_USER, settings.JIRA_TOKEN) if settings.JIRA_USER else None


def create_issue(summary: str, description: str, *, impact: str, labels: list[str]) -> str:
    """Open an issue and return its key (e.g. WATCH-12)."""
    if not configured():
        raise TrackerError("No issue tracker is configured (JIRA_URL).")
    fields = {"project": {"key": settings.JIRA_PROJECT}, "issuetype": {"name": settings.JIRA_ISSUE_TYPE},
              "summary": summary[:255], "description": description, "labels": labels}
    if impact in PRIORITY:
        fields["priority"] = {"name": PRIORITY[impact]}
    try:
        resp = requests.post(f"{settings.JIRA_URL}/rest/api/2/issue", json={"fields": fields}, auth=_auth(),
                             timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise TrackerError(f"The tracker couldn't be reached: {exc.__class__.__name__}.") from exc
    if resp.status_code != 201:
        raise TrackerError(f"The tracker refused the issue (HTTP {resp.status_code}).")
    try:
        return str(resp.json()["key"])
    except (ValueError, KeyError) as exc:
        raise TrackerError("The tracker's answer had no issue key.") from exc


def browse_url(key: str) -> str:
    return f"{settings.JIRA_URL}/browse/{key}" if configured() else ""
