"""WebSocket API backing the Helmsman panel (MVP-3).

All commands are admin-only. The prepare_* commands store a snapshot where
there is something to roll back to and return a config. The panel saves it
through Home Assistant's automation config API, then sends helmsman/saved.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.yaml import dump as yaml_dump

from .collector import collect_automations
from .const import DOMAIN
from .coordinator import HelmsmanCoordinator
from .models import Severity


def _coordinator(hass: HomeAssistant) -> HelmsmanCoordinator:
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is not None:
            return coordinator
    raise HomeAssistantError("Helmsman is not set up")


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    """Register all Helmsman WebSocket commands (idempotent per restart)."""
    websocket_api.async_register_command(hass, ws_report)
    websocket_api.async_register_command(hass, ws_run_audit)
    websocket_api.async_register_command(hass, ws_review)
    websocket_api.async_register_command(hass, ws_prepare_apply)
    websocket_api.async_register_command(hass, ws_dismiss)
    websocket_api.async_register_command(hass, ws_prepare_rollback)
    websocket_api.async_register_command(hass, ws_draft)
    websocket_api.async_register_command(hass, ws_prepare_create)
    websocket_api.async_register_command(hass, ws_saved)
    websocket_api.async_register_command(hass, ws_dismiss_draft)
    websocket_api.async_register_command(hass, ws_dismiss_opportunity)
    websocket_api.async_register_command(hass, ws_benchmark)
    websocket_api.async_register_command(hass, ws_set_model)
    websocket_api.async_register_command(hass, ws_stop_review)
    websocket_api.async_register_command(hass, ws_prepare_replace)
    websocket_api.async_register_command(hass, ws_disable_automation)
    websocket_api.async_register_command(hass, ws_rewrite)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/report"})
@websocket_api.async_response
async def ws_report(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Everything the panel needs to render, in one call."""
    coordinator = _coordinator(hass)
    report = coordinator.data
    infos = {a.entity_id: a for a in collect_automations(hass)}

    suggestions = []
    for suggestion in coordinator.suggestions.values():
        info = infos.get(suggestion.automation_entity_id)
        suggestions.append(
            {
                **suggestion.as_dict(),
                "current_yaml": (
                    yaml_dump(info.raw_config).strip()
                    if info and info.raw_config
                    else ""
                ),
                "can_apply": bool(
                    suggestion.improved_config.get("id")
                    and info is not None
                ),
            }
        )

    connection.send_result(
        msg["id"],
        {
            "findings": [
                f.as_dict() for f in (report.findings if report else [])
            ],
            "counts": {
                "errors": report.count(Severity.ERROR) if report else 0,
                "warnings": report.count(Severity.WARNING) if report else 0,
                "info": report.count(Severity.INFO) if report else 0,
            },
            "automations_audited": (
                report.automations_audited if report else 0
            ),
            "last_audit": (
                report.finished_at.isoformat()
                if report and report.finished_at
                else None
            ),
            "last_review": (
                coordinator.last_review.isoformat()
                if coordinator.last_review
                else None
            ),
            "suggestions": suggestions,
            "drafts": [d.as_dict() for d in coordinator.drafts.values()],
            "opportunities": coordinator.opportunities,
            "stranded": coordinator.stranded,
            "snapshots": coordinator.snapshots.summaries(
                {a.entity_id: a.raw_config for a in infos.values()}
            ),
            "ollama_configured": bool(coordinator.ollama_url),
            "review_in_progress": coordinator.review_in_progress,
            "review_progress": coordinator.review_progress,
            "last_review_note": coordinator.last_review_note,
            "review_notes": list(coordinator.review_notes.values()),
            "model": coordinator.model,
            "benchmark_in_progress": coordinator.benchmark_in_progress,
            "benchmark_progress": coordinator.benchmark_progress,
            "benchmark": coordinator.benchmark,
        },
    )


async def _guarded(
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    coro,
) -> None:
    """Run a coordinator action, translating errors for the panel."""
    try:
        result = await coro
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(
        msg["id"], {"ok": True} if result is None else result
    )


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/run_audit"})
@websocket_api.async_response
async def ws_run_audit(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Trigger an audit pass now."""
    coordinator = _coordinator(hass)
    await _guarded(connection, msg, coordinator.async_run_manual_audit())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/review",
        vol.Optional("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_review(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Start an LLM review of one automation or all flagged ones.

    The review runs in the background; the panel polls the report for
    progress. Returns immediately.
    """
    coordinator = _coordinator(hass)
    try:
        coordinator.async_start_review(msg.get("entity_id"))
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"started": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/prepare_apply",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_prepare_apply(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Prepare a held suggestion the user approved in the panel."""
    coordinator = _coordinator(hass)
    await _guarded(
        connection, msg, coordinator.async_prepare_suggestion(msg["entity_id"])
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/dismiss",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_dismiss(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Dismiss a held suggestion."""
    coordinator = _coordinator(hass)
    try:
        coordinator.async_dismiss_suggestion(msg["entity_id"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/prepare_rollback",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_prepare_rollback(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Prepare restoring the most recent snapshot for an automation."""
    coordinator = _coordinator(hass)
    await _guarded(
        connection, msg, coordinator.async_prepare_rollback(msg["entity_id"])
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/draft",
        vol.Required("description"): str,
        vol.Optional("source", default="describe"): str,
    }
)
@websocket_api.async_response
async def ws_draft(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Draft a new automation from a plain-language description."""
    coordinator = _coordinator(hass)
    try:
        draft = await coordinator.async_draft(
            msg["description"], msg["source"]
        )
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"draft": draft.as_dict()})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/prepare_create",
        vol.Required("draft_id"): str,
    }
)
@websocket_api.async_response
async def ws_prepare_create(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Prepare an approved draft as a new automation (disabled)."""
    coordinator = _coordinator(hass)
    try:
        prepared = coordinator.async_prepare_draft(msg["draft_id"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], prepared)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/saved",
        vol.Required("automation_id"): str,
    }
)
@websocket_api.async_response
async def ws_saved(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Finish up after the panel saved a config through the config API."""
    coordinator = _coordinator(hass)
    try:
        entity_id = await coordinator.async_saved(msg["automation_id"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"entity_id": entity_id})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/dismiss_draft",
        vol.Required("draft_id"): str,
    }
)
@websocket_api.async_response
async def ws_dismiss_draft(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Drop a draft without creating it."""
    coordinator = _coordinator(hass)
    try:
        coordinator.async_dismiss_draft(msg["draft_id"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/dismiss_opportunity",
        vol.Required("key"): str,
    }
)
@websocket_api.async_response
async def ws_dismiss_opportunity(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Persistently dismiss a noticed opportunity."""
    coordinator = _coordinator(hass)
    await _guarded(
        connection, msg, coordinator.async_dismiss_opportunity(msg["key"])
    )


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/benchmark"})
@websocket_api.async_response
async def ws_benchmark(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Start a background model benchmark; the panel polls for results."""
    coordinator = _coordinator(hass)
    try:
        coordinator.async_start_benchmark()
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"started": True})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/stop_review"})
@websocket_api.async_response
async def ws_stop_review(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Stop the running review pass."""
    coordinator = _coordinator(hass)
    try:
        coordinator.async_stop_review()
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"stopped": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/prepare_replace",
        vol.Required("entity_id"): str,
        vol.Required("replacements"): {str: str},
    }
)
@websocket_api.async_response
async def ws_prepare_replace(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Prepare a user-chosen entity swap for a stranded automation."""
    coordinator = _coordinator(hass)
    await _guarded(
        connection,
        msg,
        coordinator.async_prepare_replace(
            msg["entity_id"], dict(msg["replacements"])
        ),
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/disable_automation",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_disable_automation(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Turn a stranded automation off."""
    coordinator = _coordinator(hass)
    await _guarded(
        connection, msg, coordinator.async_disable_automation(msg["entity_id"])
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/rewrite",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_rewrite(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Start an AI rewrite of a stranded automation (background)."""
    coordinator = _coordinator(hass)
    try:
        coordinator.async_start_review(msg["entity_id"], rewrite=True)
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "helmsman_error", str(err))
        return
    connection.send_result(msg["id"], {"started": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_model",
        vol.Required("model"): str,
    }
)
@websocket_api.async_response
async def ws_set_model(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Switch the configured model (reloads the integration)."""
    coordinator = _coordinator(hass)
    await _guarded(connection, msg, coordinator.async_set_model(msg["model"]))
