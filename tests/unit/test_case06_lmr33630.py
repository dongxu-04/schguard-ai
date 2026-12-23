"""Offline verification of examples/case06_lmr33630_datasheet (E9): unknown VFB=1.0V Buck & authentic TI PDF."""

from __future__ import annotations

from pathlib import Path

import pytest

from schguard.agent import LlmClient, build_provider_config, find_local_datasheet, learn_chip_spec_card
from schguard.bench import ALL_BENCH_CASES, CASE06_DATASHEET_BENCH_CASE
from schguard.core import (
    ChipKnowledgeStore,
    ComponentIR,
    NetIR,
    PinConnection,
    SchematicIR,
    build_ir_from_eprj3_offline,
)
from schguard.core.knowledge import CURATED_DCDC_VREF
from schguard.core.rules import run_audit

REPO_ROOT = Path(__file__).resolve().parents[2]
CASE06_DIR = REPO_ROOT / "examples" / "case06_lmr33630_datasheet"


def test_case06_registered_and_lmr33630_absent_from_curated_table() -> None:
    assert "case06_lmr33630_datasheet" in ALL_BENCH_CASES
    assert ALL_BENCH_CASES["case06_lmr33630_datasheet"] == CASE06_DATASHEET_BENCH_CASE
    assert not any("LMR33630" in k.upper() for k in CURATED_DCDC_VREF)


def test_case06_authentic_ti_pdf_learns_vref_1v_and_solves_5v_divider() -> None:
    assert CASE06_DIR.is_dir(), "examples/case06_lmr33630_datasheet must exist"
    ir_offline = build_ir_from_eprj3_offline(CASE06_DIR)
    u1 = ir_offline.component_by_designator("U1")
    assert u1 is not None
    assert "LMR33630" in (u1.mpn or u1.name).upper()

    ds_path = find_local_datasheet(CASE06_DIR, u1)
    assert ds_path is not None and ds_path.name == "LMR33630_datasheet_excerpt.pdf"

    card, _ = learn_chip_spec_card(u1, ds_path, LlmClient(build_provider_config("mock")))
    assert card.vref_v == pytest.approx(1.0)
    assert card.vin_min_v == pytest.approx(3.8)
    assert card.vin_max_v == pytest.approx(36.0)
    assert card.verification_notes == []
    assert card.evidence and all(ev.verified for ev in card.evidence)

    # Simulate the full board netlist of case06 (12V -> 5V, R1=100k, R2=12k, C1=10uF)
    ir = SchematicIR(
        project_name="case06_lmr33630_datasheet",
        components=[
            ComponentIR(
                unique_id="u1",
                designator="U1",
                name="LMR33630ADDA",
                mpn="LMR33630ADDA",
                lcsc_id="C2866787",
                pins={
                    "1": PinConnection(number="1", name="PGND", net="GND"),
                    "2": PinConnection(number="2", name="VIN", net="12V"),
                    "3": PinConnection(number="3", name="EN", net="12V"),
                    "5": PinConnection(number="5", name="FB", net="BUCK_FB"),
                    "8": PinConnection(number="8", name="SW", net="5V"),
                    "9": PinConnection(number="9", name="EP", net="GND"),
                },
            ),
            ComponentIR(
                unique_id="r1",
                designator="R1",
                value="100kΩ",
                footprint="0603",
                lcsc_id="C25803",
                jlc_part_class="Basic Part",
                pins={"1": PinConnection(number="1", net="5V"), "2": PinConnection(number="2", net="BUCK_FB")},
            ),
            ComponentIR(
                unique_id="r2",
                designator="R2",
                value="12kΩ",
                footprint="0603",
                lcsc_id="C22790",
                jlc_part_class="Basic Part",
                pins={"1": PinConnection(number="1", net="BUCK_FB"), "2": PinConnection(number="2", net="GND")},
            ),
            ComponentIR(
                unique_id="c1",
                designator="C1",
                value="10uF",
                footprint="0603",
                lcsc_id="C19702",
                jlc_part_class="Basic Part",
                pins={"1": PinConnection(number="1", net="5V"), "2": PinConnection(number="2", net="GND")},
            ),
        ],
        nets={
            name: NetIR.from_name(name)
            for name in ("12V", "5V", "BUCK_FB", "GND")
        },
    )
    # Attach net pin refs cleanly
    from schguard.core.ir import NetPinRef

    for comp in ir.components:
        for pin in comp.pins.values():
            if pin.net in ir.nets:
                ir.nets[pin.net].pins.append(
                    NetPinRef(designator=comp.designator, unique_id=comp.unique_id, pin_number=pin.number, pin_name=pin.name)
                )

    store = ChipKnowledgeStore()
    rep_before = run_audit(ir, knowledge_store=store)
    assert [f.rule_id for f in rep_before.findings] == ["R3_DCDC_VREF_UNKNOWN"]
    assert rep_before.findings[0].auto_fixable is False

    store.register_card(card)
    rep_after = run_audit(ir, knowledge_store=store)
    fb_findings = [f for f in rep_after.findings if f.rule_id == "R3_DCDC_FB_DIVIDER_ERROR"]
    assert len(fb_findings) == 1
    ev = fb_findings[0].evidence
    assert ev["vout_calculated"] == pytest.approx(9.333, abs=0.01)
    assert ev["recommended_vout"] == pytest.approx(4.917, abs=0.01)
    assert fb_findings[0].auto_fixable is True
    assert fb_findings[0].suggested_actions[0].target_designator == "R1"
    assert fb_findings[0].suggested_actions[0].params["target_ohms"] == pytest.approx(47_000.0)


def test_case06_assertion_reports_fb_fixed_false_when_vref_not_learned() -> None:
    from schguard.agent.loop import AgentEcoDecision, AgentIntent, AgentRunResult
    from schguard.bench import evaluate_case_assertions
    from schguard.core import AuditReport, ChipSpecCard, Finding, Severity
    from schguard.eco import EcoExecutionReport

    finding = Finding(
        rule_id="R3_DCDC_VREF_UNKNOWN",
        rule_group="R3_POWER",
        severity=Severity.INFO,
        title="unknown vref",
        description="",
        auto_fixable=False,
    )
    audit = AuditReport(project_name="case06_lmr33630_datasheet", findings=[finding])
    eco = EcoExecutionReport(
        project_name="case06_lmr33630_datasheet",
        project_dir=".",
        status="NO_OP",
        baseline_digest="abc",
        final_digest="abc",
        audit_before=audit,
        audit_after=audit,
    )
    result = AgentRunResult(
        vendor="openai",
        vendor_label="OpenAI",
        model_requested="gpt-5.6-sol",
        model_reported="gpt-5.6-sol",
        project_name="case06_lmr33630_datasheet",
        user_prompt="",
        intent=AgentIntent(),
        decision=AgentEcoDecision(),
        audit_before=audit,
        learned_specs=[ChipSpecCard(mpn="LMR33630ADDA", lcsc_id="C2866787")],
        eco_report=eco,
    )
    ok, detail = evaluate_case_assertions("case06_lmr33630_datasheet", result)
    assert ok is False
    assert "datasheet_learned=False" in detail
    assert "fb_fixed=False" in detail
