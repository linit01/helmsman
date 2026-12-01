"""Tests for the deterministic rules engine (rules.py).

Currently focused on R007 (single mode + delay/wait), whose finding has to
distinguish a deliberate re-alert cooldown from an accidental dropped run.
"""

from datetime import datetime, timezone

from custom_components.helmsman.models import AutomationInfo
from custom_components.helmsman.rules import (
    RuleContext,
    rule_single_mode_with_waits,
    run_rules,
)


def _ctx() -> RuleContext:
    return RuleContext(
        known_entity_ids=set(),
        unavailable_entity_ids=set(),
        now=datetime(2026, 8, 24, tzinfo=timezone.utc),
        stale_days=30,
    )


def _info(raw_config: dict, mode: str = "single") -> AutomationInfo:
    return AutomationInfo(
        entity_id="automation.alarm_alert",
        alias="Alarm activated alert",
        automation_id="1",
        state="on",
        last_triggered=None,
        mode=mode,
        raw_config=raw_config,
    )


_COOLDOWN_ACTIONS = [
    {"action": "notify.mobile_app_iphone16promax", "data": {"message": "hi"}},
    {"delay": "00:15:00"},
]


def test_r007_flags_single_mode_with_delay():
    findings = rule_single_mode_with_waits(
        _info({"actions": _COOLDOWN_ACTIONS}), _ctx()
    )
    assert len(findings) == 1
    assert findings[0].rule_id == "single_mode_with_waits"


def test_r007_silent_max_exceeded_declares_intent():
    """A notify-then-delay cooldown with `max_exceeded: silent` is correct
    by design — dropping re-triggers in the window IS the feature."""
    findings = rule_single_mode_with_waits(
        _info({"actions": _COOLDOWN_ACTIONS, "max_exceeded": "silent"}),
        _ctx(),
    )
    assert findings == []


def test_r007_silent_is_case_insensitive():
    findings = rule_single_mode_with_waits(
        _info({"actions": _COOLDOWN_ACTIONS, "max_exceeded": "SILENT"}),
        _ctx(),
    )
    assert findings == []


def test_r007_still_flags_other_max_exceeded_values():
    """Anything but `silent` still lets HA log the overrun, so the nudge
    stays useful — only an explicit silence is a waiver."""
    findings = rule_single_mode_with_waits(
        _info({"actions": _COOLDOWN_ACTIONS, "max_exceeded": "warning"}),
        _ctx(),
    )
    assert len(findings) == 1


def test_r007_ignores_non_single_modes():
    findings = rule_single_mode_with_waits(
        _info({"actions": _COOLDOWN_ACTIONS}, mode="restart"), _ctx()
    )
    assert findings == []


def test_r007_ignores_actions_without_waits():
    findings = rule_single_mode_with_waits(
        _info({"actions": [{"action": "light.turn_on"}]}), _ctx()
    )
    assert findings == []


def test_r007_finds_waits_in_legacy_action_key():
    findings = rule_single_mode_with_waits(
        _info({"action": [{"wait_template": "{{ true }}"}]}), _ctx()
    )
    assert len(findings) == 1


def _unavailable_info(state: str) -> AutomationInfo:
    """A fan automation whose only referenced device is powered off."""
    return AutomationInfo(
        entity_id="automation.mushroom_dark_tent_fan",
        alias="Mushroom Dark tent Fan automation",
        automation_id="2",
        state=state,
        last_triggered=None,
        mode="single",
        raw_config={
            "triggers": [{"trigger": "state", "entity_id": "fan.dark_tent"}],
            "actions": [{"action": "fan.turn_on", "target": {"entity_id": "fan.dark_tent"}}],
        },
        referenced_entities={"fan.dark_tent"},
    )


def _unavailable_ctx() -> RuleContext:
    return RuleContext(
        known_entity_ids={"fan.dark_tent"},
        unavailable_entity_ids={"fan.dark_tent"},
        now=datetime(2026, 12, 1, tzinfo=timezone.utc),
        stale_days=30,
    )


def test_run_rules_tags_enabled_automation_findings():
    findings = run_rules([_unavailable_info("on")], _unavailable_ctx())
    assert findings, "expected an unavailable-entity finding"
    assert all(f.automation_enabled for f in findings)
    assert all(f.as_dict()["enabled"] is True for f in findings)


def test_run_rules_marks_disabled_automation_findings():
    """A switched-off automation is flagged but tagged disabled, so the
    repair passes leave it alone (the grow-tent fan is powered down)."""
    findings = run_rules([_unavailable_info("off")], _unavailable_ctx())
    assert findings, "disabled automations are still surfaced"
    assert all(not f.automation_enabled for f in findings)
    assert all(f.as_dict()["enabled"] is False for f in findings)
