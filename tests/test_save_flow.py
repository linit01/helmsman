"""End-to-end tests for saving through HA's automation config API.

They make the same calls as the panel: a prepare command, a POST to the
config API, then helmsman/saved. Helmsman itself must never write
automations.yaml.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import dump, load_yaml
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.helmsman import reviewer
from custom_components.helmsman.const import DOMAIN
from custom_components.helmsman.models import (
    AutomationInfo,
    Draft,
    Suggestion,
)

ENTITY = "automation.porch"
SECRET = "webhook-secret-4711"


def _config(alias="Porch", light="light.old", **extra):
    return {
        "alias": alias,
        "triggers": [{"trigger": "webhook", "webhook_id": SECRET}],
        "actions": [
            {"action": "homeassistant.turn_on", "target": {"entity_id": light}}
        ],
        **extra,
    }


def _suggestion(config):
    return Suggestion(
        automation_entity_id=ENTITY,
        alias="Porch",
        summary="Use the new light",
        explanation=f"Keeps {SECRET}",
        improved_config=config,
        improved_yaml=dump(config),
        model="test",
        created_at=dt_util.utcnow(),
    )


class Panel:
    """Python stand-in for the panel's _save()."""

    def __init__(self, hass, ws, http, coordinator, path):
        self.hass, self.ws, self.http = hass, ws, http
        self.coordinator, self.path = coordinator, path

    async def call(self, command, **data):
        await self.ws.send_json_auto_id(
            {"type": f"{DOMAIN}/{command}", **data}
        )
        return await self.ws.receive_json()

    async def post(self, prepared):
        return await self.http.post(
            f"/api/config/automation/config/{prepared['automation_id']}",
            json=prepared["config"],
        )

    async def save(self, command, **data):
        msg = await self.call(command, **data)
        assert msg["success"], msg
        response = await self.post(msg["result"])
        assert response.status == 200, await response.text()
        msg = await self.call(
            "saved", automation_id=msg["result"]["automation_id"]
        )
        assert msg["success"], msg
        await self.hass.async_block_till_done()
        return msg["result"]["entity_id"]

    def stored(self):
        return load_yaml(self.path)

    def light(self):
        return self.stored()[0]["actions"][0]["target"]["entity_id"]


@pytest.fixture
async def panel(hass, tmp_path, hass_ws_client, hass_client, hass_storage):
    """Helmsman set up next to a real automations.yaml."""
    hass.config.config_dir = str(tmp_path)
    path = tmp_path / "automations.yaml"
    path.write_text(dump([{"id": "porch", **_config()}]))
    (tmp_path / "configuration.yaml").write_text(
        "automation: !include automations.yaml\n"
    )
    hass.states.async_set("light.old", "on")
    hass.states.async_set("light.new", "on")
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(
        hass, "automation", {"automation": load_yaml(str(path))}
    )
    assert await async_setup_component(hass, "config", {})
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    with patch(
        "custom_components.helmsman.async_register_panel", AsyncMock()
    ), patch(
        "homeassistant.setup._async_process_dependencies",
        AsyncMock(return_value=[]),
    ):
        # The frontend package is not needed for these tests.
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    yield Panel(
        hass,
        await hass_ws_client(hass),
        await hass_client(),
        entry.runtime_data,
        str(path),
    )
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_apply_rollback_and_undo(hass, panel):
    """Apply, roll back and undo, all saved through the config API."""
    held = panel.coordinator.suggestions
    held[ENTITY] = _suggestion(_config(light="light.new", id="porch"))

    msg = await panel.call("prepare_apply", entity_id=ENTITY)
    assert msg["success"], msg
    assert panel.light() == "light.old", "preparing must not write the file"
    assert ENTITY in held, "the suggestion is kept until it is saved"

    assert await panel.save("prepare_apply", entity_id=ENTITY) == ENTITY
    assert panel.light() == "light.new"
    assert ENTITY not in held
    assert hass.states.get(ENTITY).state == "on"

    await panel.save("prepare_rollback", entity_id=ENTITY)
    assert panel.light() == "light.old"
    await panel.save("prepare_rollback", entity_id=ENTITY)
    assert panel.light() == "light.new"
    assert len(panel.stored()) == 1


async def test_replace_entities(panel):
    """Replacements go through the same path."""
    await panel.save(
        "prepare_replace",
        entity_id=ENTITY,
        replacements={"light.old": "light.new"},
    )
    assert panel.light() == "light.new"


async def test_failed_save_keeps_older_snapshot_reachable(panel):
    """A rejected POST must not make the next rollback a no-op."""
    await panel.save(
        "prepare_replace",
        entity_id=ENTITY,
        replacements={"light.old": "light.new"},
    )
    for _ in range(3):
        msg = await panel.call(
            "prepare_replace",
            entity_id=ENTITY,
            replacements={"light.new": "light.old"},
        )
        bad = {**msg["result"], "config": {"triggers": "nonsense"}}
        assert (await panel.post(bad)).status == 400
    assert panel.light() == "light.new"

    report = (await panel.call("report"))["result"]
    assert report["snapshots"][0]["count"] == 2
    await panel.save("prepare_rollback", entity_id=ENTITY)
    assert panel.light() == "light.old"


async def _hold_draft(panel):
    draft = Draft(
        draft_id="d1",
        alias="New one",
        summary="",
        explanation="",
        config=_config(alias="New one", light="light.new"),
        yaml="",
        source="describe",
        model="test",
        created_at=dt_util.utcnow(),
    )
    panel.coordinator.drafts["d1"] = draft


async def test_create_draft_disabled(hass, panel):
    """A new automation is appended and ends up turned off."""
    await _hold_draft(panel)
    entity_id = await panel.save("prepare_create", draft_id="d1")
    assert hass.states.get(entity_id).state == "off"
    assert [a["id"] for a in panel.stored()] == ["porch", "d1"]
    assert not panel.coordinator.drafts

    await hass.services.async_call(
        "automation", "turn_on", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "on"


async def test_create_draft_disabled_when_panel_disappears(hass, panel):
    """No helmsman/saved call: still off, and a retry adds no duplicate."""
    await _hold_draft(panel)
    msg = await panel.call("prepare_create", draft_id="d1")
    assert (await panel.post(msg["result"])).status == 200
    await hass.async_block_till_done()
    assert hass.states.get("automation.new_one").state == "off"

    await panel.save("prepare_create", draft_id="d1")
    assert [a["id"] for a in panel.stored()] == ["porch", "d1"]
    assert hass.states.get("automation.new_one").state == "off"


@pytest.mark.parametrize(
    ("stored", "error"),
    [([], "not in automations.yaml"), ([{"id": 123}], "not quoted")],
)
async def test_refuses_ids_the_api_would_duplicate(panel, stored, error):
    """The config API appends unknown ids, so those must be refused."""
    with open(panel.path, "w", encoding="utf-8") as handle:
        handle.write(dump(stored))
    panel.coordinator.suggestions[ENTITY] = _suggestion(_config(id="123"))
    msg = await panel.call("prepare_apply", entity_id=ENTITY)
    assert not msg["success"]
    assert error in msg["error"]["message"]


async def test_sensor_does_not_expose_config(hass, panel):
    """Every user can read attributes; the config is for admins only."""
    panel.coordinator.suggestions[ENTITY] = _suggestion(_config(id="porch"))
    panel.coordinator.async_update_listeners()
    await hass.async_block_till_done()
    states = [
        s
        for s in hass.states.async_all("sensor")
        if "suggestions" in s.attributes
    ]
    assert len(states) == 1
    assert states[0].state == "1"
    assert states[0].attributes["suggestions"] == [
        {
            "automation": ENTITY,
            "alias": "Porch",
            "summary": "Use the new light",
        }
    ]
    report = (await panel.call("report"))["result"]
    assert SECRET in report["suggestions"][0]["improved_yaml"]


async def test_rejected_proposal_log_has_no_config(hass, caplog):
    """The rejection log names the entity and error, never the config."""
    client = MagicMock(model="test")
    client.chat_structured_messages = AsyncMock(
        return_value={
            "has_suggestion": True,
            "improved_config": _config(description="changed"),
        }
    )
    info = AutomationInfo(
        entity_id=ENTITY,
        alias="Porch",
        automation_id="porch",
        state="on",
        last_triggered=None,
        mode="single",
        raw_config=_config(),
        referenced_entities={"light.old"},
    )
    with caplog.at_level(logging.DEBUG), patch.object(
        reviewer, "ha_validation_error", AsyncMock(return_value="bad key")
    ):
        await reviewer.review_automation(
            hass,
            client,
            info,
            [],
            {"light.old", "light.new"},
            timeout_s=60,
            temperature=0.2,
        )
    assert f"Rejected proposal for {ENTITY}: bad key" in caplog.text
    assert SECRET not in caplog.text
