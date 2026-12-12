"""Collect automation configuration and runtime state from Home Assistant.

Runs entirely in-process: reads the automation entities' raw_config (the same
config the automation editor operates on), plus the state machine and entity
registry. Read-only by design.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.util import dt as dt_util

from .models import AutomationInfo

_LOGGER = logging.getLogger(__name__)

AUTOMATION_DOMAIN = "automation"

# Keys whose values (string or list) are entity references.
_ENTITY_KEYS = {"entity_id", "entities"}

# Keys whose string values are service calls (e.g. light.turn_on), which
# look like entity IDs but are not. 'action:' is only a service call when
# its value is a string — as a list/dict it is the automation's action block.
_SERVICE_CALL_KEYS = {"service", "action"}

# Conservative pattern for entity IDs embedded in templates/strings,
# restricted to real HA domains to limit false positives.
_ENTITY_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_.\"'/])"
    r"(?:alarm_control_panel|automation|binary_sensor|button|calendar|camera|"
    r"climate|counter|cover|device_tracker|event|fan|group|humidifier|"
    r"input_boolean|input_button|input_datetime|input_number|input_select|"
    r"input_text|light|lock|media_player|number|person|remote|scene|script|"
    r"select|sensor|siren|sun|switch|timer|todo|update|vacuum|valve|"
    r"water_heater|weather|zone)"
    r"\.[a-z0-9_]+"
    r"(?![A-Za-z0-9_])"
)


def _collect_entity_values(value: Any, found: set[str]) -> None:
    """Collect entity IDs from an entity_id-style value (str or list)."""
    if isinstance(value, str):
        if "." in value and " " not in value and "{" not in value:
            found.add(value)
        else:
            found.update(m.group(0) for m in _ENTITY_ID_RE.finditer(value))
    elif isinstance(value, list):
        for item in value:
            _collect_entity_values(item, found)


def _walk_config(node: Any, found: set[str]) -> None:
    """Recursively extract referenced entity IDs from an automation config."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _ENTITY_KEYS:
                _collect_entity_values(value, found)
            elif key in _SERVICE_CALL_KEYS and isinstance(value, str):
                continue
            else:
                _walk_config(value, found)
    elif isinstance(node, list):
        for item in node:
            _walk_config(item, found)
    elif isinstance(node, str):
        found.update(m.group(0) for m in _ENTITY_ID_RE.finditer(node))


def extract_entity_references(config: dict) -> set[str]:
    """All entity IDs referenced anywhere in an automation config."""
    found: set[str] = set()
    _walk_config(config, found)
    return found


_WORD_RE = re.compile(r"[a-z0-9_]{3,}")

# Small domains that requests routinely need ("when someone is home") but
# rarely name explicitly — always included in LLM entity inventories.
_ALWAYS_INCLUDE_DOMAINS = ("person", "zone")


def relevant_entities(
    hass: HomeAssistant, text: str, limit: int
) -> list[tuple[str, str]]:
    """Entities scored by word overlap with text; (entity_id, name) pairs.

    Builds the entity inventory for LLM drafting and rewriting:
    person/zone entities always included, then the best `limit` matches.
    """
    tokens = set(_WORD_RE.findall(text.lower()))
    always: list[tuple[str, str]] = []
    scored: list[tuple[int, str, str]] = []
    for state in hass.states.async_all():
        name = str(state.attributes.get("friendly_name") or "")
        if state.entity_id.split(".", 1)[0] in _ALWAYS_INCLUDE_DOMAINS:
            always.append((state.entity_id, name))
            continue
        haystack = f"{state.entity_id} {name}".lower()
        score = sum(1 for token in tokens if token in haystack)
        if score:
            scored.append((score, state.entity_id, name))
    scored.sort(key=lambda item: (-item[0], item[1]))
    matched = [(entity_id, name) for _, entity_id, name in scored[:limit]]
    return sorted(always) + matched


# Domains whose state is a last-pressed/last-fired timestamp — noise to the
# model, not a value it can trigger on.
_TIMESTAMP_STATE_DOMAINS = frozenset({"button", "input_button", "scene", "event"})

# Attributes that tell the model which values an entity can hold, keyed by
# label. Lists are capped so a long select doesn't swamp the prompt.
_DOMAIN_HINT_ATTRS: dict[str, tuple[str, ...]] = {
    "select": ("options",),
    "input_select": ("options",),
    "number": ("min", "max"),
    "input_number": ("min", "max"),
    "climate": ("hvac_modes",),
}
_MAX_HINT_OPTIONS = 12
_MAX_STATE_CHARS = 40


def _format_hint_value(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value[:_MAX_HINT_OPTIONS]]
        more = len(value) - len(items)
        return "[" + ", ".join(items) + (f", +{more} more" if more > 0 else "") + "]"
    return str(value)


def entity_hint(hass: HomeAssistant, entity_id: str) -> str:
    """Current state and value-domain attributes, as a short prompt hint.

    The model only sees entity IDs and names otherwise, so it cannot tell a
    count sensor (0/1/2) from a severity string, or know a select's
    options. Returns "" when there is nothing useful to say.
    """
    state = hass.states.get(entity_id)
    if state is None:
        return ""
    domain = entity_id.split(".", 1)[0]
    parts: list[str] = []
    if domain not in _TIMESTAMP_STATE_DOMAINS:
        value = str(state.state)
        if len(value) > _MAX_STATE_CHARS:
            value = value[: _MAX_STATE_CHARS - 1] + "…"
        unit = state.attributes.get("unit_of_measurement")
        parts.append(f"state: {value}" + (f" {unit}" if unit else ""))
    device_class = state.attributes.get("device_class")
    if device_class:
        parts.append(f"device_class: {device_class}")
    for attr in _DOMAIN_HINT_ATTRS.get(domain, ()):
        value = state.attributes.get(attr)
        if value is not None and value != []:
            parts.append(f"{attr}: {_format_hint_value(value)}")
    return ", ".join(parts)


def inventory_lines(
    hass: HomeAssistant, inventory: list[tuple[str, str]]
) -> list[str]:
    """Prompt lines for an entity inventory, each with its state hint."""
    lines: list[str] = []
    for entity_id, name in inventory:
        line = f"- {entity_id}" + (f" ({name})" if name else "")
        hint = entity_hint(hass, entity_id)
        if hint:
            line += f" — {hint}"
        lines.append(line)
    return lines


def automation_log_errors(
    hass: HomeAssistant, info: AutomationInfo, limit: int = 5
) -> list[str]:
    """Recent system-log entries about one automation (runtime evidence).

    Automations log under homeassistant.components.automation.<object_id>;
    template and service errors usually mention the entity or alias in
    the message. Reads system_log's in-memory records defensively — any
    surprise in that internal surface yields an empty list, never an
    exception.
    """
    try:
        handler = hass.data.get("system_log")
        records = getattr(handler, "records", None)
        if not records:
            return []
        entries = (
            records.values() if hasattr(records, "values") else records
        )
        object_id = info.entity_id.split(".", 1)[1]
        hits: list[str] = []
        for entry in list(entries):
            try:
                data = entry.to_dict()
            except Exception:  # noqa: BLE001 - skip malformed entries
                continue
            message = data.get("message")
            text = (
                " ".join(str(m) for m in message)
                if isinstance(message, list)
                else str(message or "")
            )
            name = str(data.get("name") or "")
            if (
                object_id in name
                or info.entity_id in text
                or (info.alias and info.alias in text)
            ):
                hits.append(
                    f"[{data.get('level', '?')}] {name}: {text[:300]}"
                )
        return hits[-limit:]
    except Exception:  # noqa: BLE001 - log access is best-effort
        return []


def _parse_last_triggered(value: Any) -> datetime | None:
    """Normalize the last_triggered attribute to an aware datetime."""
    if isinstance(value, datetime):
        return dt_util.as_utc(value)
    if isinstance(value, str):
        return dt_util.parse_datetime(value)
    return None


def collect_automations(hass: HomeAssistant) -> list[AutomationInfo]:
    """Snapshot all automations with config and runtime state."""
    component = hass.data.get(DATA_INSTANCES, {}).get(AUTOMATION_DOMAIN)
    infos: list[AutomationInfo] = []

    for state in hass.states.async_all(AUTOMATION_DOMAIN):
        raw_config: dict | None = None
        if component is not None:
            entity = component.get_entity(state.entity_id)
            raw_config = getattr(entity, "raw_config", None)
            if raw_config is not None and not isinstance(raw_config, dict):
                raw_config = None

        referenced: set[str] = set()
        if raw_config:
            _walk_config(raw_config, referenced)
        # An automation referencing itself is normal (e.g. traces/UI links).
        referenced.discard(state.entity_id)

        infos.append(
            AutomationInfo(
                entity_id=state.entity_id,
                alias=state.attributes.get("friendly_name", state.entity_id),
                automation_id=state.attributes.get("id"),
                state=state.state,
                last_triggered=_parse_last_triggered(
                    state.attributes.get("last_triggered")
                ),
                mode=state.attributes.get("mode", "single"),
                raw_config=raw_config,
                referenced_entities=referenced,
            )
        )

    if component is None:
        _LOGGER.warning(
            "Automation entity component not found in hass.data; "
            "raw configs unavailable, rules limited to state-based checks"
        )

    return infos
