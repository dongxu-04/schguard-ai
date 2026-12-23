"""Stage 2 is shown a bounded audit: the findings the model needs come first, the rest is counted."""

from __future__ import annotations

import json

from schguard.agent.loop import (
    MAX_AUDIT_PROMPT_CHARS,
    MAX_EVIDENCE_CHARS_FOR_LLM,
    MAX_FINDINGS_FOR_LLM,
    _compact_audit_for_llm,
    _compact_ops_for_llm,
)
from schguard.core import AuditReport, Finding, Severity
from schguard.eco import EcoOperation


def _finding(
    index: int,
    *,
    severity: Severity = Severity.WARNING,
    auto_fixable: bool = True,
    evidence: dict | None = None,
) -> Finding:
    return Finding(
        rule_id=f"R5_BOM_EXTENDED_{index}",
        rule_group="R5_BOM_JLC",
        severity=severity,
        title=f"扩展库物料 C{index}",
        description="",
        component_designators=[f"C{index}"],
        evidence=evidence if evidence is not None else {"part": f"C{index}", "footprint": "0603"},
        auto_fixable=auto_fixable,
    )


def _audit(findings: list[Finding]) -> AuditReport:
    return AuditReport(project_name="big", component_count=500, net_count=300, findings=findings)


def _prompt_chars(payload: dict) -> int:
    """The size of the audit block as the Stage 2 prompt writes it."""
    return len(json.dumps(payload, ensure_ascii=False, indent=2))


def test_200_findings_are_cut_and_the_rest_is_counted() -> None:
    result = _compact_audit_for_llm(_audit([_finding(i) for i in range(200)]))

    assert 0 < len(result["findings"]) <= MAX_FINDINGS_FOR_LLM
    assert result["findings_omitted"] == 200 - len(result["findings"])
    assert _prompt_chars(result) <= MAX_AUDIT_PROMPT_CHARS


def test_the_count_limit_is_the_one_that_binds_when_findings_are_small() -> None:
    findings = [_finding(i) for i in range(MAX_FINDINGS_FOR_LLM + 5)]
    for i, f in enumerate(findings):
        f.rule_id, f.title, f.component_designators, f.evidence = f"R{i}", f"t{i}", [], {}

    result = _compact_audit_for_llm(_audit(findings))

    assert len(result["findings"]) == MAX_FINDINGS_FOR_LLM
    assert result["findings_omitted"] == 5


def test_the_findings_kept_are_the_severe_ones_first_and_then_the_fixable_ones() -> None:
    # Rule-engine order puts the least urgent first; the choice must not depend on it.
    findings = [_finding(i, severity=Severity.INFO) for i in range(30)]
    findings += [_finding(100 + i) for i in range(80)]
    findings += [_finding(200 + i, auto_fixable=False) for i in range(80)]
    findings += [_finding(300 + i, severity=Severity.CRITICAL, auto_fixable=False) for i in range(5)]
    findings += [_finding(400 + i, severity=Severity.ERROR) for i in range(5)]

    result = _compact_audit_for_llm(_audit(findings))
    kept = result["findings"]

    assert [f["title"] for f in kept[:5]] == [f"扩展库物料 C{300 + i}" for i in range(5)]
    assert [f["title"] for f in kept[5:10]] == [f"扩展库物料 C{400 + i}" for i in range(5)]
    assert all(f["severity"] == "warning" and f["auto_fixable"] for f in kept[10:])
    assert result["findings_omitted"] == len(findings) - len(kept)
    assert not any(f["severity"] == "info" for f in kept)


def test_long_evidence_is_cut_after_its_measured_values() -> None:
    records = [{"source": "datasheet_pdf", "page": page, "quote": "reference voltage " * 8} for page in range(1, 5)]
    evidence = {"quotes": records, "vout_calculated": 6.6, "error_pct": 100.0}
    original = json.dumps(evidence, ensure_ascii=False)

    result = _compact_audit_for_llm(_audit([_finding(1, evidence=evidence)]))
    sent = result["findings"][0]["evidence"]

    assert isinstance(sent, str) and sent.endswith("…")
    assert len(sent) == MAX_EVIDENCE_CHARS_FOR_LLM
    assert '"vout_calculated": 6.6' in sent and '"error_pct": 100.0' in sent
    assert json.dumps(evidence, ensure_ascii=False) == original, "the audit itself is not altered"


def test_evidence_that_fits_is_sent_untouched() -> None:
    evidence = {"regulator": "U1", "vref": 0.6, "vout_target": 3.3, "vout_calculated": 6.6, "error_pct": 100.0}

    result = _compact_audit_for_llm(_audit([_finding(1, evidence=evidence)]))

    assert result["findings"][0]["evidence"] == evidence


def test_an_audit_that_fits_keeps_the_engine_order() -> None:
    findings = [_finding(1), _finding(2, severity=Severity.CRITICAL, auto_fixable=False), _finding(3)]

    result = _compact_audit_for_llm(_audit(findings))

    assert "findings_omitted" not in result
    assert [f["title"] for f in result["findings"]] == [f.title for f in findings]
    assert result["findings"][0]["evidence"] == {"part": "C1", "footprint": "0603"}


def test_wide_evidence_keeps_fewer_findings_than_the_limit() -> None:
    # Evidence just under its own limit, in every finding: the audit budget gives before the count does.
    wide = {"note": "x" * 640, "value": 1}
    assert len(json.dumps(wide)) < MAX_EVIDENCE_CHARS_FOR_LLM

    result = _compact_audit_for_llm(_audit([_finding(i, evidence=dict(wide)) for i in range(MAX_FINDINGS_FOR_LLM)]))

    assert 0 < len(result["findings"]) < MAX_FINDINGS_FOR_LLM
    assert result["findings_omitted"] == MAX_FINDINGS_FOR_LLM - len(result["findings"])
    assert _prompt_chars(result) <= MAX_AUDIT_PROMPT_CHARS
    assert all(isinstance(f["evidence"], dict) for f in result["findings"]), "nothing was cut inside a finding"


def test_locked_items_are_always_sent_and_an_audit_with_no_room_reports_that() -> None:
    audit = AuditReport(project_name="locked", locked_components=[f"R{i}" for i in range(1500)], findings=[_finding(1)])
    assert _prompt_chars(_compact_audit_for_llm(audit)) > MAX_AUDIT_PROMPT_CHARS  # the locks alone overflow

    result = _compact_audit_for_llm(audit)

    assert result["findings"] == []
    assert result["findings_omitted"] == 1


def test_compact_ops_preserves_part_params_without_duplicating_connected_nets() -> None:
    op = EcoOperation(
        op_id="ECO-02",
        rule_id="R3_POWER_MISSING_DECOUPLING",
        action_type="add_decoupling_cap",
        target_designator="U1",
        target_net="3V3",
        params={
            "capacitance": "10uF",
            "footprint": "0603",
            "preferred_lcsc": "C19702",
            "rail": "3V3",
            "ground_net": "GND",
            "connected_nets": ["3V3", "GND"],
            "optional_none": None,
        },
        reason="在 3V3 与 GND 间补充 10uF 0603 基础库滤波电容（C19702）。",
    )

    compacted = _compact_ops_for_llm([op])

    assert compacted == [
        {
            "op_id": "ECO-02",
            "rule_id": "R3_POWER_MISSING_DECOUPLING",
            "action_type": "add_decoupling_cap",
            "target_designator": "U1",
            "target_net": "3V3",
            "connected_nets": ["3V3", "GND"],
            "params": {
                "capacitance": "10uF",
                "footprint": "0603",
                "preferred_lcsc": "C19702",
                "rail": "3V3",
                "ground_net": "GND",
            },
            "reason": "在 3V3 与 GND 间补充 10uF 0603 基础库滤波电容（C19702）。",
        }
    ]
