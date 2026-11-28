"""The /ui/ theme's template tags (#75, ADR-072): one token per meaning, the stage track, actors."""
from django import forms
from django.template import Context, Template

from incidents import ui
from incidents.templatetags import watch_ui


def test_pills_map_each_meaning_to_one_token():
    assert "text-tier-t2" in watch_ui.pill("T2")
    assert ">T2<" in watch_ui.pill("T2")
    assert "text-status-resolved" in watch_ui.pill("approved")
    assert "text-status-open" in watch_ui.pill("OPEN")
    assert "text-muted" in watch_ui.pill("something-new")
    assert ">Changes requested<" in watch_ui.pill("changes_requested")
    assert "●" in watch_ui.pill("incident", "Incident", dot=True)
    assert watch_ui.tone_text("P1") == "text-sev-p1"


def test_stage_track_ticks_done_stages_and_strikes_skipped_ones():
    html = watch_ui.stage_track("incident", True, True)
    assert "✓ Assessing" in html
    assert 'aria-current="step">Incident' in html
    direct = watch_ui.stage_track("incident", True, "")  # opened straight at the incident stage
    assert "line-through" in direct
    assert "(skipped)" in direct
    assert "✓ Assessing" not in direct
    closed = watch_ui.stage_track("closed", False, True)
    assert "Review<span class=\"sr-only\"> (skipped)" in closed
    assert 'aria-current="step">Closed' in watch_ui.stage_track("closed", True, True)
    assert 'aria-current="step">Assessing' in watch_ui.stage_track("unknown")


def test_actor_kinds():
    assert watch_ui.actor_kind("t2a") == "human"
    assert watch_ui.actor_kind("system:t1-assistant") == "ai"
    assert watch_ui.actor_kind("system:auto-escalation") == "system"
    assert watch_ui.actor_kind("") == "system"
    assert watch_ui.actor_class("t2a") == "text-actor-human"


class _Form(forms.Form):
    name = forms.CharField()
    agree = forms.BooleanField()
    upload = forms.FileField()


def test_styled_puts_the_recipe_on_each_widget():
    html = Template("{{ form.name|styled }}{{ form.agree|styled }}{{ form.upload|styled }}").render(Context({"form": _Form()}))
    assert ui.INPUT in html
    assert ui.CHECK in html
    assert ui.FILE in html
    assert ui.recipes(None)["ui"]["btn"] == ui.RECIPES["btn"]
