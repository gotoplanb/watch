"""Badges, the stage track and actor colors for the /ui/ theme (#75). Each meaning maps to one token,
so a stage, tier, severity or state looks the same on every page. Class strings are written out in
full here (never built from parts) so the Tailwind CLI finds them."""
from django import template
from django.utils.html import format_html, format_html_join

register = template.Library()

PILL = "inline-flex items-center gap-1 whitespace-nowrap rounded-full border px-2 py-0.5 text-xs font-semibold"

TONES = {
    "open": "border-status-open/50 text-status-open",
    "ack": "border-status-ack/50 text-status-ack",
    "monitoring": "border-status-monitoring/50 text-status-monitoring",
    "resolved": "border-status-resolved/50 text-status-resolved",
    "noissue": "border-status-noissue/50 text-status-noissue",
    "review": "border-status-review/50 text-status-review",
    "T1": "border-tier-t1/50 text-tier-t1",
    "T2": "border-tier-t2/50 text-tier-t2",
    "T3": "border-tier-t3/50 text-tier-t3",
    "P1": "border-sev-p1/50 text-sev-p1",
    "P2": "border-sev-p2/50 text-sev-p2",
    "P3": "border-sev-p3/50 text-sev-p3",
    "P4": "border-sev-p4/50 text-sev-p4",
    "ai": "border-actor-ai/50 text-actor-ai",
    "race": "border-race-strong/60 text-race-strong",
    "neutral": "border-line text-muted",
}

# Words → tone, for the many small state fields (communications, engagements, checks, RCA sections…).
WORDS = {
    "assessing": "monitoring", "incident": "open", "review": "review", "closed": "noissue",
    "open": "open", "OPEN": "open", "new": "open", "failed": "open", "error": "open", "crit": "open",
    "breached": "open", "late": "open", "changes_requested": "ack", "real": "open",
    "acknowledged": "ack", "ack": "ack", "pending": "ack", "draft": "ack", "ai_draft": "ai", "warn": "ack",
    "awaiting_review": "ack", "scheduled": "ack", "suppressed": "noissue", "degraded": "ack",
    "monitoring": "monitoring", "investigating": "monitoring", "in_progress": "monitoring",
    "drafted": "monitoring", "engaged": "monitoring", "running": "monitoring", "info": "monitoring",
    "resolved": "resolved", "RESOLVED": "resolved", "sent": "resolved", "delivered": "resolved",
    "done": "resolved", "complete": "resolved", "completed": "resolved", "approved": "resolved",
    "final": "resolved", "passed": "resolved", "pass": "resolved", "ok": "resolved", "good": "resolved",
    "healthy": "resolved", "no_issue": "noissue", "false_positive": "noissue", "empty": "neutral",
    "expired": "noissue", "cancelled": "noissue", "dismissed": "noissue", "race": "race",
}


def tone(value) -> str:
    key = str(value or "")
    return TONES.get(key) or TONES.get(WORDS.get(key, WORDS.get(key.lower(), "neutral")), TONES["neutral"])


@register.simple_tag
def pill(value, label=None, dot=False):
    """A status pill: `{% pill case.stage %}`, `{% pill case.tier %}`, `{% pill s.state "Check it" %}`."""
    text = label if label is not None else str(value or "—").replace("_", " ").capitalize()
    if str(value) in ("T1", "T2", "T3", "P1", "P2", "P3", "P4") and label is None:
        text = str(value)
    if dot:
        return format_html('<span class="{} {}"><span aria-hidden="true">●</span> {}</span>', PILL, tone(value), text)
    return format_html('<span class="{} {}">{}</span>', PILL, tone(value), text)


@register.filter
def tone_text(value) -> str:
    """Just the text color of a value's tone, for a word inside a sentence."""
    return tone(value).split()[-1]


STAGES = [("assessing", "Assessing"), ("incident", "Incident"), ("review", "Review"), ("closed", "Closed")]


@register.simple_tag
def stage_track(stage, reviewed=True):
    """`✓ Assessing › Incident › Review › Closed`, current step underlined (aria-current=step).
    A case that skips review shows it struck through once it's closed."""
    keys = [key for key, _ in STAGES]
    at = keys.index(stage) if stage in keys else 0
    items = []
    for i, (key, label) in enumerate(STAGES):
        if i:
            items.append(('<li aria-hidden="true" class="text-muted/50">{}</li>', ("›",)))
        if i < at:
            skipped = key == "review" and not reviewed
            css = "text-muted line-through" if skipped else "text-muted"
            items.append(('<li class="{}">{}{}</li>', (css, "" if skipped else "✓ ", label)))
        elif i == at:
            items.append(('<li class="font-semibold text-ink underline decoration-2 underline-offset-4" '
                          'aria-current="step">{}{}</li>', ("", label)))
        else:
            items.append(('<li class="text-muted">{}{}</li>', ("", label)))
    inner = format_html_join("", "{}", ((format_html(fmt, *args),) for fmt, args in items))
    return format_html('<ol class="flex flex-wrap items-center gap-1.5 text-xs" aria-label="Case stage">{}</ol>', inner)


@register.filter
def actor_kind(actor) -> str:
    """human | ai | system, from a history line's actor."""
    name = str(actor or "")
    if name.startswith("system:") and ("assistant" in name or name.endswith(":ai") or "triage" in name):
        return "ai"
    if not name or name.startswith("system") or name in ("argus", "intake", "monitor"):
        return "system"
    return "human"


ACTOR_TEXT = {"human": "text-actor-human", "ai": "text-actor-ai", "system": "text-actor-system"}


@register.filter
def actor_class(actor) -> str:
    return ACTOR_TEXT[actor_kind(actor)]


@register.filter
def styled(field):
    """Render a form field's widget with the theme's recipe: `{{ field|styled }}`."""
    from django import forms

    from incidents import ui
    widget = field.field.widget
    if isinstance(widget, (forms.CheckboxInput, forms.RadioSelect, forms.CheckboxSelectMultiple)):
        css = ui.CHECK
    elif isinstance(widget, forms.FileInput):
        css = ui.FILE
    else:
        css = ui.INPUT
    return field.as_widget(attrs={"class": css})
