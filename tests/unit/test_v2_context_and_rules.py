"""Unit tests for SchGuard-AI v0.2: board-scoped attach, DRC grouping, context pack, and hardened R3–R6 rules."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from schguard.cli import app
from schguard.core import (
    Severity,
    build_ir_from_eprj3_offline,
    build_ir_from_netlist,
    build_schematic_context,
    discover_nearby_datasheets,
)
from schguard.core.rules import run_audit
from schguard.core.units import parse_current_amps
from schguard.eda import ActiveSessionInfo, DrcReport, DrcViolation, EdaClient, OverlapReport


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
    power: str = "",
    description: str = "",
    pins: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    pin_map = {}
    for pnum, (pname, pnet) in (pins or {}).items():
        pin_map[pnum] = {"number": pnum, "name": pname, "net": pnet}
    props: dict[str, Any] = {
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
    }
    if power:
        props["Power(Watts)"] = power
    return uid, {"props": props, "pinInfoMap": pin_map}


def _netlist(*entries: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {"projectId": "test-v2", "components": dict(entries)}


# ------------------------------------------------------------------
# 1. Board-level scoping, .eprj2 source_path preservation, DRC summary
# ------------------------------------------------------------------


def test_attach_session_scopes_to_active_board_preserves_eprj2_path_and_restores_pcb_tab(tmp_path: Path) -> None:
    eprj2 = tmp_path / "4G.eprj2"
    eprj2.write_text("dummy", encoding="utf-8")

    eda = EdaClient(executable="dummy")
    eda.list_sessions = lambda alive_only=True: [  # type: ignore[method-assign]
        ActiveSessionInfo(
            session_id="sess-v7",
            status="alive",
            headless=False,
            origin="user",
            path=str(eprj2),
            title="4G | 嘉立创EDA(专业版)",
        )
    ]

    restored_uuids: list[str] = []
    eda.restore_document = lambda handle, doc_uuid: restored_uuids.append(doc_uuid)  # type: ignore[method-assign]
    eda.invoke_js = lambda sid, code, args=None, timeout_ms=60000: {  # type: ignore[method-assign]
        "projectId": "proj-4g",
        "projectName": "4G",
        "boardName": "v7",
        "schematicUuid": "sch-v21",
        "schematicName": "V2_1",
        "pageUuid": "pg-mcu",
        "pageName": "MCU",
        "originalDocUuid": "pcb-v7-uuid",  # Simulate attaching while user is viewing PCB tab
        "allBoards": ["v7", "Board1", "Board2"],
        "allSchematics": ["V2_1", "V2", "Schematic1", "V1"],
        # Deliberately include pages from another schematic to verify Python-side defensive filtering too
        "pages": [
            {"schematicUuid": "sch-v21", "schematicName": "V2_1", "pageUuid": "pg-mcu", "pageName": "MCU"},
            {"schematicUuid": "sch-v21", "schematicName": "V2_1", "pageUuid": "pg-boost", "pageName": "升压电路"},
            {"schematicUuid": "sch-v2", "schematicName": "V2", "pageUuid": "pg-old", "pageName": "MCU"},
        ],
    }

    with eda.attached_session() as handle:
        assert handle.is_local_eprj3 is False
        assert handle.source_path == eprj2
        assert handle.identity.board_name == "v7"
        assert handle.identity.schematic_name == "V2_1"
        assert [p.page_name for p in handle.pages] == ["MCU", "升压电路"]
        assert handle.all_boards == ["v7", "Board1", "Board2"]
        assert handle.other_schematics == ["V2", "Schematic1", "V1"]

    assert restored_uuids == ["pcb-v7-uuid"], "Should restore user's original PCB tab on exit"


def test_drc_report_summary_by_rule_preserves_actionable_and_collapses_grid_noise() -> None:
    report = DrcReport(
        violations=[
            DrcViolation(
                type="error",
                rule="SHORT",
                message="Short circuit",
                primitives=[{"primitiveId": "e1", "sheet": "pg1", "name": "3V3"}],
            ),
            DrcViolation(
                type="warn",
                rule="SHOWDANDLING",
                primitives=[{"primitiveId": "w1", "sheet": "pg1", "name": "$1N58"}],
            ),
            DrcViolation(
                type="warn",
                rule="CHECKFLOATPIN",
                primitives=[{"primitiveId": "w2", "sheet": "pg2", "designator": "SW2", "name": "6"}],
            ),
            DrcViolation(
                type="warn",
                rule="NETOBJECTONGRID",
                primitives=[{"primitiveId": "n1", "sheet": "pg1", "name": "R1"}],
            ),
            DrcViolation(
                type="warn",
                rule="NETOBJECTONGRID",
                primitives=[{"primitiveId": "n2", "sheet": "pg1", "name": "R2"}],
            ),
        ]
    )
    summary = report.summary_by_rule(page_uuid_to_name={"pg1": "MCU", "pg2": "太阳能充放电电路"})
    assert summary["total"] == 5
    assert summary["error_count"] == 1
    assert summary["warn_count"] == 4
    assert summary["counts_by_rule"]["NETOBJECTONGRID"] == 2
    assert summary["collapsed_noise_rules"] == {"NETOBJECTONGRID": 2}
    assert "NETOBJECTONGRID" not in summary["actionable_warnings"]
    assert len(summary["errors"]) == 1
    assert summary["actionable_warnings"]["SHOWDANDLING"][0]["primitives"][0]["page"] == "MCU"
    assert summary["actionable_warnings"]["CHECKFLOATPIN"][0]["primitives"][0]["page"] == "太阳能充放电电路"


# ------------------------------------------------------------------
# 2. Units & Schematic Context Pack
# ------------------------------------------------------------------


def test_parse_current_amps_and_fuse_hold_vs_imax() -> None:
    assert parse_current_amps("50mA") == 0.05
    assert parse_current_amps("50mA@30VDC") == 0.05
    assert parse_current_amps("1.5A") == 1.5
    assert parse_current_amps("500uA") == 0.0005

    nl = _netlist(
        _comp(
            "f1",
            "F1",
            name="BSMD0603L-150",
            description="耐压(Vmax):6V;最大电流(Imax):50A;保持电流(Ihold):1.5A;跳闸电流(Itrip):3A;",
            pins={"1": ("1", "N1"), "2": ("2", "BAT")},
        ),
        _comp(
            "sw2",
            "SW2",
            name="MST22D18G2",
            description="电路结构:双刀双掷;额定电流:50mA;额定电压:12V;",
            pins={"1": ("1", "N0"), "2": ("2", "N1")},
        ),
    )
    ir = build_ir_from_netlist(nl)
    assert ir.component_by_designator("F1").current_rating_a == 1.5  # type: ignore[union-attr]
    assert ir.component_by_designator("SW2").current_rating_a == 0.05  # type: ignore[union-attr]


def test_discover_nearby_datasheets_and_build_schematic_context(tmp_path: Path) -> None:
    eprj2 = tmp_path / "board.eprj2"
    eprj2.write_text("", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    pdf_a = docs / "ads1115.pdf"
    pdf_a.write_bytes(b"%PDF-1.4")
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "ignored.pdf").write_bytes(b"%PDF-1.4")

    found = discover_nearby_datasheets(eprj2)
    assert str(pdf_a.resolve()) in found
    assert not any(".git" in p for p in found)

    nl = _netlist(
        _comp(
            "u1",
            "U1",
            name="STM32F103C8T6",
            pins={"1": ("VBAT", "VBAT0"), "2": ("VDD", "3V3"), "3": ("VSS", "GND")},
        ),
        _comp(
            "sw2",
            "SW2",
            name="MST22D18G2",
            description="额定电流:50mA;额定电压:12V;",
            pins={"1": ("1", "$3N26"), "2": ("2", "$3N35")},
        ),
        _comp(
            "f1",
            "F1",
            name="BSMD0603L-150",
            description="保持电流(Ihold):1.5A;",
            pins={"1": ("1", "$3N35"), "2": ("2", "BAT")},
        ),
        _comp("u6", "U6", name="CN3791", pins={"1": ("BAT", "BAT"), "2": ("GND", "GND")}),
        _comp("c1", "C1", value="100nF", pins={"1": ("1", "3V3"), "2": ("2", "GND")}),
    )
    ir = build_ir_from_netlist(nl, project_name="4G", schematic_name="V2_1")
    pack = build_schematic_context(
        ir,
        board_name="v7",
        pages_scanned=["MCU", "太阳能充放电电路"],
        other_schematics=["V2", "V1"],
        page_annotations={"MCU": ["STM32F103C8T6", "4G模块"]},
        component_pages={"U1": "MCU", "SW2": "太阳能充放电电路", "F1": "太阳能充放电电路"},
        source_path=eprj2,
        overlaps=OverlapReport(overlaps=[{"a": "C3", "b": "SW1", "pageName": "MCU"}]),
    )
    assert pack.project_meta["board_name"] == "v7"
    assert pack.project_meta["other_schematics_in_project"] == ["V2", "V1"]
    assert any(r["net"] == "3V3" and r["max_cap_uf"] == 0.1 for r in pack.power_rails)
    series_des = {e["designator"] for e in pack.power_path_series_elements}
    assert {"SW2", "F1"} <= series_des
    assert pack.single_pin_nets[0]["net"] == "VBAT0"
    assert pack.single_pin_nets[0]["is_power_like"] is True
    assert pack.page_annotations["MCU"] == ["STM32F103C8T6", "4G模块"]
    assert str(pdf_a.resolve()) in pack.local_datasheets
    u1_entry = next(a for a in pack.active_components if a["designator"] == "U1")
    assert u1_entry["page"] == "MCU"


# ------------------------------------------------------------------
# 3. Hardened R5, R6, R3, R4 Rules (Positive & Negative Cases)
# ------------------------------------------------------------------


def test_r5_protects_low_ohm_and_elevated_power_and_recommends_board_basic_reuse() -> None:
    nl = _netlist(
        # Low-ohm current sense resistor (0.22Ω, 0603, 200mW) -> MUST be protected
        _comp(
            "r28",
            "R28",
            value="220mΩ",
            lcsc="C50670168",
            jlc_class="Extended Part",
            footprint="0603",
            tolerance="±1%",
            power="200mW",
            pins={"1": ("1", "N1"), "2": ("2", "N2")},
        ),
        # Elevated-power 0603 resistor (100Ω, 200mW > 100mW*1.25) -> MUST be protected
        _comp(
            "r_pwr",
            "R90",
            value="100Ω",
            lcsc="C999999",
            jlc_class="Extended Part",
            footprint="0603",
            tolerance="±1%",
            power="200mW",
            pins={"1": ("1", "N2"), "2": ("2", "N3")},
        ),
        # Existing Basic Part 1uF 0603 on the board
        _comp(
            "c23",
            "C23",
            value="1uF",
            lcsc="C15849",
            jlc_class="Basic Part",
            footprint="0603",
            tolerance="±10%",
            tempco="X5R",
            pins={"1": ("1", "5V"), "2": ("2", "GND")},
        ),
        # Extended Part 1uF 0603 -> should recommend reusing C15849
        _comp(
            "c47",
            "C47",
            value="1uF",
            lcsc="C1592",
            jlc_class="Extended Part",
            footprint="0603",
            tolerance="±10%",
            tempco="X5R",
            pins={"1": ("1", "+6V"), "2": ("2", "AGND")},
        ),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R5_BOM_JLC"])
    by_des = {f.component_designators[0]: f for f in rep.findings}

    assert by_des["R28"].rule_id == "R5_BOM_PRECISION_PROTECTED"
    assert by_des["R28"].auto_fixable is False
    assert by_des["R90"].rule_id == "R5_BOM_PRECISION_PROTECTED"
    assert by_des["R90"].auto_fixable is False

    assert by_des["C47"].rule_id == "R5_BOM_EXTENDED_TO_BASIC"
    assert by_des["C47"].auto_fixable is True
    assert by_des["C47"].evidence["preferred_lcsc"] == "C15849"
    assert by_des["C47"].evidence["reuses_existing_board_part"] is True
    assert by_des["C47"].suggested_actions[0].params["preferred_lcsc"] == "C15849"


def test_r6_catches_floating_mcu_vbat_and_passes_when_connected() -> None:
    nl_bad = _netlist(
        _comp(
            "u1",
            "U1",
            name="STM32F103C8T6",
            pins={
                "1": ("VBAT", "VBAT0"),
                "7": ("NRST", "NRST"),
                "8": ("VSSA", "GND"),
                "9": ("VDDA", "3V3"),
                "24": ("VDD_1", "3V3"),
                "44": ("BOOT0", "BOOT0"),
            },
        ),
        _comp("c3", "C3", value="100nF", pins={"1": ("1", "NRST"), "2": ("2", "GND")}),
        _comp("r8", "R8", value="10kΩ", pins={"1": ("1", "BOOT0"), "2": ("2", "GND")}),
    )
    rep_bad = run_audit(build_ir_from_netlist(nl_bad), enabled_groups=["R6_MCU"])
    aux_findings = [f for f in rep_bad.findings if f.rule_id == "R6_MCU_AUX_POWER_FLOATING"]
    assert len(aux_findings) == 1
    assert aux_findings[0].severity == Severity.ERROR
    assert aux_findings[0].auto_fixable is False
    assert aux_findings[0].evidence["pin_name"] == "VBAT"

    # Connect VBAT to 3V3 -> finding disappears
    nl_good = _netlist(
        _comp(
            "u1",
            "U1",
            name="STM32F103C8T6",
            pins={
                "1": ("VBAT", "3V3"),
                "7": ("NRST", "NRST"),
                "8": ("VSSA", "GND"),
                "9": ("VDDA", "3V3"),
                "24": ("VDD_1", "3V3"),
                "44": ("BOOT0", "BOOT0"),
            },
        ),
        _comp("c3", "C3", value="100nF", pins={"1": ("1", "NRST"), "2": ("2", "GND")}),
        _comp("r8", "R8", value="10kΩ", pins={"1": ("1", "BOOT0"), "2": ("2", "GND")}),
    )
    rep_good = run_audit(build_ir_from_netlist(nl_good), enabled_groups=["R6_MCU"])
    assert not any(f.rule_id == "R6_MCU_AUX_POWER_FLOATING" for f in rep_good.findings)


def test_r3_catches_series_switch_current_bottleneck_and_ignores_reset_button() -> None:
    nl = _netlist(
        _comp(
            "sw1",
            "SW1",
            name="TS-1101",
            description="触点电流:50mA;额定电压:12V;",
            pins={"1": ("1", "GND"), "2": ("2", "NRST")},
        ),
        _comp(
            "sw2",
            "SW2",
            name="MST22D18G2",
            description="电路结构:双刀双掷;额定电流:50mA;额定电压:12V;",
            pins={"1": ("1", "$3N26"), "2": ("2", "$3N35")},
        ),
        _comp(
            "f1",
            "F1",
            name="BSMD0603L-150",
            description="最大电流(Imax):50A;保持电流(Ihold):1.5A;",
            pins={"1": ("1", "$3N35"), "2": ("2", "BAT")},
        ),
        # Adequately rated 3A switch in series with 1.5A fuse -> MUST NOT trigger
        _comp(
            "sw3",
            "SW3",
            name="POWER_SLIDE_3A",
            description="额定电流:3A;额定电压:12V;",
            pins={"1": ("1", "IN_OK"), "2": ("2", "FUSE_OK")},
        ),
        _comp(
            "f2",
            "F2",
            name="FUSE_1A5",
            description="保持电流(Ihold):1.5A;",
            pins={"1": ("1", "FUSE_OK"), "2": ("2", "5V")},
        ),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R3_POWER"])
    bottlenecks = [f for f in rep.findings if f.rule_id == "R3_POWER_SERIES_CURRENT_BOTTLENECK"]
    assert len(bottlenecks) == 1
    assert bottlenecks[0].severity == Severity.CRITICAL
    assert bottlenecks[0].auto_fixable is False
    assert "SW2" in bottlenecks[0].component_designators
    assert bottlenecks[0].evidence["fuse_current_a"] == 1.5
    assert bottlenecks[0].evidence["switch_current_a"] == 0.05


def test_r3_mc34063_boost_and_inverting_low_bulk_cap_without_inverting_fb_false_positive() -> None:
    nl = _netlist(
        # Positive boost MC34063 (+6V_IN) with accurate divider (6.15V) and only 100nF before L6
        _comp(
            "u10",
            "U10",
            name="MC34063ADR",
            pins={
                "1": ("SWC", "$2N18"),
                "2": ("SWE", "GND"),
                "4": ("GND", "GND"),
                "5": ("COMP", "$2N25"),
                "6": ("VCC", "5V_1"),
            },
        ),
        _comp("d3", "D3", name="SS34", pins={"1": ("A", "$2N18"), "2": ("K", "+6V_IN")}),
        _comp("r30", "R30", value="4.7kΩ", pins={"1": ("1", "$2N25"), "2": ("2", "+6V_IN")}),
        _comp("r29", "R29", value="1.2kΩ", pins={"1": ("1", "$2N25"), "2": ("2", "GND")}),
        _comp("c29", "C29", value="100nF", pins={"1": ("1", "GND"), "2": ("2", "+6V_IN")}),
        _comp("l6", "L6", value="100uH", pins={"1": ("1", "+6V"), "2": ("2", "+6V_IN")}),
        # Inverting MC34063 (-6V_IN) with only 100nF before L7 -> must NOT trigger FB error, MUST trigger low bulk cap
        _comp(
            "u11",
            "U11",
            name="MC34063ADR",
            pins={
                "1": ("SWC", "$2N7"),
                "2": ("SWE", "$2N9"),
                "4": ("GND", "-6V_IN"),
                "5": ("COMP", "$2N3"),
                "6": ("VCC", "5V_1"),
            },
        ),
        _comp("d2", "D2", name="SS34", pins={"1": ("A", "-6V_IN"), "2": ("K", "$2N9")}),
        _comp("r32", "R32", value="4.7kΩ", pins={"1": ("1", "$2N3"), "2": ("2", "GND")}),
        _comp("r33", "R33", value="1.2kΩ", pins={"1": ("1", "-6V_IN"), "2": ("2", "$2N3")}),
        _comp("c34", "C34", value="100nF", pins={"1": ("1", "GND"), "2": ("2", "-6V_IN")}),
        _comp("l7", "L7", value="100uH", pins={"1": ("1", "-6V_IN"), "2": ("2", "-6V")}),
        # Healthy MT3608 5V boost with 10uF output cap -> MUST NOT trigger low bulk cap
        _comp(
            "u9",
            "U9",
            name="MT3608L",
            pins={"1": ("SW", "$2N44"), "2": ("GND", "GND"), "3": ("FB", "$2N41"), "5": ("VIN", "BAT1")},
        ),
        _comp("d1", "D1", name="SS34", pins={"1": ("A", "$2N44"), "2": ("K", "5V")}),
        _comp("r25", "R25", value="110kΩ", pins={"1": ("1", "$2N41"), "2": ("2", "5V")}),
        _comp("r26", "R26", value="15kΩ", pins={"1": ("1", "$2N41"), "2": ("2", "GND")}),
        _comp("c21", "C21", value="10uF", pins={"1": ("1", "5V"), "2": ("2", "GND")}),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R3_POWER"])
    assert not any(f.rule_id == "R3_DCDC_FB_DIVIDER_ERROR" for f in rep.findings)
    low_bulk = [f for f in rep.findings if f.rule_id == "R3_SWITCHING_OUTPUT_LOW_BULK_CAP"]
    rails = {f.evidence["rail"] for f in low_bulk}
    assert rails == {"+6V_IN", "-6V_IN"}
    assert all(f.severity == Severity.WARNING and not f.auto_fixable for f in low_bulk)


def test_r4_catches_unclamped_series_resistor_cross_domain_and_respects_clamp_or_divider() -> None:
    # Unclamped: OPA4171 (±6V) OUTD -> R11 (1kΩ) -> ADS1115 (3V3) AIN0
    nl_unclamped = _netlist(
        _comp(
            "u19",
            "U19",
            name="OPA4171AIPWR",
            pins={"4": ("V+", "+6V"), "11": ("V-", "-6V"), "14": ("OUTD", "AIN0")},
        ),
        _comp(
            "u2",
            "U2",
            name="ADS1115IDGSR",
            pins={"8": ("VDD", "3V3"), "3": ("GND", "AGND"), "4": ("AIN0", "$4N85")},
        ),
        _comp("r11", "R11", value="1kΩ", pins={"1": ("1", "$4N85"), "2": ("2", "AIN0")}),
    )
    rep_bad = run_audit(build_ir_from_netlist(nl_unclamped), enabled_groups=["R4_VOLTAGE_DOMAIN"])
    series_hits = [f for f in rep_bad.findings if f.rule_id == "R4_CROSS_VOLTAGE_SERIES_UNCLAMPED"]
    assert len(series_hits) == 1
    assert series_hits[0].severity == Severity.WARNING
    assert series_hits[0].auto_fixable is False
    assert series_hits[0].evidence["resistor"] == "R11"

    # Clamped with BAT54S Schottky diode on LV net -> MUST NOT fire
    nl_clamped = _netlist(
        _comp(
            "u19",
            "U19",
            name="OPA4171AIPWR",
            pins={"4": ("V+", "+6V"), "11": ("V-", "-6V"), "14": ("OUTD", "AIN0")},
        ),
        _comp(
            "u2",
            "U2",
            name="ADS1115IDGSR",
            pins={"8": ("VDD", "3V3"), "3": ("GND", "AGND"), "4": ("AIN0", "$4N85")},
        ),
        _comp("r11", "R11", value="1kΩ", pins={"1": ("1", "$4N85"), "2": ("2", "AIN0")}),
        _comp("d9", "D9", name="BAT54S", pins={"1": ("A", "AGND"), "2": ("K", "3V3"), "3": ("COM", "$4N85")}),
    )
    rep_clamped = run_audit(build_ir_from_netlist(nl_clamped), enabled_groups=["R4_VOLTAGE_DOMAIN"])
    assert not any(f.rule_id == "R4_CROSS_VOLTAGE_SERIES_UNCLAMPED" for f in rep_clamped.findings)

    # Resistor divider to AGND on LV net -> MUST NOT fire
    nl_divider = _netlist(
        _comp(
            "u19",
            "U19",
            name="OPA4171AIPWR",
            pins={"4": ("V+", "+6V"), "11": ("V-", "-6V"), "14": ("OUTD", "AIN0")},
        ),
        _comp(
            "u2",
            "U2",
            name="ADS1115IDGSR",
            pins={"8": ("VDD", "3V3"), "3": ("GND", "AGND"), "4": ("AIN0", "$4N85")},
        ),
        _comp("r11", "R11", value="10kΩ", pins={"1": ("1", "$4N85"), "2": ("2", "AIN0")}),
        _comp("r11b", "R11B", value="10kΩ", pins={"1": ("1", "$4N85"), "2": ("2", "AGND")}),
    )
    rep_div = run_audit(build_ir_from_netlist(nl_divider), enabled_groups=["R4_VOLTAGE_DOMAIN"])
    assert not any(f.rule_id == "R4_CROSS_VOLTAGE_SERIES_UNCLAMPED" for f in rep_div.findings)


# ------------------------------------------------------------------
# 4. Offline Benchmark Regression Guard (case01–case05) & CLI smoke
# ------------------------------------------------------------------


def test_examples_case01_to_case05_offline_regression() -> None:
    examples_root = Path(__file__).resolve().parents[2] / "examples"
    if not examples_root.is_dir():
        return
    new_rule_ids = {
        "R6_MCU_AUX_POWER_FLOATING",
        "R3_POWER_SERIES_CURRENT_BOTTLENECK",
        "R3_SWITCHING_OUTPUT_LOW_BULK_CAP",
        "R4_CROSS_VOLTAGE_SERIES_UNCLAMPED",
    }
    for case_dir in sorted(examples_root.iterdir()):
        if not case_dir.is_dir() or not case_dir.name.startswith("case0"):
            continue
        ir = build_ir_from_eprj3_offline(case_dir)
        rep = run_audit(ir)
        triggered_new = {f.rule_id for f in rep.findings} & new_rule_ids
        assert not triggered_new, f"{case_dir.name} unexpectedly triggered new rules offline: {triggered_new}"


def test_cli_context_and_check_json_on_netlist_file(tmp_path: Path) -> None:
    nl = _netlist(
        _comp("u1", "U1", name="STM32F103C8T6", pins={"1": ("VBAT", "VBAT0"), "2": ("VDD", "3V3"), "3": ("VSS", "GND")}),
        _comp("c1", "C1", value="100nF", pins={"1": ("1", "3V3"), "2": ("2", "GND")}),
    )
    nl_file = tmp_path / "sample_netlist.json"
    nl_file.write_text(json.dumps(nl, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "stm32_datasheet.pdf").write_bytes(b"%PDF-1.4")

    runner = CliRunner()
    res_check = runner.invoke(app, ["check", str(nl_file), "--json"])
    assert res_check.exit_code == 0, res_check.output
    chk_data = json.loads(res_check.output)
    assert "coverage_notes" in chk_data
    assert any(f["rule_id"] == "R6_MCU_AUX_POWER_FLOATING" for f in chk_data["findings"])

    res_ctx = runner.invoke(app, ["context", str(nl_file), "--json"])
    assert res_ctx.exit_code == 0, res_ctx.output
    ctx_data = json.loads(res_ctx.output)
    assert ctx_data["single_pin_nets"][0]["net"] == "VBAT0"
    assert any("stm32_datasheet.pdf" in p for p in ctx_data["local_datasheets"])
