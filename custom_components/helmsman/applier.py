"""Apply approved suggestions and manage config snapshots (MVP-3).

Helmsman never writes automations.yaml itself. After an explicit approval
the backend snapshots the current config to integration storage and hands
the new one to the panel, which saves it through the config API that Home
Assistant's own automation editor uses (validation, locking and reload
included). This module only reads the file, to take the snapshot.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import timedelta
from typing import Any, TypedDict

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml

from .const import DOMAIN, MAX_SNAPSHOTS_PER_AUTOMATION

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}_snapshots"
STORAGE_VERSION = 1
AUTOMATIONS_YAML = "automations.yaml"
AUTOMATION_DOMAIN = "automation"


class PreparedSave(TypedDict):
    """What the panel posts to the automation config API."""

    automation_id: str
    config: dict


class SnapshotStore:
    """Last-N config snapshots per automation, persisted to HA storage."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the backing Store; call async_load before use."""
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, Any] = {"snapshots": {}}

    async def async_load(self) -> None:
        """Load persisted snapshots."""
        data = await self._store.async_load()
        if isinstance(data, dict) and "snapshots" in data:
            self._data = data

    async def async_add(
        self, entity_id: str, config: dict, reason: str
    ) -> None:
        """Push a snapshot for an automation, newest first, capped.

        The save that follows can still fail in the panel. A retry then
        snapshots the same config again; replace it instead of letting
        duplicates push real history out.
        """
        entry = {
            "saved_at": dt_util.utcnow().isoformat(),
            "reason": reason,
            "config": config,
        }
        history: list = self._data["snapshots"].setdefault(entity_id, [])
        if history and history[0]["config"] == config:
            del history[0]
        history.insert(0, entry)
        del history[MAX_SNAPSHOTS_PER_AUTOMATION:]
        await self._store.async_save(self._data)

    async def async_prune(
        self, existing_entity_ids: set[str], max_age_days: int
    ) -> None:
        """Drop snapshots of deleted automations and stale history.

        The most recent snapshot per automation is always kept, so
        rollback stays available regardless of age.
        """
        cutoff = dt_util.utcnow() - timedelta(days=max_age_days)
        changed = False
        snapshots = self._data["snapshots"]
        for entity_id in list(snapshots):
            if entity_id not in existing_entity_ids:
                del snapshots[entity_id]
                changed = True
                continue
            history = snapshots[entity_id]
            kept = history[:1] + [
                entry
                for entry in history[1:]
                if (
                    dt_util.parse_datetime(entry.get("saved_at", ""))
                    or cutoff
                )
                > cutoff
            ]
            if len(kept) != len(history):
                snapshots[entity_id] = kept
                changed = True
        if changed:
            await self._store.async_save(self._data)

    def latest(
        self, entity_id: str, current: dict | None = None
    ) -> dict | None:
        """Most recent snapshot that differs from the current config.

        The newest snapshot equals the current config when a save failed
        after its snapshot was taken; restoring that would do nothing.
        """
        return next(
            (
                entry
                for entry in self._data["snapshots"].get(entity_id) or []
                if entry["config"] != current
            ),
            None,
        )

    def summaries(
        self, current_configs: dict[str, dict | None]
    ) -> list[dict[str, Any]]:
        """Per-automation summaries of what the panel can roll back to."""
        result = []
        for entity_id, history in self._data["snapshots"].items():
            entry = self.latest(entity_id, current_configs.get(entity_id))
            if entry is None:
                continue
            result.append(
                {
                    "automation": entity_id,
                    "count": len(history),
                    "latest_saved_at": entry["saved_at"],
                    "latest_reason": entry["reason"],
                }
            )
        return result


def _read_automations(path: str) -> list[dict]:
    """Read automations.yaml as a list (executor)."""
    if not os.path.isfile(path):
        raise HomeAssistantError(
            f"{AUTOMATIONS_YAML} not found; Helmsman can only apply changes "
            "to automations managed there (the automation editor's file)"
        )
    content = load_yaml(path)
    if content is None:
        return []
    if not isinstance(content, list):
        raise HomeAssistantError(f"{AUTOMATIONS_YAML} is not a list")
    return content


async def _async_current_config(
    hass: HomeAssistant, automation_id: str
) -> dict:
    """Return the stored config of one editor-managed automation.

    The config API appends an automation whose id it does not find, and it
    compares ids as strings. Refusing here keeps package/include-managed
    automations (and unquoted numeric ids) from being duplicated.
    """
    path = hass.config.path(AUTOMATIONS_YAML)
    items = await hass.async_add_executor_job(_read_automations, path)
    for item in items:
        if not isinstance(item, dict):
            continue
        stored_id = item.get("id")
        if stored_id == automation_id:
            return dict(item)
        if stored_id is not None and str(stored_id) == automation_id:
            raise HomeAssistantError(
                f"Automation id {automation_id} is not quoted in "
                f"{AUTOMATIONS_YAML}, so the automation editor cannot update "
                "it. Put the id in quotes and reload automations first"
            )
    raise HomeAssistantError(
        f"Automation id {automation_id} is not in {AUTOMATIONS_YAML}; "
        "Helmsman cannot apply changes to package/include-managed "
        "automations yet"
    )


async def async_prepare_config(
    hass: HomeAssistant,
    snapshots: SnapshotStore,
    entity_id: str,
    automation_id: str,
    new_config: dict,
    reason: str,
) -> PreparedSave:
    """Snapshot the current config and return the one the panel must save."""
    automation_id = str(automation_id)
    current = await _async_current_config(hass, automation_id)
    await snapshots.async_add(entity_id, current, reason)
    return _prepared(automation_id, new_config)


def _prepared(automation_id: str, config: dict) -> PreparedSave:
    """Build the payload for the panel's config API call."""
    return {
        "automation_id": automation_id,
        "config": {**config, "id": automation_id},
    }


def _replace_entity_strings(node: Any, mapping: dict[str, str]) -> Any:
    """Deep-replace exact entity IDs (boundary-safe, templates included)."""
    if isinstance(node, dict):
        return {
            key: _replace_entity_strings(value, mapping)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_replace_entity_strings(item, mapping) for item in node]
    if isinstance(node, str):
        result = node
        for old, new in mapping.items():
            result = re.sub(
                rf"(?<![A-Za-z0-9_.]){re.escape(old)}(?![A-Za-z0-9_])",
                new,
                result,
            )
        return result
    return node


async def async_prepare_replace(
    hass: HomeAssistant,
    snapshots: SnapshotStore,
    entity_id: str,
    automation_id: str,
    replacements: dict[str, str],
) -> PreparedSave:
    """Swap entity references in one automation (user-chosen mapping)."""
    if not replacements:
        raise HomeAssistantError("No replacements given")
    current = await _async_current_config(hass, str(automation_id))
    return await async_prepare_config(
        hass,
        snapshots,
        entity_id,
        automation_id,
        _replace_entity_strings(current, replacements),
        "replace_entities",
    )


async def async_prepare_rollback(
    hass: HomeAssistant, snapshots: SnapshotStore, entity_id: str
) -> PreparedSave:
    """Return the most recent snapshot that differs from the live config.

    The config being replaced is snapshotted first, so a second rollback
    rolls forward again — nothing is ever lost.
    """
    snapshot = snapshots.latest(entity_id)
    if snapshot is None:
        raise HomeAssistantError(f"No snapshot stored for {entity_id}")
    automation_id = snapshot["config"].get("id")
    if not automation_id:
        raise HomeAssistantError(
            f"Snapshot for {entity_id} has no automation id; cannot restore"
        )
    current = await _async_current_config(hass, str(automation_id))
    snapshot = snapshots.latest(entity_id, current)
    if snapshot is None:
        raise HomeAssistantError(
            f"{entity_id} already matches its stored snapshot"
        )
    return await async_prepare_config(
        hass,
        snapshots,
        entity_id,
        automation_id,
        snapshot["config"],
        "rollback",
    )


def prepare_new_automation(automation_id: str, config: dict) -> PreparedSave:
    """Return a new automation for the panel to save."""
    return _prepared(automation_id, config)


@callback
def async_disable_on_arrival(
    hass: HomeAssistant, automation_id: str
) -> CALLBACK_TYPE:
    """Turn a new automation off as soon as Home Assistant adds it.

    The panel does the saving, so it may be closed or lose its connection
    before it can report back. The automation must end up disabled anyway.
    Returns a function that cancels the watch.
    """

    @callback
    def _is_new_automation(event_data: EventStateChangedData) -> bool:
        new_state = event_data["new_state"]
        return (
            event_data["old_state"] is None
            and new_state is not None
            and new_state.domain == AUTOMATION_DOMAIN
            and new_state.attributes.get("id") == automation_id
        )

    @callback
    def _turn_off(event: Event[EventStateChangedData]) -> None:
        cancel()
        hass.async_create_task(
            hass.services.async_call(
                AUTOMATION_DOMAIN,
                "turn_off",
                {"entity_id": event.data["entity_id"]},
            )
        )

    unsub: CALLBACK_TYPE | None = hass.bus.async_listen(
        EVENT_STATE_CHANGED, _turn_off, event_filter=_is_new_automation
    )

    @callback
    def cancel() -> None:
        nonlocal unsub
        if unsub is not None:
            unsub()
            unsub = None

    return cancel


async def async_finish_save(hass: HomeAssistant, automation_id: str) -> str:
    """Wait until a saved automation is live; return its entity_id.

    The config API answers before its own reload has run. Reloading this
    one automation again is a no-op when that reload already happened.
    """
    await hass.services.async_call(
        AUTOMATION_DOMAIN, "reload", {"id": automation_id}, blocking=True
    )
    for state in hass.states.async_all(AUTOMATION_DOMAIN):
        if state.attributes.get("id") == automation_id:
            _LOGGER.info("Saved %s (id %s)", state.entity_id, automation_id)
            return state.entity_id
    raise HomeAssistantError(
        "The automation was saved but did not appear after the reload; "
        f"check that configuration.yaml includes {AUTOMATIONS_YAML}, and "
        "the Home Assistant log"
    )
