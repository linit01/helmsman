"""Tests for the entity-state hints in LLM inventories (collector.py).

Without state, no model can tell a count sensor from a severity string or
know a select's options — both a 7b and a 14b guessed `to: "severe"` for
a count sensor. The hints give the model the value domain.
"""

from custom_components.helmsman.collector import entity_hint, inventory_lines


async def test_hint_numeric_sensor_with_unit_and_class(hass):
    hass.states.async_set(
        "sensor.temp",
        "21.5",
        {"unit_of_measurement": "°C", "device_class": "temperature"},
    )
    assert entity_hint(hass, "sensor.temp") == (
        "state: 21.5 °C, device_class: temperature"
    )


async def test_hint_select_lists_options_capped(hass):
    options = [f"opt{i}" for i in range(15)]
    hass.states.async_set("input_select.mode", "opt0", {"options": options})
    hint = entity_hint(hass, "input_select.mode")
    assert hint.startswith("state: opt0, options: [opt0, ")
    assert "opt11" in hint and "opt12" not in hint
    assert "+3 more" in hint


async def test_hint_skips_timestamp_state_domains(hass):
    hass.states.async_set("button.reboot", "2026-12-12T10:00:00+00:00")
    assert entity_hint(hass, "button.reboot") == ""


async def test_hint_truncates_long_state(hass):
    hass.states.async_set("sensor.long", "x" * 100)
    hint = entity_hint(hass, "sensor.long")
    assert len(hint) < 60 and hint.endswith("…")


async def test_hint_missing_entity_is_empty(hass):
    assert entity_hint(hass, "sensor.nope") == ""


async def test_inventory_lines_include_name_and_hint(hass):
    hass.states.async_set("sensor.nws_alerts", "0", {"friendly_name": "NWS Alerts"})
    assert inventory_lines(hass, [("sensor.nws_alerts", "NWS Alerts")]) == [
        "- sensor.nws_alerts (NWS Alerts) — state: 0"
    ]
