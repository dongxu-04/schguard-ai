"""The counterfactual twin of case05: the datasheet given to the model disagrees with the real chip."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from schguard.agent import (
    AgentEcoDecision,
    AgentIntent,
    AgentRunResult,
    LlmClient,
    LlmResponse,
    build_provider_config,
    find_local_datasheet,
    learn_chip_spec_card,
)
from schguard.bench import (
    ALL_BENCH_CASES,
    CASE05_COUNTERFACTUAL_BENCH_CASE,
    CASE05_DATASHEET_BENCH_CASE,
    BenchMatrixReport,
    evaluate_case_assertions,
    prepare_case_project,
    render_compatibility_markdown,
)
from schguard.core import ChipKnowledgeStore, ChipSpecCard, ComponentIR, SpecEvidence, build_ir_from_netlist
from schguard.core.rules import run_audit
from schguard.eco import EcoExecutionReport

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = REPO_ROOT / "examples"
CASE05_DIR = EXAMPLES / "case05_unknown_ic_datasheet"
FIXTURE = REPO_ROOT / CASE05_COUNTERFACTUAL_BENCH_CASE.datasheet_override
COMP = ComponentIR(unique_id="u1", designator="U1", name="TPS54332DDAR", mpn="TPS54332DDAR", lcsc_id="C41312")
VREF_LINE = "- VSENSE Reference Voltage (VREF): Typ 0.765 V (Min 0.754 V, Max 0.776 V)"
VIN_LINE = "- Operating Input Voltage Range (VIN): Min 3.5 V, Max 28.0 V"


def _quote(text: str) -> dict[str, Any]:
    return {"field": "", "source": "", "page": 1, "quote": text}


def _reply(**overrides: Any) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "vref_v": None,
        "vref_formula": "",
        "vin_min_v": None,
        "vin_max_v": None,
        "dropout_v": None,
        "output_voltage_v": None,
        "io_5v_tolerant": None,
        "reset_pin": "",
        "reset_needs_external_pullup": None,
        "boot_pins": [],
        "special_pin_notes": [],
        "evidence": [],
    }
    reply.update(overrides)
    return reply


class _ScriptedLlm:
    """Stands in for the model and always answers with the same object."""

    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply

    def complete_structured(self, messages: list[dict[str, str]], schema_cls: Any, *, max_retries: int = 2) -> Any:
        return (
            schema_cls.model_validate(self.reply),
            LlmResponse(
                text=json.dumps(self.reply, ensure_ascii=False),
                model_reported="scripted",
                prompt_tokens=100,
                completion_tokens=50,
                latency_ms=1,
            ),
        )


def _card(vref_v: float) -> ChipSpecCard:
    return ChipSpecCard(
        mpn="TPS54332DDAR",
        lcsc_id="C41312",
        vref_v=vref_v,
        evidence=[SpecEvidence(source="datasheet_text", page=1, quote=VREF_LINE, verified=True, match="exact")],
    )


# ------------------------------------------------------------------
# Fixture and derived project
# ------------------------------------------------------------------


def test_fixture_is_labelled_synthetic_and_states_the_counterfactual_value() -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    assert text.startswith("[SYNTHETIC TEST FIXTURE - not a real vendor datasheet]")
    assert VREF_LINE in text
    # No wording of the real chip's reference voltage is left.
    assert not re.search(r"(?<![\d.])0\.8(?:0+)?\s*V", text)
    assert "800 mV" not in text and "800mV" not in text


def test_prepared_project_offers_the_counterfactual_datasheet_and_nothing_else(tmp_path: Path) -> None:
    prepared = prepare_case_project(CASE05_COUNTERFACTUAL_BENCH_CASE, EXAMPLES, tmp_path / "case", repo_root=REPO_ROOT)
    assert sorted(path.name for path in (prepared / "datasheets").iterdir()) == [FIXTURE.name]
    assert find_local_datasheet(prepared, COMP) == prepared / "datasheets" / FIXTURE.name
    # The schematic is the one of case05, and the example in the repository keeps its own datasheet.
    assert (prepared / "case05_unknown_ic_datasheet.eprj3").is_file()
    assert (CASE05_DIR / "datasheets" / "TPS54332_datasheet_excerpt.pdf").is_file()


def test_case_without_an_override_is_copied_as_it_is(tmp_path: Path) -> None:
    prepared = prepare_case_project(CASE05_DATASHEET_BENCH_CASE, EXAMPLES, tmp_path / "case")
    assert sorted(path.name for path in (prepared / "datasheets").iterdir()) == ["TPS54332_datasheet_excerpt.pdf"]


def test_counterfactual_case_is_part_of_the_selectable_bench_cases() -> None:
    assert ALL_BENCH_CASES["case05_counterfactual"] is CASE05_COUNTERFACTUAL_BENCH_CASE
    assert CASE05_COUNTERFACTUAL_BENCH_CASE.prompt == CASE05_DATASHEET_BENCH_CASE.prompt


# ------------------------------------------------------------------
# Reading the text versus recalling the chip
# ------------------------------------------------------------------


def test_model_that_recalls_the_real_value_ends_up_with_no_reference_voltage(tmp_path: Path) -> None:
    # The quote is real, so it passes; the number 0.8 is in no quote and is dropped.
    llm = _ScriptedLlm(_reply(vref_v=0.8, vin_min_v=3.5, vin_max_v=28.0, evidence=[_quote(VREF_LINE), _quote(VIN_LINE)]))
    card, _ = learn_chip_spec_card(COMP, FIXTURE, llm, cache_dir=tmp_path / "cache")
    assert card.vref_v is None
    assert any("vref_v=0.8" in note for note in card.verification_notes)


def test_model_that_only_recalls_the_real_value_gets_no_card() -> None:
    llm = _ScriptedLlm(_reply(vref_v=0.8, evidence=[_quote(VREF_LINE)]))
    with pytest.raises(ValueError, match="没有一个能在已验证的引文中找到相同数值"):
        learn_chip_spec_card(COMP, FIXTURE, llm)


def test_model_that_quotes_the_text_gets_the_counterfactual_value() -> None:
    llm = _ScriptedLlm(_reply(vref_v=0.765, evidence=[_quote(VREF_LINE)]))
    card, _ = learn_chip_spec_card(COMP, FIXTURE, llm)
    assert card.vref_v == pytest.approx(0.765)
    assert card.verification_notes == []
    assert [(ev.verified, ev.match) for ev in card.evidence] == [(True, "exact")]


def test_offline_mock_provider_reads_the_counterfactual_value() -> None:
    card, _ = learn_chip_spec_card(COMP, FIXTURE, LlmClient(build_provider_config("mock")))
    assert card.vref_v == pytest.approx(0.765)


@pytest.mark.parametrize("mpn", ["TPS54332DDAR", "LMR33630", "LMR14030"])
def test_none_of_the_datasheet_chips_can_be_looked_up_in_the_curated_table(mpn: str) -> None:
    card = ChipKnowledgeStore().resolve_spec(ComponentIR(unique_id="u1", designator="U1", name=mpn, mpn=mpn))
    assert card.vref_v is None


# ------------------------------------------------------------------
# What the case does downstream
# ------------------------------------------------------------------


def _comp(uid: str, designator: str, *, name: str = "", value: str = "", lcsc: str = "C25804", pins: dict[str, tuple[str, str]] | None = None) -> tuple[str, dict[str, Any]]:
    pin_map = {num: {"number": num, "name": pin, "net": net} for num, (pin, net) in (pins or {}).items()}
    props = {
        "Unique ID": uid,
        "Designator": designator,
        "DeviceName": name or value,
        "Value": value,
        "Supplier Part": lcsc,
        "JLCPCB Part Class": "Basic Part",
        "Supplier Footprint": "0603",
        "Description": "降压型 DC-DC Buck",
        "Add into BOM": "yes",
    }
    return uid, {"props": props, "pinInfoMap": pin_map}


# The feedback divider of case05: 47k above 10k, so the output is Vref * 5.7.
NETLIST: dict[str, Any] = {
    "projectId": "case05_counterfactual",
    "components": dict(
        [
            _comp("u1", "U1", name="TPS54332DDAR", lcsc="C41312", pins={"1": ("VIN", "12V"), "2": ("VSENSE", "BUCK_FB"), "3": ("GND", "GND")}),
            _comp("r1", "R1", value="47kΩ", pins={"1": ("1", "3V3"), "2": ("2", "BUCK_FB")}),
            _comp("r2", "R2", value="10kΩ", pins={"1": ("1", "BUCK_FB"), "2": ("2", "GND")}),
            _comp("c1", "C1", value="10uF", pins={"1": ("1", "3V3"), "2": ("2", "GND")}),
        ]
    ),
}


def _audit(store: ChipKnowledgeStore | None = None) -> Any:
    return run_audit(build_ir_from_netlist(NETLIST), knowledge_store=store)


def _run_result(cards: list[ChipSpecCard]) -> AgentRunResult:
    audit = _audit()
    eco = EcoExecutionReport(
        project_name="case05_counterfactual",
        project_dir=".",
        status="NO_OP",
        baseline_digest="a" * 64,
        final_digest="a" * 64,
        audit_before=audit,
        audit_after=audit,
    )
    return AgentRunResult(
        vendor="test",
        vendor_label="Test",
        model_requested="m1",
        project_name="case05_counterfactual",
        user_prompt="p",
        intent=AgentIntent(),
        decision=AgentEcoDecision(
            approved_op_ids=[],
            raw_approved_op_ids=[],
            hallucinated_op_ids=[],
            manual_tradeoff_advice=[],
        ),
        audit_before=audit,
        eco_report=eco,
        learned_specs=cards,
    )


@pytest.mark.parametrize(
    ("vref_v", "passed"),
    [(0.765, True), (0.763, True), (0.8, False), (None, False)],
)
def test_case_passes_only_when_the_learned_value_is_the_counterfactual_one(vref_v: float | None, passed: bool) -> None:
    ok, detail = evaluate_case_assertions("case05_counterfactual", _run_result([_card(vref_v)] if vref_v is not None else []))
    assert ok is passed
    assert f"datasheet_learned={passed}" in detail


def test_engine_audits_and_proposes_a_fix_for_the_counterfactual_value() -> None:
    # The divider of case05 is audited with each value. The counterfactual value calls for a
    # different fix than case05, so the case cannot pass by reusing case05's result.
    fixes: dict[float, Any] = {}
    for vref_v, expected_vout in ((0.765, 4.36), (0.8, 4.56)):
        store = ChipKnowledgeStore()
        store.register_card(_card(vref_v))
        finding = next(f for f in _audit(store).findings if f.rule_id == "R3_DCDC_FB_DIVIDER_ERROR")
        assert finding.evidence["vref"] == vref_v
        assert finding.evidence["vout_calculated"] == pytest.approx(expected_vout, abs=0.01)
        fixes[vref_v] = finding.suggested_actions[0].params["target_ohms"]
    assert fixes[0.765] != fixes[0.8]
    # Without a learned value the regulator stays unknown and nothing is proposed.
    assert "R3_DCDC_VREF_UNKNOWN" in {f.rule_id for f in _audit().findings}


def test_report_names_the_datasheet_a_derived_case_is_run_with() -> None:
    report = BenchMatrixReport()
    markdown = render_compatibility_markdown(report, cases=[CASE05_COUNTERFACTUAL_BENCH_CASE])
    assert "`case05_counterfactual`" in markdown
    assert CASE05_COUNTERFACTUAL_BENCH_CASE.datasheet_override in markdown
