"""Tests for the draft-quality benchmark ranking (coordinator.py).

The ranking must put draft quality ahead of speed — the whole point of
the 0.12.0 redesign. The old benchmark ranked a fast, eager model over a
disciplined one, which is how an 8B that needs the fixer safety net got
recommended over qwen2.5-coder.
"""

from custom_components.helmsman.coordinator import (
    HelmsmanCoordinator,
    _benchmark_sort_key,
)
from custom_components.helmsman.models import (
    AuditReport,
    AutomationInfo,
    Finding,
    Severity,
)


def _result(model, clean, passed, repairs, avg, completed=3, error=None):
    return {
        "model": model,
        "clean": clean,
        "passed": passed,
        "repairs": repairs,
        "avg_seconds": avg,
        "samples": [{"seconds": 1.0}] * completed,
        "error": error,
    }


def test_clean_drafts_beat_speed():
    """A slower model with more clean drafts wins over a fast eager one."""
    fast_eager = _result("llama8b", clean=0, passed=3, repairs=6, avg=3.0)
    slow_clean = _result("qwen14b", clean=3, passed=3, repairs=0, avg=12.0)
    ranked = sorted([fast_eager, slow_clean], key=_benchmark_sort_key)
    assert [r["model"] for r in ranked] == ["qwen14b", "llama8b"]


def test_passed_beats_failed_regardless_of_speed():
    fast_fail = _result("fast", clean=0, passed=0, repairs=0, avg=1.0)
    slow_pass = _result("slow", clean=0, passed=2, repairs=4, avg=20.0)
    ranked = sorted([fast_fail, slow_pass], key=_benchmark_sort_key)
    assert ranked[0]["model"] == "slow"


def test_fewer_repairs_break_ties():
    """Equal clean + passed: the model needing fewer repairs ranks first."""
    messy = _result("messy", clean=0, passed=3, repairs=9, avg=5.0)
    tidy = _result("tidy", clean=0, passed=3, repairs=2, avg=5.0)
    ranked = sorted([messy, tidy], key=_benchmark_sort_key)
    assert ranked[0]["model"] == "tidy"


def test_speed_is_last_tiebreak():
    """Only when quality is identical does speed decide."""
    slow = _result("slow", clean=3, passed=3, repairs=0, avg=30.0)
    fast = _result("fast", clean=3, passed=3, repairs=0, avg=8.0)
    ranked = sorted([slow, fast], key=_benchmark_sort_key)
    assert ranked[0]["model"] == "fast"


def _automation(entity_id: str, state: str) -> AutomationInfo:
    return AutomationInfo(
        entity_id=entity_id,
        alias=entity_id,
        automation_id="1",
        state=state,
        last_triggered=None,
        mode="single",
        raw_config={"triggers": [], "actions": []},
    )


def _warning(entity_id: str, enabled: bool = True) -> Finding:
    return Finding(
        rule_id="unavailable_entity",
        severity=Severity.WARNING,
        automation_entity_id=entity_id,
        alias=entity_id,
        summary="References unavailable entity",
        automation_enabled=enabled,
    )


def test_review_targets_skip_disabled_automations():
    """A disabled automation with a WARNING is surfaced but not a review
    target — Helmsman does not try to repair what the user switched off."""
    enabled = _automation("automation.enabled", "on")
    disabled = _automation("automation.disabled", "off")
    findings = [_warning("automation.enabled"), _warning("automation.disabled")]

    targets, skipped = HelmsmanCoordinator._select_review_targets(
        [enabled, disabled], findings
    )

    assert [t.entity_id for t in targets] == ["automation.enabled"]
    assert skipped == 1


def test_attention_count_excludes_disabled_and_info():
    """The sidebar badge / "Needs attention" count tracks only what the
    user can act on now: error/warning findings on ENABLED automations.
    Disabled automations' findings are surfaced elsewhere but not counted."""
    info = Finding(
        rule_id="never_triggered",
        severity=Severity.INFO,
        automation_entity_id="automation.info",
        alias="info",
        summary="never triggered",
    )
    report = AuditReport(
        findings=[
            _warning("automation.enabled_a", enabled=True),
            _warning("automation.enabled_b", enabled=True),
            _warning("automation.disabled", enabled=False),
            info,
        ]
    )
    assert report.attention_count() == 2
    # count() is unchanged: it still totals a severity across all findings.
    assert report.count(Severity.WARNING) == 3


def test_review_targets_ignore_info_only_findings():
    """Only ERROR/WARNING findings make an automation a review target."""
    auto = _automation("automation.info_only", "on")
    info = Finding(
        rule_id="never_triggered",
        severity=Severity.INFO,
        automation_entity_id="automation.info_only",
        alias="info_only",
        summary="Enabled but never triggered",
    )

    targets, skipped = HelmsmanCoordinator._select_review_targets(
        [auto], [info]
    )

    assert targets == []
    assert skipped == 0
