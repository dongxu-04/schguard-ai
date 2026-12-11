"""Regression unit tests covering all P0/P1 remediation fixes and L1/L2/L3 datasheet learning."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from schguard.agent import (
    AgentEcoDecision,
    AgentIntent,
    AgentRunResult,
    LlmClient,
    build_provider_config,
    extract_json_object,
    extract_datasheet_excerpts,
    find_local_datasheet,
    learn_chip_spec_card,
)
from schguard.bench import evaluate_case_assertions
from schguard.core import (
    ChipKnowledgeStore,
    ChipSpecCard,
    ComponentIR,
    NetIR,
    PinConnection,
    SchematicIR,
    Severity,
    SpecEvidence,
    build_ir_from_netlist,
    parse_esch2_components,
)
from schguard.core.rules import run_audit
from schguard.core.units import (
    infer_rail_voltage,
    is_signal_like_net,
    parse_dielectric_rank,
    parse_power_watts,
    parse_voltage_range,
    parse_voltage_volts,
    solve_optimal_feedback_fix,
)
from schguard.eco import (
    EcoExecutionReport,
    SlotAllocator,
    check_drc_no_new_errors,
    compute_manifest,
    execute_eco_transaction,
    is_candidate_non_degrading,
    manifest_digest,
)
from schguard.eda import DeviceRecord, DrcReport, DrcViolation


def _comp(
    uid: str,
    designator: str,
    *,
    name: str = "",
    value: str = "",
    lcsc: str = "C25804",
    jlc_class: str = "Basic Part",
    footprint: str = "0603",
    tolerance: str = "±1%",
    tempco: str = "±100ppm/℃",
    description: str = "",
    extra_props: dict | None = None,
    pins: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, dict]:
    pin_map = {pnum: {"number": pnum, "name": pname, "net": pnet} for pnum, (pname, pnet) in (pins or {}).items()}
    props = {
        "Unique ID": uid,
        "Designator": designator,
        "DeviceName": name or value,
        "Value": value,
        "Supplier Part": lcsc,
        "JLCPCB Part Class": jlc_class,
        "Supplier Footprint": footprint,
        "Tolerance": tolerance,
        "Temperature Coefficient": tempco,
        "Description": description,
        "Add into BOM": "yes",
        **(extra_props or {}),
    }
    return uid, {"props": props, "pinInfoMap": pin_map}


def test_signal_nets_are_not_misclassified_as_power_rails() -> None:
    for sig in ("VBAT_SENSE", "VBUS_DET", "ADC_3V3_MON", "EN_5V", "PWR_5V_PG", "3V3_CTRL"):
        assert is_signal_like_net(sig) is True
        assert infer_rail_voltage(sig) is None
        assert NetIR.from_name(sig).is_power is False

    for pwr, expected in (("3V3", 3.3), ("+5V", 5.0), ("3V3_AUX", 3.3), ("VDD_1V8", 1.8), ("VBUS", 5.0)):
        assert infer_rail_voltage(pwr) == pytest.approx(expected)
        assert NetIR.from_name(pwr).is_power is True


def test_component_category_regex_avoids_specialty_prefix_misclassification() -> None:
    assert ComponentIR(unique_id="1", designator="RT1", name="NTC 10k").category == "other"
    assert ComponentIR(unique_id="2", designator="RV1", name="Varistor").category == "other"
    assert ComponentIR(unique_id="3", designator="RN1", name="Resistor Array 4x10k").category == "other"
    assert ComponentIR(unique_id="4", designator="CLK1", name="24MHz Oscillator").category == "other"
    assert ComponentIR(unique_id="5", designator="LS1", name="Buzzer").category == "other"
    assert ComponentIR(unique_id="6", designator="R10", value="10kΩ").category == "resistor"
    assert ComponentIR(unique_id="7", designator="R_CC1", value="5.1kΩ").category == "resistor"
    assert ComponentIR(unique_id="8", designator="C12", value="100nF").category == "capacitor"


def test_electrical_spec_parsers_and_optimal_divider_solver() -> None:
    assert parse_voltage_volts("1.1V@(800mA)") == pytest.approx(1.1)
    assert parse_voltage_volts("300mV") == pytest.approx(0.3)
    assert parse_voltage_range("3.5V~28V") == (3.5, 28.0)
    assert parse_voltage_range("5V；3.3V") == (3.3, 5.0)
    assert parse_power_watts("100mW") == pytest.approx(0.1)
    assert parse_power_watts("1/4W") == pytest.approx(0.25)
    assert parse_dielectric_rank("X7R") == ("X7R", 3)
    assert parse_dielectric_rank("Y5V") == ("Y5V", 1)

    # case02: SY8113 Vref=0.6V, Rtop=100k, Rbot=10k -> optimal single-resistor swap changes Rbot to 22k -> 3.327V (+0.83%)
    plan = solve_optimal_feedback_fix(0.6, 3.3, r_top_cur=100_000.0, r_bot_cur=10_000.0)
    assert plan.target_role == "bot"
    assert plan.r_bot_ohms == 22_000.0
    assert abs(plan.rel_err_pct) < 1.0

    # case05: TPS54332 Vref=0.8V, Rtop=47k, Rbot=10k -> optimal single-resistor swap changes Rbot to 15k -> 3.307V (+0.20%)
    plan5 = solve_optimal_feedback_fix(0.8, 3.3, r_top_cur=47_000.0, r_bot_cur=10_000.0)
    assert plan5.target_role == "bot"
    assert plan5.r_bot_ohms == 15_000.0
    assert abs(plan5.rel_err_pct) < 0.5


def test_r1_skips_dfp_host_port_with_rp_pullup_and_flags_floating_cc() -> None:
    nl_dfp = {
        "projectId": "p1",
        "components": dict(
            [
                _comp("j1", "J1", name="TYPE-C-16P", pins={"1": ("CC1", "CC1"), "2": ("CC2", "CC2"), "3": ("GND", "GND")}),
                _comp("r1", "R1", value="56kΩ", pins={"1": ("1", "CC1"), "2": ("2", "5V")}),
                _comp("r2", "R2", value="56kΩ", pins={"1": ("1", "CC2"), "2": ("2", "5V")}),
            ]
        ),
    }
    rep = run_audit(build_ir_from_netlist(nl_dfp), enabled_groups=["R1_USBC"])
    assert rep.findings == []

    nl_float = {
        "projectId": "p2",
        "components": dict(
            [
                _comp("j1", "J1", name="TYPE-C-16P", pins={"1": ("CC1", ""), "2": ("CC2", ""), "3": ("GND", "DGND")}),
            ]
        ),
    }
    rep2 = run_audit(build_ir_from_netlist(nl_float), enabled_groups=["R1_USBC"])
    cc_findings = [f for f in rep2.findings if f.rule_id == "R1_USBC_CC_MISSING_PULLDOWN"]
    assert len(cc_findings) == 2
    assert all(f.suggested_actions[0].params.get("pin_missing_net") is True for f in cc_findings)
    assert all(f.suggested_actions[0].params.get("rail") == "DGND" for f in cc_findings)


def test_r2_uart_is_honest_manual_tradeoff_not_autofixable() -> None:
    nl = {
        "projectId": "p",
        "components": dict(
            [
                _comp("u1", "U1", name="ESP32-S3", pins={"1": ("TXD0", "UART_BAD")}),
                _comp("u2", "U2", name="CH340G", pins={"1": ("TXD", "UART_BAD")}),
            ]
        ),
    }
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R2_BUS"])
    f = next(x for x in rep.findings if x.rule_id == "R2_UART_TX_TO_TX")
    assert f.auto_fixable is False
    assert f.blocked_reason != ""


def test_r3_never_blind_guesses_unknown_dcdc_vref_and_uses_l1_supply_and_dropout() -> None:
    nl = {
        "projectId": "p",
        "components": dict(
            [
                # Unknown Buck IC NOT in curated table: MUST emit R3_DCDC_VREF_UNKNOWN, NEVER blind-guess 0.6V!
                _comp(
                    "u1",
                    "U1",
                    name="TPS54332DDAR",
                    lcsc="C41312",
                    description="降压型 DC-DC Buck",
                    extra_props={"Voltage - Supply": "3.5V~28V"},
                    pins={"1": ("VIN", "12V"), "2": ("VSENSE", "BUCK_FB"), "3": ("GND", "GND")},
                ),
                _comp("r1", "R1", value="47kΩ", pins={"1": ("1", "3V3"), "2": ("2", "BUCK_FB")}),
                _comp("r2", "R2", value="10kΩ", pins={"1": ("1", "BUCK_FB"), "2": ("2", "GND")}),
                _comp("c1", "C1", value="10uF", pins={"1": ("1", "3V3"), "2": ("2", "GND")}),
                # Unlisted LDO whose dropout comes straight from L1 .esch2 'Voltage Dropout' attr!
                _comp(
                    "u2",
                    "U2",
                    name="EXOTIC_LDO_33",
                    extra_props={"Voltage Dropout": "1.2V@(500mA)", "Voltage - Supply": "2.5V~6V"},
                    pins={"1": ("IN", "VBAT"), "2": ("OUT", "3V3_AUX"), "3": ("GND", "GND")},
                ),
                # IC powered above its L1 max supply rating (12V > 5.5V)
                _comp(
                    "u3",
                    "U3",
                    name="AT24C256C",
                    extra_props={"Voltage - Supply": "1.7V~5.5V"},
                    pins={"1": ("VCC", "12V"), "2": ("GND", "GND")},
                ),
            ]
        ),
    }
    ir = build_ir_from_netlist(nl)
    rep = run_audit(ir, enabled_groups=["R3_POWER"])
    ids = {f.rule_id for f in rep.findings}
    assert "R3_DCDC_VREF_UNKNOWN" in ids
    assert "R3_DCDC_FB_DIVIDER_ERROR" not in ids
    assert "R3_LDO_DROPOUT_INSUFFICIENT" in ids
    assert "R3_IC_SUPPLY_OUT_OF_RANGE" in ids

    # Once a quoted Datasheet ChipSpecCard is registered in ChipKnowledgeStore, R3 computes exact error!
    store = ChipKnowledgeStore()
    store.register_card(
        ChipSpecCard(
            mpn="TPS54332DDAR",
            lcsc_id="C41312",
            vref_v=0.8,
            evidence=[SpecEvidence(source="datasheet_pdf", page=2, quote="VSENSE Reference Voltage (VREF): Typ 0.800 V")],
        )
    )
    rep2 = run_audit(ir, enabled_groups=["R3_POWER"], knowledge_store=store)
    fb = next(f for f in rep2.findings if f.rule_id == "R3_DCDC_FB_DIVIDER_ERROR")
    assert fb.evidence["vout_calculated"] == pytest.approx(4.56, abs=0.01)
    assert fb.suggested_actions[0].target_designator == "R2"
    assert fb.suggested_actions[0].params["target_ohms"] == 15_000.0


def test_r4_does_not_miss_tft_or_sn74hc595_cross_domain_conflict() -> None:
    nl = {
        "projectId": "p",
        "components": dict(
            [
                _comp("u1", "U1", name="TFT_LCD_DRV", description="3.3V TFT Display Controller", pins={"1": ("VDD", "3V3"), "2": ("DIN", "SPI_MOSI")}),
                _comp("u2", "U2", name="SN74HC595DR", description="8-bit Shift Register", pins={"1": ("VCC", "5V"), "2": ("QH", "SPI_MOSI")}),
            ]
        ),
    }
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R4_VOLTAGE_DOMAIN"])
    assert any(f.rule_id == "R4_CROSS_VOLTAGE_DOMAIN_DIRECT" for f in rep.findings)


def test_lock_net_penetrates_to_r5_component_even_without_lock_component() -> None:
    nl = {
        "projectId": "p",
        "components": dict(
            [
                _comp(
                    "r10",
                    "R10",
                    value="10kΩ",
                    lcsc="C98220",
                    jlc_class="Extended Part",
                    footprint="0603",
                    pins={"1": ("1", "3V3"), "2": ("2", "LED_NET")},
                ),
            ]
        ),
    }
    # Lock ONLY the net LED_NET (do NOT pass locked_components=['R10'])
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R5_BOM_JLC"], locked_nets=["LED_NET"])
    r10_f = next(f for f in rep.findings if "R10" in f.component_designators)
    assert r10_f.locked is True
    assert r10_f.auto_fixable is False
    assert "LED_NET" in r10_f.net_names


def test_r6_stm32_nrst_floating_only_adds_cap_and_uses_real_rail_names() -> None:
    nl = {
        "projectId": "p",
        "components": dict(
            [
                _comp(
                    "u1",
                    "U1",
                    name="STM32F103C8T6",
                    pins={"1": ("VDD", "+3.3V"), "2": ("NRST", ""), "3": ("BOOT0", ""), "4": ("VSS", "DGND")},
                ),
                _comp(
                    "u2",
                    "U2",
                    name="ESP32-C3-MINI-1",
                    pins={"1": ("VDD", "+3.3V"), "2": ("EN", ""), "3": ("GPIO9", ""), "4": ("GND", "DGND")},
                ),
            ]
        ),
    }
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R6_MCU"])
    stm_reset = [f for f in rep.findings if "U1" in f.component_designators and "RESET" in f.rule_id]
    assert len(stm_reset) == 1
    assert stm_reset[0].rule_id == "R6_MCU_RESET_MISSING_CAP"
    assert stm_reset[0].suggested_actions[0].params["ground_net"] == "DGND"

    esp_reset = next(f for f in rep.findings if "U2" in f.component_designators and f.rule_id == "R6_MCU_RESET_MISSING_PULLUP")
    assert esp_reset.suggested_actions[0].params["rail"] == "+3.3V"
    assert esp_reset.suggested_actions[0].params["ground_net"] == "DGND"
    assert esp_reset.suggested_actions[0].params["pin_missing_net"] is True
    # ESP32-C3 boot strapping pin is GPIO9
    assert any("U2" in f.component_designators and f.rule_id == "R6_MCU_BOOT_FLOATING" and f.evidence["pin"] == "GPIO9" for f in rep.findings)


def test_bom_matcher_fail_closed_voltage_power_tolerance_and_dielectric() -> None:
    # 10uF 10V X5R Basic Part must NEVER replace a 10uF 25V X7R capacitor
    cap_10v_x5r = DeviceRecord(
        name="CL10A106KP8NNNC",
        jlc_part_class="Basic Part",
        footprint="0603",
        value="10uF",
        tolerance="±10%",
        max_voltage="10V",
        dielectric="X5R",
    )
    assert (
        is_candidate_non_degrading(
            cap_10v_x5r,
            category="capacitor",
            footprint="0603",
            target_farads=10e-6,
            min_voltage_v=25.0,
        )
        is False
    )
    assert (
        is_candidate_non_degrading(
            cap_10v_x5r,
            category="capacitor",
            footprint="0603",
            target_farads=10e-6,
            min_voltage_v=10.0,
            min_dielectric_rank=3,  # X7R required
        )
        is False
    )

    # Missing tolerance on candidate when max_tolerance_pct is requested -> fail-closed!
    res_no_tol = DeviceRecord(name="R0603", jlc_part_class="Basic Part", footprint="0603", value="10kΩ", tolerance="")
    assert (
        is_candidate_non_degrading(
            res_no_tol,
            category="resistor",
            footprint="0603",
            target_ohms=10_000.0,
            max_tolerance_pct=1.0,
        )
        is False
    )

    # 100mW resistor must NOT replace a 250mW resistor
    res_100mw = DeviceRecord(
        name="0603WAF1002T5E",
        jlc_part_class="Basic Part",
        footprint="0603",
        value="10kΩ",
        tolerance="±1%",
        power="100mW",
    )
    assert (
        is_candidate_non_degrading(
            res_100mw,
            category="resistor",
            footprint="0603",
            target_ohms=10_000.0,
            min_power_w=0.25,
        )
        is False
    )


def test_bbox_slot_allocator_avoids_large_ic_footprint_and_multi_page() -> None:
    ir = SchematicIR(
        components=[
            # Huge ESP32-S3-like bounding box covering x=200..450, y=160..460 on P1
            ComponentIR(unique_id="u1", designator="U1", x=325.0, y=310.0, bbox=(200.0, 160.0, 450.0, 460.0), page_name="P1"),
        ]
    )
    alloc = SlotAllocator(ir)
    px, py = alloc.allocate_position(page_name="P1")
    # Must NOT fall inside inflated U1 bbox [160..490, 120..500]
    assert not (160.0 < px < 490.0 and 120.0 < py < 500.0)
    # On page P2 (empty), the very first clean upper-left grid slot (140, 680) is available & outside Title Block!
    p2x, p2y = alloc.allocate_position(page_name="P2")
    assert (p2x, p2y) == (140.0, 680.0)
    assert p2y >= 240.0 and p2x % 10 == 0 and p2y % 10 == 0


def test_drc_gate_catches_new_error_even_when_total_count_is_unchanged() -> None:
    drc0 = DrcReport(violations=[DrcViolation(type="error", rule="OLD_RULE", message="old issue")])
    drc1 = DrcReport(violations=[DrcViolation(type="error", rule="NEW_RULE", message="brand new issue")])
    ok, detail = check_drc_no_new_errors(drc0, drc1)
    assert ok is False
    assert "NEW_RULE" in detail


def test_execute_eco_transaction_guarantees_snapshot_rollback_on_mid_flight_exception(tmp_path: Path) -> None:
    proj = tmp_path / "crash_proj"
    (proj / "sch" / "Schematic1").mkdir(parents=True)
    (proj / "crash_proj.eprj3").write_text('{"name":"crash_proj"}', encoding="utf-8")
    esch2 = proj / "sch" / "Schematic1" / "P1.esch2"
    esch2.write_text("ORIGINAL_CLEAN_CONTENT", encoding="utf-8")
    before_digest = manifest_digest(compute_manifest(proj))

    fake_eda = MagicMock()

    def corrupt_and_crash(*_args, **_kwargs):
        # Simulate Electron partially mutating disk before crashing
        esch2.write_text("CORRUPTED_HALF_WRITTEN_FILE", encoding="utf-8")
        raise RuntimeError("Simulated Electron IPC crash")

    fake_eda.session.return_value.__enter__.side_effect = corrupt_and_crash

    with pytest.raises(RuntimeError, match="Simulated Electron IPC crash"):
        execute_eco_transaction(proj, client=fake_eda)

    # Disk must be cryptographically restored to exact pre-crash baseline!
    assert esch2.read_text(encoding="utf-8") == "ORIGINAL_CLEAN_CONTENT"
    assert manifest_digest(compute_manifest(proj)) == before_digest


def test_providers_security_multi_brace_json_reasoning_and_429_retry() -> None:
    # 1. Multi-brace JSON extraction survives leading prose containing {R10}
    raw = '注意：已跳过锁定器件 {R10} 和 {LED_NET}，最终输出为 {"objective": "ok", "locked_components": ["R10"]}'
    parsed = extract_json_object(raw)
    assert parsed["objective"] == "ok"
    assert parsed["locked_components"] == ["R10"]

    # 2. Gemini API key MUST be in x-goog-api-key header, NEVER in URL query string
    def gemini_handler(req: httpx.Request) -> httpx.Response:
        assert "AIza-secret" not in str(req.url)
        assert req.headers.get("x-goog-api-key") == "AIza-secret"
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": '{"objective":"safe"}'}]}}]},
        )

    cfg_g = build_provider_config("gemini", api_key="AIza-secret")
    with httpx.Client(transport=httpx.MockTransport(gemini_handler)) as http:
        res_g, _ = LlmClient(cfg_g, http_client=http, retry_backoff_s=0.0).complete_structured(
            [{"role": "user", "content": "hi"}], AgentIntent
        )
        assert res_g.objective == "safe"

    # 3. OpenAI reasoning model (o3-mini) uses max_completion_tokens without temperature or response_format
    seen_o3 = {}

    def o3_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_o3.update(body)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"objective":"o3 ok"}'}}]})

    cfg_o3 = build_provider_config("openai", model="o3-mini", api_key="sk-test")
    with httpx.Client(transport=httpx.MockTransport(o3_handler)) as http:
        res_o3, _ = LlmClient(cfg_o3, http_client=http, retry_backoff_s=0.0).complete_structured(
            [{"role": "user", "content": "hi"}], AgentIntent
        )
        assert res_o3.objective == "o3 ok"
        assert "temperature" not in seen_o3
        assert "response_format" not in seen_o3
        assert seen_o3["max_completion_tokens"] >= 4096

    # 4. HTTP 429 rate-limit automatic retry succeeds on second attempt
    tries = {"n": 0}

    def retry_handler(_req: httpx.Request) -> httpx.Response:
        tries["n"] += 1
        if tries["n"] == 1:
            return httpx.Response(429, text="rate limit exceeded")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"objective":"retried"}'}}]})

    cfg_ds = build_provider_config("deepseek", api_key="sk-ds")
    with httpx.Client(transport=httpx.MockTransport(retry_handler)) as http:
        res_ds, _ = LlmClient(cfg_ds, http_client=http, retry_backoff_s=0.0).complete_structured(
            [{"role": "user", "content": "hi"}], AgentIntent
        )
        assert tries["n"] == 2
        assert res_ds.objective == "retried"


def test_case04_bench_assertion_rejects_hallucinated_llm_approval() -> None:
    ir = build_ir_from_netlist(
        {
            "projectId": "p4",
            "components": dict(
                [
                    _comp("u1", "U1", name="AT24C256", pins={"1": ("VCC", "3V3"), "2": ("WP", "SIG")}),
                    _comp("u2", "U2", name="74HC595", pins={"1": ("VCC", "5V"), "2": ("DS", "SIG")}),
                    _comp("r1", "R1", value="10kΩ", lcsc="C5123581", jlc_class="Extended Part", tolerance="±0.1%", tempco="±25ppm/℃"),
                ]
            ),
        }
    )
    audit = run_audit(ir)
    eco = EcoExecutionReport(
        project_name="case04",
        project_dir=".",
        status="NO_OP",
        baseline_digest="a" * 64,
        final_digest="a" * 64,
        audit_before=audit,
        audit_after=audit,
    )
    bad_run = AgentRunResult(
        vendor="test",
        vendor_label="Test",
        model_requested="m1",
        project_name="case04",
        user_prompt="p",
        intent=AgentIntent(),
        decision=AgentEcoDecision(
            approved_op_ids=[],
            raw_approved_op_ids=["ECO-99-HALLUCINATED"],
            hallucinated_op_ids=["ECO-99-HALLUCINATED"],
            manual_tradeoff_advice=["some advice"],
        ),
        audit_before=audit,
        eco_report=eco,
    )
    ok, _ = evaluate_case_assertions("case04_conflict_and_rollback", bad_run)
    assert ok is False


def test_datasheet_pdf_excerpt_and_mock_spec_learning(tmp_path: Path) -> None:
    case05_dir = Path(__file__).resolve().parent.parent.parent / "examples" / "case05_unknown_ic_datasheet"
    comp = ComponentIR(unique_id="u1", designator="U1", name="TPS54332DDAR", mpn="TPS54332DDAR", lcsc_id="C41312")
    ds = find_local_datasheet(case05_dir, comp)
    assert ds is not None and ds.suffix == ".pdf"

    excerpts = extract_datasheet_excerpts(ds)
    assert len(excerpts) == 2
    assert any("0.800 V" in txt for _, txt in excerpts)

    mock_llm = LlmClient(build_provider_config("mock"))
    card, _ = learn_chip_spec_card(comp, ds, mock_llm, cache_dir=tmp_path / "cache")
    assert card.vref_v == pytest.approx(0.8)
    assert len(card.evidence) >= 1 and "0.800 V" in card.evidence[0].quote
    assert (tmp_path / "cache" / "c41312.json").is_file()


def test_parse_esch2_extracts_symbol_part_bbox() -> None:
    case03_esch2 = (
        Path(__file__).resolve().parent.parent.parent
        / "examples"
        / "case03_esp32_minsys_review"
        / "sch"
        / "Schematic1"
        / "P1.esch2"
    )
    comps = parse_esch2_components(case03_esch2)
    u1 = next(c for c in comps if c["designator"] == "U1")
    assert u1["bbox"] is not None
    x0, y0, x1, y1 = u1["bbox"]
    assert (x1 - x0) >= 140.0 and (y1 - y0) >= 250.0


def test_typec_with_u_designator_and_usb_diff_do_not_trigger_r4_and_support_a5_b5() -> None:
    """Real-board regression: USB Type-C with `U2` designator & A5/B5 pins must be connector, no R4 USB_D+ FP."""
    ir = build_ir_from_netlist(
        {
            "projectId": "p_usbc_u",
            "components": dict(
                [
                    _comp(
                        "u2",
                        "U2",
                        name="USB-TYPE-C-019",
                        pins={
                            "A4": ("A4", "VBUS_5V"),
                            "A5": ("A5", "CC1_NET"),
                            "B5": ("B5", ""),  # missing B5 pull-down should be caught by R1!
                            "A6": ("A6", "USB_D+"),
                            "A7": ("A7", "USB_D-"),
                            "A1": ("A1", "GND"),
                        },
                    ),
                    _comp(
                        "u3",
                        "U3",
                        name="ESP32-C3-MINI-1",
                        pins={"3": ("3V3", "3V3_ALWAYS"), "26": ("IO18", "USB_D-"), "27": ("IO19", "USB_D+"), "1": ("GND", "GND")},
                    ),
                    _comp("r1", "R1", value="5.1kΩ", pins={"1": ("1", "CC1_NET"), "2": ("2", "GND")}),
                ]
            ),
        }
    )
    u2 = ir.component_by_designator("U2")
    assert u2 is not None and u2.category == "connector"

    rep = run_audit(ir)
    # R4 MUST NOT false-positive on USB_D+ / USB_D-
    assert not any(f.rule_id == "R4_CROSS_VOLTAGE_DOMAIN_DIRECT" for f in rep.findings)
    # R1 MUST catch the floating B5 pin on A5/B5-style Type-C symbol (while passing A5 which has 5.1k)
    r1_missing = [f for f in rep.findings if f.rule_id == "R1_USBC_CC_MISSING_PULLDOWN"]
    assert len(r1_missing) == 1
    assert r1_missing[0].evidence["pin"] == "B5"


def test_r5_classifies_test_points_as_info_non_part_not_missing_lcsc_warning() -> None:
    ir = build_ir_from_netlist(
        {
            "projectId": "p_tp",
            "components": dict(
                [
                    _comp("tp1", "TP1", name="Test-Point", footprint="Test-Point-0.5mm", lcsc="", jlc_class="", pins={"1": ("1", "USB_D+")}),
                    _comp("b", "B", name="Test-Point", footprint="Test-Point-0.5mm", lcsc="", jlc_class="", pins={"1": ("1", "SIG")}),
                    _comp("u1", "U1", name="CUSTOM_IC", footprint="QFN-16", lcsc="", jlc_class="", pins={"1": ("VCC", "3V3")}),
                ]
            ),
        }
    )
    rep = run_audit(ir, enabled_groups=["R5_BOM_JLC"])
    non_parts = [f for f in rep.findings if f.rule_id == "R5_BOM_NON_PART_IN_BOM"]
    missing = [f for f in rep.findings if f.rule_id == "R5_BOM_MISSING_LCSC"]
    assert sorted(f.component_designators[0] for f in non_parts) == ["B", "TP1"]
    assert all(f.severity == Severity.INFO for f in non_parts)
    assert [f.component_designators[0] for f in missing] == ["U1"]


def test_r3_power_output_island_catches_disconnected_charger_bat_without_touch_sensor_fp() -> None:
    """Real-board regression: TP4057 BAT -> VBAT_SW (only C2) triggers CRITICAL island & hints sibling VBAT."""
    ir = build_ir_from_netlist(
        {
            "projectId": "p_island",
            "components": dict(
                [
                    _comp(
                        "u12",
                        "U12",
                        name="TP4057",
                        pins={"4": ("VCC", "VBUS_5V"), "3": ("BAT", "VBAT_SW"), "2": ("GND", "GND")},
                    ),
                    _comp("c2", "C2", value="10uF", pins={"1": ("1", "GND"), "2": ("2", "VBAT_SW")}),
                    _comp(
                        "u1",
                        "U1",
                        name="RT9080-33GJ5",
                        pins={"1": ("VIN", "VBAT"), "5": ("VOUT", "3V3_ALWAYS"), "2": ("GND", "GND")},
                    ),
                    _comp("u3", "U3", name="ESP32-C3", pins={"3": ("3V3", "3V3_ALWAYS"), "1": ("GND", "GND")}),
                    # Touch sensor with OUT pin must NOT trigger power island
                    _comp(
                        "u5",
                        "U5",
                        name="TTP223-BA6",
                        pins={"5": ("VDD", "3V3_ALWAYS"), "1": ("OUT", "TOUCH_OUT"), "2": ("GND", "GND")},
                    ),
                ]
            ),
        }
    )
    rep = run_audit(ir, enabled_groups=["R3_POWER"])
    islands = [f for f in rep.findings if f.rule_id == "R3_POWER_OUTPUT_ISLAND"]
    assert len(islands) == 1
    assert islands[0].severity == Severity.CRITICAL
    assert islands[0].evidence["source_ic"] == "U12"
    assert islands[0].evidence["island_net"] == "VBAT_SW"
    assert "VBAT" in islands[0].evidence["similar_nets"]
