"""Tests for review outcome notes (reviewer.py).

A "no suggestion" outcome used to reach the panel as a bare "suggested no
changes", hiding the model's reasoning — whether it judged the automation
fine or gave up because a device was missing. The note now carries the
model's own explanation.
"""

from custom_components.helmsman.models import AutomationInfo
from custom_components.helmsman.reviewer import _decline_reason, review_automation


class FakeClient:
    model = "fake-model"

    def __init__(self, responses):
        self._responses = list(responses)

    async def chat_structured_messages(self, messages, schema, timeout_s, temperature):
        return self._responses.pop(0)


def _info():
    return AutomationInfo(
        entity_id="automation.porch",
        alias="Porch light",
        automation_id="1",
        state="on",
        last_triggered=None,
        mode="single",
        raw_config={
            "triggers": [{"trigger": "state", "entity_id": "binary_sensor.door"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}}],
        },
    )


async def _review(hass, responses):
    return await review_automation(
        hass, FakeClient(responses), _info(), [], {"binary_sensor.door", "light.porch"},
        timeout_s=60, temperature=0.2,
    )


async def test_no_change_note_includes_model_explanation(hass):
    suggestion, note = await _review(
        hass,
        [{"has_suggestion": False, "summary": "", "explanation": "Already uses modern syntax."}],
    )
    assert suggestion is None
    assert note == "Model reviewed it and suggested no changes: Already uses modern syntax."


async def test_no_change_note_without_explanation_is_unchanged(hass):
    _, note = await _review(
        hass, [{"has_suggestion": False, "summary": "", "explanation": "  "}]
    )
    assert note == "Model reviewed it and suggested no changes"


async def test_withdrawal_note_keeps_problem_and_adds_reason(hass):
    _, note = await _review(
        hass,
        [
            {"has_suggestion": True, "summary": "x", "explanation": "x",
             "improved_config": {"triggers": []}},
            {"has_suggestion": False, "summary": "",
             "explanation": "No replacement door sensor exists."},
        ],
    )
    assert note.startswith("Model withdrew its proposal after rejection (")
    assert note.endswith("— model said: No replacement door sensor exists.")


def test_decline_reason_falls_back_to_summary_and_caps_length():
    assert _decline_reason({"explanation": "", "summary": "Fine as is"}) == "Fine as is"
    long = _decline_reason({"explanation": "word " * 200})
    assert len(long) == 300 and long.endswith("…")
    assert _decline_reason({"explanation": "a\n\n  b"}) == "a b"
