"""Draft brand-new automations from a plain-language description (MVP-4).

The user describes what should happen; a relevance-filtered inventory of
their real entities goes into the prompt so the model maps intent onto
entity IDs that actually exist. Drafts pass the same gates as review
suggestions (structure, entity existence, HA validation) before the user
ever sees them, and are created disabled by default.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import dump as yaml_dump

from .collector import (
    extract_entity_references,
    inventory_lines,
    relevant_entities,
)
from .const import LLM_MAX_ATTEMPTS
from .fixers import (
    add_numeric_state_unavailable_guard,
    never_matching_trigger_problem,
    sanitize_llm_config,
)
from .models import Draft
from .ollama import OllamaClient, OllamaError
from .reviewer import ha_validation_error

_LOGGER = logging.getLogger(__name__)

MAX_INVENTORY_ENTITIES = 60

DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "possible": {"type": "boolean"},
        "reason": {"type": "string"},
        "alias": {"type": "string"},
        "summary": {"type": "string"},
        "explanation": {"type": "string"},
        "config": {"type": "object"},
    },
    "required": ["possible", "reason", "alias", "summary", "explanation"],
}

_SYSTEM_PROMPT = """\
You are Helmsman, an automation author embedded in Home Assistant.
You turn ONE plain-language request into ONE complete automation.

Before writing, break the request into its parts and implement EVERY one:
- WHEN it should run -> triggers
- ANY qualifier that limits when it runs -> conditions
- WHAT it should do -> actions
Never silently drop a part of the request. If the request says "when X,
if Y, do Z", the automation must have a trigger for X, a condition for Y,
and an action for Z.

Rules:
- Use modern Home Assistant syntax: `triggers:` / `conditions:` /
  `actions:` blocks, `trigger:` for the trigger type, and `action:` for
  service calls.
- The trigger must fire on the REAL-WORLD event named in the request. If
  the request is about a physical thing (a door, a motion sensor, a
  person arriving), trigger on that device's entity. NEVER trigger on an
  `automation.*` entity unless the request is explicitly about another
  automation.
- Every time-of-day or day-of-week qualifier becomes a condition, never a
  dropped clause: "after sunset"/"before sunrise"/"at night" -> a SINGLE
  `sun.sun` state condition (below_horizon = night, above_horizon = day);
  a clock time -> a `time` condition; "on weekdays"/"on weekends" -> a
  `time` condition with `weekday`. An empty `conditions` list is only
  correct when the request states no qualifier at all.
- NEVER put 'sunset' or 'sunrise' in a `time` condition — its `after`/
  `before` accept ONLY clock times like "07:00" and Home Assistant
  rejects the config outright. And never add a redundant second condition
  for the same qualifier: one night check is enough.

Worked example — request "turn on the kitchen light when the garage door
opens after sunset but before sunrise" becomes exactly this config:
  triggers:
  - trigger: state
    entity_id: cover.garage_door
    to: open
  conditions:
  - condition: state
    entity_id: sun.sun
    state: below_horizon
  actions:
  - action: light.turn_on
    target:
      entity_id: light.kitchen
(Use the real door and light entity IDs from the inventory. Note: ONE
sun.sun condition, no `time` condition, and the trigger is the door
itself — never an automation.* entity.)
- Only reference entity IDs from the provided inventory (plus `sun.sun`
  for day/night). NEVER invent an entity ID. If the request needs a device
  that is not in the inventory, set possible to false and explain what is
  missing in reason.
- A device the request needs but the inventory lacks is the ONLY valid
  reason to set possible to false. Never decline because you are unsure
  how to express something in YAML — if a clause is hard, write your best
  attempt and let the review gates correct it.
- Delays and waits are ACTION KEYS, never service calls. To pause inside
  actions, emit `delay: "00:15:00"` (HH:MM:SS). `wait_template:` waits for
  a template to become true and `wait_for_trigger:` waits for an event —
  also plain keys. There is NO `delay.template` service and NO
  `wait_template` service; those names do not exist. A request to "wait"
  or "delay for N minutes" is always expressible, so never decline over one.
- When the delay exists so the automation does not re-alert during it,
  pair it with `mode: single` and `max_exceeded: silent` — re-triggers in
  the wait window are then dropped quietly, which is the intended effect.
- Notifications are SERVICE calls, not entities. To notify a phone, use
  `action: notify.mobile_app_<device>` with `data:` carrying `title:` and
  `message:`. A notify service need NOT appear in the entity inventory, so
  never decline for lack of a notify entity — infer the service name from
  the device the request names.
- Inventory lines show each entity's CURRENT state (and unit, device
  class, or valid options). Use that to learn what values the entity can
  hold: a numeric state (e.g. `0`, `21.5 °C`) is a number — use a
  `numeric_state` trigger with `above:`/`below:` for thresholds, never a
  made-up word like "severe"; a select's `to:` must be one of its listed
  options; a binary_sensor is `on`/`off`. The current value is a sample,
  not the value to trigger on.
- config must be the COMPLETE automation configuration as a JSON object.
  Do not include an `id` key.
- Give the automation a short, human alias and a sensible `description`.
- Pick a `mode` that fits (e.g. `restart` for motion-timeout patterns).
- summary is one sentence of what the automation does, written for the
  person who asked.
"""

_FIDELITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "faithful": {"type": "boolean"},
        "problems": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["faithful"],
}

_FIDELITY_SYSTEM_PROMPT = """\
You are Helmsman's automation checker. You are given ONE plain-language
request and the YAML automation that another model wrote for it. Decide
whether the automation faithfully implements EVERY part of the request.

Check clause by clause:
- Trigger: does it fire on the real-world event named in the request? An
  automation about a physical device (a door, a sensor, a person) that
  triggers on an `automation.*` entity is WRONG.
- Conditions: is every qualifier in the request expressed? A time-of-day
  or day-of-week phrase that is stated in the request but absent from the
  config is a failure.
- Action: does it do what was asked, to the thing that was asked?

CRITICAL — how night/day is expressed. A single `sun.sun` state of
`below_horizon` means the sun is down: it ALREADY encodes BOTH "after
sunset" AND "before sunrise" (i.e. "at night") in one check. `above_horizon`
means daytime — "after sunrise" and "before sunset". A `sun` condition
with after/before does the same. So when the request says "after sunset
but before sunrise" (or "at night") and the config has `sun.sun` =
below_horizon, EVERY part of that qualifier is satisfied — do NOT report a
missing "sunset" or "sunrise" check, and do NOT demand a separate one.

Report ONLY requirements that are clearly unmet, each as one short phrase
in `problems`. If a clause is arguably satisfied, treat it as satisfied —
do not invent problems. If every part of the request is implemented, set
faithful to true and leave problems empty.
"""

_TRIGGER_KEYS = ("trigger", "triggers")
_ACTION_KEYS = ("action", "actions")

def build_draft_prompt(hass: HomeAssistant, description: str) -> str:
    """Assemble the draft prompt with a relevance-filtered inventory."""
    inventory = relevant_entities(hass, description, MAX_INVENTORY_ENTITIES)
    parts = ["Request:", description.strip(), ""]
    if inventory:
        parts.append(
            "Entity inventory (the ONLY entity IDs you may reference), "
            "with each entity's CURRENT state:"
        )
        parts += inventory_lines(hass, inventory)
    else:
        parts.append(
            "No entities matched this request. If you cannot express the "
            "automation with zero entity references (e.g. purely "
            "time-based with a notification), set possible to false."
        )
    parts += [
        "",
        "Author the automation now, or set possible to false with a reason.",
    ]
    return "\n".join(parts)


def _structure_ok(config: dict) -> bool:
    return any(config.get(k) for k in _TRIGGER_KEYS) and any(
        config.get(k) for k in _ACTION_KEYS
    )


def _build_draft(
    result: dict,
    config: dict,
    alias: str,
    source: str,
    model: str,
    caveat: str | None = None,
) -> Draft:
    """Assemble a Draft from a gated proposal, optionally with a caveat.

    A caveat is set only when the config cleared every HARD gate (structure,
    entity existence, HA validation) but the fidelity critic still objected
    after all attempts — the draft is usable and created disabled, so it is
    surfaced with the note rather than discarded.
    """
    summary = str(result.get("summary") or "").strip() or alias
    explanation = str(result.get("explanation") or "").strip()
    if caveat:
        note = (
            f"⚠️ Automated fidelity check flagged: {caveat}. "
            "Review this draft before enabling it."
        )
        explanation = f"{explanation}\n\n{note}".strip()
    return Draft(
        draft_id=uuid4().hex,
        alias=alias,
        summary=summary,
        explanation=explanation,
        config=config,
        yaml=yaml_dump(config).strip(),
        source=source,
        model=model,
        created_at=dt_util.utcnow(),
    )


async def _fidelity_problem(
    client: OllamaClient,
    description: str,
    yaml_text: str,
    timeout_s: int,
    temperature: float,
) -> str | None:
    """Ask the model whether the config implements the WHOLE request.

    The structural, entity-existence, and HA-validation gates only check
    that a draft is well-formed — a draft can drop a whole clause of the
    request ("after sunset") or trigger on a real-but-wrong entity and
    still pass all three. This is the semantic gate: it returns a problem
    string naming the unmet requirements, or None when the draft is
    faithful. It is best-effort — any transport/parse failure returns None
    rather than block an otherwise-valid draft.
    """
    prompt = (
        f"Request:\n{description.strip()}\n\n"
        f"Automation the other model produced (YAML):\n{yaml_text}\n\n"
        "Does this automation implement every part of the request?"
    )
    try:
        result = await client.chat_structured(
            _FIDELITY_SYSTEM_PROMPT,
            prompt,
            _FIDELITY_SCHEMA,
            timeout_s,
            temperature,
        )
    except OllamaError as err:
        _LOGGER.debug("Fidelity check unavailable, allowing draft: %s", err)
        return None
    if result.get("faithful"):
        return None
    problems = [
        text
        for text in (str(p).strip() for p in (result.get("problems") or []))
        if text
    ]
    if not problems:
        return None
    return "does not match the request: " + "; ".join(problems)


async def draft_automation(
    hass: HomeAssistant,
    client: OllamaClient,
    description: str,
    source: str,
    timeout_s: int,
    temperature: float,
) -> Draft:
    """Turn a description into a gated Draft.

    Raises HomeAssistantError with a user-readable reason when the model
    declines or the proposal fails a gate; raises OllamaError on
    transport/model failure.
    """
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": build_draft_prompt(hass, description)},
    ]
    known = {state.entity_id for state in hass.states.async_all()}
    last_problem = ""
    # Best valid-but-fidelity-flagged draft seen, kept as a fallback: a
    # config that clears every hard gate must never be discarded just
    # because an over-strict critic keeps objecting (drafts are created
    # disabled and shown for review either way).
    pending: tuple[dict, dict, str, str] | None = None
    # One budget for all attempts — see reviewer.review_automation.
    deadline = time.monotonic() + timeout_s * 1.5

    for attempt in range(1, LLM_MAX_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining < 30:
            if pending is not None:
                break
            raise HomeAssistantError(
                "The model ran out of time after "
                f"{attempt - 1} attempt(s) — last error: "
                f"{last_problem or 'the first attempt did not finish'}"
            )
        result = await client.chat_structured_messages(
            messages, DRAFT_SCHEMA, int(remaining), temperature
        )

        if not result.get("possible"):
            decline_reason = (
                str(result.get("reason") or "").strip()
                or "The model could not map this request onto your entities"
            )
            # A decline is the model's CLAIM, not a gate result — and it
            # used to be the one rejection path that reached the user
            # unchallenged on attempt 1. Models routinely decline over a
            # syntax they misremember (reporting a "missing service" that
            # is really an action key) rather than a genuinely absent
            # device, so push back exactly like any other rejection. Only
            # a decline that survives pushback is surfaced.
            _LOGGER.info(
                "Draft attempt %d/%d for %r declined: %s",
                attempt,
                LLM_MAX_ATTEMPTS,
                description,
                decline_reason,
            )
            if attempt == LLM_MAX_ATTEMPTS:
                # A valid-but-fidelity-flagged draft outranks a decline:
                # never discard a usable config to report a refusal.
                if pending is not None:
                    break
                raise HomeAssistantError(decline_reason)
            last_problem = f"declined: {decline_reason}"
            messages.append(
                {"role": "assistant", "content": json.dumps(result)}
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "You declined, but the ONLY valid reason to decline "
                        "is a device the request needs that is absent from "
                        "the inventory. Re-read your reason: if it is about "
                        "YAML syntax, or a service or key you are unsure "
                        "of, or how to express a delay or a notification, "
                        "then it is NOT a valid reason — a delay is the "
                        "`delay:` action key and a notification is a "
                        "`notify.*` service call, and neither needs an "
                        "entity from the inventory. Author the automation "
                        "now with your best attempt. Set possible to false "
                        "again only if a required DEVICE is genuinely "
                        "missing, and name that device."
                    ),
                }
            )
            continue

        config = result.get("config")
        problem: str | None = None
        if isinstance(config, dict):
            config, removed_nulls = sanitize_llm_config(config)
            if removed_nulls:
                _LOGGER.debug(
                    "Stripped %d null entries from draft config",
                    removed_nulls,
                )
            config, guarded = add_numeric_state_unavailable_guard(config)
            if guarded:
                result = dict(result)
                result["explanation"] = (
                    str(result.get("explanation") or "").strip()
                    + "\n\nHelmsman added a condition so a sensor that drops "
                    "to unavailable and comes back does not trigger this "
                    "automation by mistake."
                ).strip()
        if not isinstance(config, dict) or not _structure_ok(config):
            problem = (
                "is not a complete automation (it needs both triggers "
                "and actions)"
            )
        else:
            config = dict(config)
            config.pop("id", None)
            alias = str(result.get("alias") or "").strip() or "New automation"
            config["alias"] = alias
            invented = extract_entity_references(config) - known
            if invented:
                problem = (
                    "references entities that do not exist: "
                    f"{', '.join(sorted(invented))} — use only entity IDs "
                    "from the inventory"
                )
            else:
                validation_error = await ha_validation_error(hass, config)
                lint_problem = never_matching_trigger_problem(config)
                if validation_error is not None:
                    problem = (
                        "failed Home Assistant config validation: "
                        f"{validation_error}"
                    )
                    # WARNING so the payload reaches the panel's log
                    # viewer — same forensics as review rejections.
                    _LOGGER.warning(
                        "Rejected draft payload for %r: %s",
                        description,
                        json.dumps(config)[:1500],
                    )
                elif lint_problem is not None:
                    # Passes HA validation but a state trigger can never
                    # match ("to: not '0'") — the automation would load
                    # clean and silently never fire. Reject to drive a
                    # self-correction round; log the payload like a
                    # validation rejection so it reaches the panel log.
                    problem = lint_problem
                    _LOGGER.warning(
                        "Rejected draft payload (never-matching trigger) "
                        "for %r: %s",
                        description,
                        json.dumps(config)[:1500],
                    )
                else:
                    # Well-formed and real — now check it actually does
                    # what was asked. Skip when almost no budget remains
                    # rather than burn the tail on a call that will time
                    # out (a missed fidelity check degrades to allowing
                    # the draft, never to a hard failure here).
                    remaining = deadline - time.monotonic()
                    if remaining >= 20:
                        fidelity = await _fidelity_problem(
                            client,
                            description,
                            yaml_dump(config).strip(),
                            int(remaining),
                            temperature,
                        )
                        if fidelity is not None:
                            problem = fidelity
                            # Valid config, only the critic objects — keep
                            # it as a fallback so we never leave the user
                            # with nothing over a semantic quibble.
                            pending = (result, config, alias, fidelity)
                            _LOGGER.info(
                                "Draft failed fidelity check for %r: %s",
                                description,
                                fidelity,
                            )

        if problem is None:
            if attempt > 1:
                _LOGGER.info(
                    "Draft self-corrected on attempt %d: %r",
                    attempt,
                    description,
                )
            return _build_draft(result, config, alias, source, client.model)

        last_problem = problem
        _LOGGER.info(
            "Draft attempt %d/%d for %r rejected: %s",
            attempt,
            LLM_MAX_ATTEMPTS,
            description,
            problem,
        )
        if attempt < LLM_MAX_ATTEMPTS:
            messages.append(
                {"role": "assistant", "content": json.dumps(result)}
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"REJECTED: your config {problem}. Return a "
                        "corrected COMPLETE config that fixes exactly this "
                        "problem and still does what was requested. If you "
                        "cannot, set possible to false with a reason."
                    ),
                }
            )

    if pending is not None:
        result, config, alias, note = pending
        _LOGGER.info(
            "Returning valid draft for %r with an unresolved fidelity "
            "note after %d attempts: %s",
            description,
            LLM_MAX_ATTEMPTS,
            note,
        )
        return _build_draft(
            result, config, alias, source, client.model, caveat=note
        )

    raise HomeAssistantError(
        "The model couldn't produce a valid automation after "
        f"{LLM_MAX_ATTEMPTS} attempts — last error: {last_problem}"
    )


# Golden draft fixtures: fixed requests with self-contained synthetic
# inventories that exercise the capabilities real drafting needs — sun
# conditions, device/state triggers, time+weekday conditions, numeric
# triggers. The benchmark scores every model against these identically, so
# results are comparable across models and across users regardless of what
# entities a given Home Assistant happens to have.
BENCHMARK_FIXTURES: tuple[dict[str, Any], ...] = (
    {
        "request": (
            "Turn on the kitchen light when the garage door opens after "
            "sunset but before sunrise"
        ),
        "inventory": [
            ("cover.garage_door", "Garage Door"),
            ("light.kitchen", "Kitchen Light"),
        ],
    },
    {
        "request": "Turn off all the lights at 11 PM on weekdays",
        "inventory": [
            ("light.kitchen", "Kitchen Light"),
            ("light.living_room", "Living Room Lamp"),
        ],
    },
    {
        "request": (
            "When the living room temperature goes above 25 degrees, turn "
            "on the fan"
        ),
        "inventory": [
            ("sensor.living_room_temperature", "Living Room Temperature"),
            ("fan.living_room", "Living Room Fan"),
        ],
    },
)


def _build_fixture_prompt(fixture: dict[str, Any]) -> str:
    """The draft prompt for a benchmark fixture (fixed inventory, no hass)."""
    parts = [
        "Request:",
        fixture["request"],
        "",
        "Entity inventory (the ONLY entity IDs you may reference):",
    ]
    parts += [f"- {eid} ({name})" for eid, name in fixture["inventory"]]
    parts += [
        "",
        "Author the automation now, or set possible to false with a reason.",
    ]
    return "\n".join(parts)


async def probe_draft_quality(
    hass: HomeAssistant,
    client: OllamaClient,
    fixture: dict[str, Any],
    timeout_s: int,
    temperature: float,
) -> dict[str, Any]:
    """Single-shot draft of one golden fixture, scored deterministically.

    Unlike draft_automation this does NOT self-correct: it measures whether
    the model authors a valid automation on the FIRST try and how much its
    raw output needs repairing — the exact quality that separates a model
    you can trust from one that only survives on the fixer safety net. The
    entity-existence check runs against the fixture's own inventory (plus
    `sun.sun`), so no real entities are required. Raises OllamaError on
    transport/model failure so the benchmark can record it per model.

    Returns: {possible, passed, clean, repairs, note}. `passed` means it
    cleared every gate (after repair); `clean` means it needed zero repairs.
    """
    outcome = {
        "possible": False,
        "passed": False,
        "clean": False,
        "repairs": 0,
        "note": "",
    }
    result = await client.chat_structured(
        _SYSTEM_PROMPT,
        _build_fixture_prompt(fixture),
        DRAFT_SCHEMA,
        timeout_s,
        temperature,
    )
    outcome["possible"] = bool(result.get("possible"))
    if not result.get("possible"):
        reason = str(result.get("reason") or "").strip()
        outcome["note"] = f"refused: {reason[:120]}" if reason else "refused"
        return outcome

    config = result.get("config")
    if not isinstance(config, dict):
        outcome["note"] = "no config object returned"
        return outcome

    config, repairs = sanitize_llm_config(config)
    outcome["repairs"] = repairs
    if not _structure_ok(config):
        outcome["note"] = "incomplete — missing triggers or actions"
        return outcome

    config = dict(config)
    config.pop("id", None)
    config["alias"] = str(result.get("alias") or "").strip() or "Benchmark draft"
    allowed = {eid for eid, _ in fixture["inventory"]} | {"sun.sun"}
    invented = extract_entity_references(config) - allowed
    if invented:
        outcome["note"] = "invented entities: " + ", ".join(sorted(invented))[:120]
        return outcome

    validation_error = await ha_validation_error(hass, config)
    if validation_error is not None:
        outcome["note"] = f"invalid: {validation_error[:120]}"
        return outcome

    # A never-matching state trigger passes HA validation but is silently
    # dead — it must not count as a passing draft in the benchmark.
    lint_problem = never_matching_trigger_problem(config)
    if lint_problem is not None:
        outcome["note"] = f"never-matching trigger: {lint_problem[:100]}"
        return outcome

    outcome["passed"] = True
    outcome["clean"] = repairs == 0
    outcome["note"] = (
        "clean draft"
        if repairs == 0
        else f"valid after {repairs} repair{'s' if repairs != 1 else ''}"
    )
    return outcome
