"""Data models for Helmsman."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class Severity(StrEnum):
    """Finding severity.

    ERROR and WARNING findings are surfaced as Repairs issues.
    INFO findings appear only on the findings sensor.
    """

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True)
class Finding:
    """A single audit finding against one automation."""

    rule_id: str
    severity: Severity
    automation_entity_id: str
    alias: str
    summary: str
    detail: str = ""
    # Whether the automation this finding is about is currently enabled.
    # A disabled automation is the user's explicit "leave this alone", so
    # Helmsman surfaces the finding but does not try to repair it.
    automation_enabled: bool = True

    @property
    def issue_id(self) -> str:
        """Stable ID for the Repairs issue registry."""
        return f"{self.rule_id}_{self.automation_entity_id}"

    def as_dict(self) -> dict[str, Any]:
        """Compact representation for sensor attributes."""
        return {
            "rule": self.rule_id,
            "severity": str(self.severity),
            "automation": self.automation_entity_id,
            "alias": self.alias,
            "summary": self.summary,
            "enabled": self.automation_enabled,
        }


@dataclass
class AutomationInfo:
    """Snapshot of one automation gathered by the collector."""

    entity_id: str
    alias: str
    automation_id: str | None
    state: str
    last_triggered: datetime | None
    mode: str
    raw_config: dict | None
    referenced_entities: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Suggestion:
    """An LLM-proposed improvement for one automation (MVP-2, read-only).

    improved_config has passed HA's automation config validation and the
    entity-existence gate before a Suggestion is ever constructed.
    """

    automation_entity_id: str
    alias: str
    summary: str
    explanation: str
    improved_config: dict
    improved_yaml: str
    model: str
    created_at: datetime

    def as_dict(self) -> dict[str, str]:
        """Full representation for the admin-only panel."""
        return {
            "automation": self.automation_entity_id,
            "alias": self.alias,
            "summary": self.summary,
            "explanation": self.explanation,
            "improved_yaml": self.improved_yaml,
            "model": self.model,
            "created_at": self.created_at.isoformat(),
        }

    def as_attributes(self) -> dict[str, str]:
        """Representation for sensor attributes.

        Every signed-in user can read attributes, while Home Assistant
        only shows automation configs to admins. Keep the config, and the
        explanation that may quote from it, out of here.
        """
        return {
            "automation": self.automation_entity_id,
            "alias": self.alias,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class Draft:
    """A validated draft for a brand-new automation (MVP-4).

    Like Suggestion.improved_config, the config has passed HA validation
    and the entity-existence gate before a Draft is ever constructed.
    Drafts are created disabled; the user enables them when ready.
    """

    draft_id: str
    alias: str
    summary: str
    explanation: str
    config: dict
    yaml: str
    source: str  # "describe" or "opportunity"
    model: str
    created_at: datetime

    def as_dict(self) -> dict[str, str]:
        """Compact representation for the panel."""
        return {
            "draft_id": self.draft_id,
            "alias": self.alias,
            "summary": self.summary,
            "explanation": self.explanation,
            "yaml": self.yaml,
            "source": self.source,
            "model": self.model,
            "created_at": self.created_at.isoformat(),
        }


@dataclass
class AuditReport:
    """Result of one full audit pass."""

    findings: list[Finding] = field(default_factory=list)
    automations_audited: int = 0
    finished_at: datetime | None = None

    def count(self, severity: Severity) -> int:
        """Number of findings at a given severity."""
        return sum(1 for f in self.findings if f.severity is severity)

    def attention_count(self) -> int:
        """Error/warning findings on ENABLED automations — the number the
        sidebar badge shows and the panel's "Needs attention" count.

        Disabled automations are switched off on purpose, so their
        findings are surfaced in the full list but never counted here:
        the badge is meant to track what the user can act on now.
        """
        return sum(
            1
            for f in self.findings
            if f.severity in (Severity.ERROR, Severity.WARNING)
            and f.automation_enabled
        )
