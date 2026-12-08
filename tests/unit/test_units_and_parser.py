"""Unit tests for electrical unit parsing, divider solver, and dual-source .esch2/netlist parser."""

from __future__ import annotations

from pathlib import Path

import pytest

from schguard.core import build_ir_from_netlist, parse_esch2_components
from schguard.core.units import (
    format_ohms,
    infer_rail_voltage,
    is_ground_net,
    normalize_footprint,
    parse_capacitance_farads,
    parse_resistance_ohms,
    parse_tempco_ppm,
    parse_tolerance_pct,
    solve_feedback_divider,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5.1kΩ", 5100.0),
        ("4K7", 4700.0),
        ("2R2", 2.2),
        ("100Ω", 100.0),
        ("1M", 1_000_000.0),
        ("0R", 0.0),
        ("10kΩ ±1%", 10_000.0),
        ("100mΩ", 0.1),
    ],
)
def test_parse_resistance_ohms(raw: str, expected: float) -> None:
    assert parse_resistance_ohms(raw) == pytest.approx(expected, rel=1e-6)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("100nF", 100e-9),
        ("0.1uF", 0.1e-6),
        ("10μF", 10e-6),
        ("22pF", 22e-12),
        ("4u7", 4.7e-6),
    ],
)
def test_parse_capacitance_farads(raw: str, expected: float) -> None:
    assert parse_capacitance_farads(raw) == pytest.approx(expected, rel=1e-6)


def test_parse_tolerance_tempco_and_footprint() -> None:
    assert parse_tolerance_pct("±0.1%") == pytest.approx(0.1)
    assert parse_tolerance_pct("5%") == pytest.approx(5.0)
    assert parse_tempco_ppm("±25ppm/℃") == pytest.approx(25.0)
    assert normalize_footprint("R0603") == "0603"
    assert normalize_footprint("C0402") == "0402"
    assert format_ohms(5100.0) == "5.1kΩ"


def test_voltage_and_ground_inference() -> None:
    assert is_ground_net("GND") is True
    assert is_ground_net("AGND") is True
    assert is_ground_net("PWR_GND") is True
    assert is_ground_net("3V3") is False
    assert infer_rail_voltage("3V3") == pytest.approx(3.3)
    assert infer_rail_voltage("+5V") == pytest.approx(5.0)
    assert infer_rail_voltage("VBUS") == pytest.approx(5.0)
    assert infer_rail_voltage("VDD_1V8") == pytest.approx(1.8)
    assert infer_rail_voltage("GND") == pytest.approx(0.0)
    assert infer_rail_voltage("I2C_SDA") is None


def test_solve_feedback_divider_for_sy8089_3v3() -> None:
    # Vref = 0.6V, Vtarget = 3.3V, Rbot = 10k -> ideal Rtop = 45k -> standard 47k or 43k/45.3k
    r_top, r_bot, v_calc = solve_feedback_divider(0.6, 3.3, r_bot_fixed=10_000.0)
    assert r_bot == 10_000.0
    assert abs(v_calc - 3.3) / 3.3 < 0.05
    # Unconstrained basic pair search should achieve < 1% error
    r_top2, r_bot2, v_calc2 = solve_feedback_divider(0.6, 3.3)
    assert abs(v_calc2 - 3.3) / 3.3 < 0.015
    assert r_top2 > r_bot2


def test_parse_esch2_inherits_device_attrs_and_honors_tombstones(tmp_path: Path) -> None:
    esch2 = tmp_path / "P1.esch2"
    esch2.write_text(
        "\n".join(
            [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"DEVICE","uuid":"dev_frame"}|',
                '{"type":"META","ticket":1,"id":"META"}||{"title":"Drawing-Symbol_A4","tags":["特殊器件"],"attributes":{}}|',
                '{"type":"DOCHEAD","ticket":2}||{"docType":"DEVICE","uuid":"dev_r5k1"}|',
                '{"type":"META","ticket":2,"id":"META"}||{"title":"0603WAF5101T5E","tags":["电阻"],"attributes":{"Value":"5.1kΩ","Supplier Part":"C23186","JLCPCB Part Class":"Basic Part","Tolerance":"±1%"}}|',
                '{"type":"DOCHEAD","ticket":3}||{"docType":"SCH_PAGE","uuid":"page1"}|',
                '{"type":"META","ticket":3,"id":"META"}||{"title":"P1"}|',
                # Frame component (must be filtered out)
                '{"type":"COMPONENT","ticket":4,"id":"frame1"}||{"x":0,"y":0,"rotation":0,"attrs":{"DeviceName":"{\\"uuid\\":\\"dev_frame\\",\\"name\\":\\"Drawing-Symbol_A4\\"}"}}|',
                # Live resistor R1 inheriting Value/LCSC from DEVICE, overriding Designator & Unique ID
                '{"type":"COMPONENT","ticket":5,"id":"comp_r1"}||{"x":400,"y":300,"rotation":0,"attrs":{"DeviceName":"{\\"uuid\\":\\"dev_r5k1\\",\\"name\\":\\"0603WAF5101T5E\\"}"}}|',
                '{"type":"ATTR","ticket":6,"id":"a1"}||{"parentId":"comp_r1","key":"Designator","value":"R1"}|',
                '{"type":"ATTR","ticket":7,"id":"a2"}||{"parentId":"comp_r1","key":"Unique ID","value":"gge1"}|',
                '{"type":"ATTR","ticket":8,"id":"a3"}||{"parentId":"comp_r1","key":"Value","value":null}|',
                # Deleted component followed by tombstone
                '{"type":"COMPONENT","ticket":9,"id":"comp_del"}||{"x":100,"y":100,"rotation":0,"attrs":{"DeviceName":"{\\"uuid\\":\\"dev_r5k1\\"}"}}|',
                '{"type":"COMPONENT","ticket":10,"id":"comp_del"}|||',
            ]
        ),
        encoding="utf-8",
    )

    comps = parse_esch2_components(esch2)
    assert len(comps) == 1
    c = comps[0]
    assert c["primitive_id"] == "comp_r1"
    assert c["unique_id"] == "gge1"
    assert c["designator"] == "R1"
    assert c["x"] == 400
    assert c["y"] == 300
    assert c["props"]["Value"] == "5.1kΩ"
    assert c["props"]["Supplier Part"] == "C23186"
    assert c["props"]["JLCPCB Part Class"] == "Basic Part"

    # Verify overlay merge into JLCEDA netlist IR
    netlist = {
        "projectId": "proj123",
        "components": {
            "gge1": {
                "props": {
                    "Unique ID": "gge1",
                    "Designator": "R1",
                    "Value": "5.1kΩ",
                    "Supplier Part": "C23186",
                    "JLCPCB Part Class": "Basic Part",
                    "Supplier Footprint": "0603",
                },
                "pinInfoMap": {
                    "1": {"number": "1", "name": "1", "net": "USB_CC1"},
                    "2": {"number": "2", "name": "2", "net": "GND"},
                },
            }
        },
    }
    ir = build_ir_from_netlist(netlist, project_name="demo", esch2_overlays=comps)
    r1 = ir.component_by_designator("R1")
    assert r1 is not None
    assert r1.primitive_id == "comp_r1"
    assert r1.x == 400 and r1.y == 300
    assert r1.resistance_ohms == 5100.0
    assert "USB_CC1" in ir.nets and "GND" in ir.nets
    assert ir.other_net_of_two_pin(r1, "USB_CC1") == "GND"
