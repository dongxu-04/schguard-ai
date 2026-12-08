"""Comprehensive offline unit tests for R1-R6 deterministic hardware audit rules."""

from __future__ import annotations

from typing import Any

from schguard.core import Severity, build_ir_from_netlist
from schguard.core.rules import run_audit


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
    pins: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    pin_map = {}
    for pnum, (pname, pnet) in (pins or {}).items():
        pin_map[pnum] = {"number": pnum, "name": pname, "net": pnet}
    return uid, {
        "props": {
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
        },
        "pinInfoMap": pin_map,
    }


def _netlist(*entries: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {"projectId": "test-proj", "components": dict(entries)}


# ------------------------------------------------------------------
# R1: USB Type-C
# ------------------------------------------------------------------


def test_r1_usbc_detects_missing_cc_pulldowns_and_wrong_value() -> None:
    nl = _netlist(
        _comp(
            "u_usb",
            "J1",
            name="TYPE-C-16P",
            lcsc="C2765186",
            pins={
                "1": ("VBUS", "VBUS"),
                "2": ("CC1", "USB_CC1"),
                "3": ("CC2", "USB_CC2"),
                "4": ("GND", "GND"),
            },
        ),
        # CC2 has wrong 10k resistor instead of 5.1k; CC1 has nothing
        _comp("r_cc2", "R2", value="10kΩ", pins={"1": ("1", "USB_CC2"), "2": ("2", "GND")}),
    )
    ir = build_ir_from_netlist(nl, project_name="usbc_bug")
    rep = run_audit(ir, enabled_groups=["R1_USBC"])
    ids = {f.rule_id for f in rep.findings}
    assert "R1_USBC_CC_MISSING_PULLDOWN" in ids
    assert "R1_USBC_CC_WRONG_VALUE" in ids
    assert any(f.severity == Severity.CRITICAL and f.auto_fixable for f in rep.findings)


def test_r1_usbc_detects_shared_cc_short_antipattern() -> None:
    nl = _netlist(
        _comp(
            "u_usb",
            "J1",
            name="TYPE-C-16P",
            lcsc="C2765186",
            pins={"1": ("CC1", "CC_SHARED"), "2": ("CC2", "CC_SHARED"), "3": ("GND", "GND")},
        ),
        _comp("r1", "R1", value="5.1kΩ", pins={"1": ("1", "CC_SHARED"), "2": ("2", "GND")}),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R1_USBC"])
    assert any(f.rule_id == "R1_USBC_CC_SHORTED" and not f.auto_fixable for f in rep.findings)


def test_r1_usbc_clean_with_two_independent_5k1_resistors() -> None:
    nl = _netlist(
        _comp(
            "u_usb",
            "J1",
            name="TYPE-C-16P",
            lcsc="C2765186",
            pins={"1": ("VBUS", "VBUS"), "2": ("CC1", "CC1"), "3": ("CC2", "CC2"), "4": ("GND", "GND")},
        ),
        _comp("r1", "R1", value="5.1kΩ", pins={"1": ("1", "CC1"), "2": ("2", "GND")}),
        _comp("r2", "R2", value="5.1kΩ", pins={"1": ("1", "CC2"), "2": ("2", "GND")}),
        _comp("d1", "D1", name="SMBJ5.0A", description="TVS", pins={"1": ("K", "VBUS"), "2": ("A", "GND")}),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R1_USBC"])
    assert rep.findings == []


# ------------------------------------------------------------------
# R2: I2C & UART Bus
# ------------------------------------------------------------------


def test_r2_i2c_missing_pullup_domain_mismatch_and_uart_tx_tx() -> None:
    nl = _netlist(
        _comp(
            "u1",
            "U1",
            name="ESP32-S3",
            pins={
                "1": ("VDD3P3", "3V3"),
                "2": ("I2C_SDA", "I2C_SDA"),
                "3": ("I2C_SCL", "I2C_SCL"),
                "4": ("UART0_TXD", "UART_BAD"),
            },
        ),
        _comp(
            "u2",
            "U2",
            name="BMP280",
            pins={
                "1": ("VDD", "3V3"),
                "2": ("SDA", "I2C_SDA"),
                "3": ("SCL", "I2C_SCL"),
            },
        ),
        _comp(
            "u3",
            "U3",
            name="CH340C",
            pins={"1": ("VCC", "3V3"), "2": ("TXD", "UART_BAD")},
        ),
        # SCL is mistakenly pulled up to 5V with a 47k resistor; SDA has no pull-up
        _comp("r_scl", "R5", value="47kΩ", pins={"1": ("1", "I2C_SCL"), "2": ("2", "5V")}),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R2_BUS"])
    ids = {f.rule_id for f in rep.findings}
    assert "R2_I2C_MISSING_PULLUP" in ids
    assert "R2_I2C_PULLUP_OUT_OF_RANGE" in ids
    assert "R2_I2C_PULLUP_DOMAIN_MISMATCH" in ids
    assert "R2_UART_TX_TO_TX" in ids


# ------------------------------------------------------------------
# R3: Power Tree (DCDC FB Math, LDO Dropout, Decoupling)
# ------------------------------------------------------------------


def test_r3_dcdc_fb_divider_math_and_ldo_dropout() -> None:
    nl = _netlist(
        # SY8089 Vref=0.6V, target 3V3, wrong Rtop=56k, Rbot=10k -> Vout = 0.6*(1+5.6) = 3.96V (+20%)
        _comp(
            "u_buck",
            "U1",
            name="SY8089AAAC",
            pins={"1": ("IN", "5V"), "2": ("LX", "SW"), "3": ("FB", "BUCK_FB"), "4": ("GND", "GND")},
        ),
        _comp("r_top", "R1", value="56kΩ", pins={"1": ("1", "3V3"), "2": ("2", "BUCK_FB")}),
        _comp("r_bot", "R2", value="10kΩ", pins={"1": ("1", "BUCK_FB"), "2": ("2", "GND")}),
        # AMS1117 fed by VBAT(3.7V) trying to output 3V3 -> 0.4V headroom < 1.1V dropout
        _comp(
            "u_ldo",
            "U2",
            name="AMS1117-3.3",
            pins={"1": ("IN", "VBAT"), "2": ("OUT", "3V3_AUX"), "3": ("GND", "GND")},
        ),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R3_POWER"])
    ids = {f.rule_id for f in rep.findings}
    assert "R3_DCDC_FB_DIVIDER_ERROR" in ids
    assert "R3_LDO_DROPOUT_INSUFFICIENT" in ids
    assert "R3_POWER_MISSING_DECOUPLING" in ids

    fb_finding = next(f for f in rep.findings if f.rule_id == "R3_DCDC_FB_DIVIDER_ERROR")
    assert fb_finding.evidence["vout_calculated"] == 3.96
    assert fb_finding.auto_fixable is True
    assert abs(fb_finding.evidence["recommended_vout"] - 3.3) / 3.3 < 0.05


# ------------------------------------------------------------------
# R4: Cross-Voltage-Domain Direct Connection (Manual Tradeoff Boundary)
# ------------------------------------------------------------------


def test_r4_detects_5v_to_3v3_direct_signal_conflict_and_blocks_autofix() -> None:
    nl = _netlist(
        _comp("u_mcu", "U1", name="STM32F103", pins={"1": ("VDD", "3V3"), "2": ("PA2", "SIG_DATA")}),
        _comp("u_5v", "U2", name="HC-SR04-DRV", pins={"1": ("VCC", "5V"), "2": ("ECHO", "SIG_DATA")}),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R4_VOLTAGE_DOMAIN"])
    assert len(rep.findings) == 1
    f = rep.findings[0]
    assert f.rule_id == "R4_CROSS_VOLTAGE_DOMAIN_DIRECT"
    assert f.auto_fixable is False
    assert f.blocked_reason != ""


# ------------------------------------------------------------------
# R5: JLCPCB BOM Extended -> Basic with Precision Protection Gate
# ------------------------------------------------------------------


def test_r5_bom_flags_generic_extended_and_protects_precision_resistor() -> None:
    nl = _netlist(
        # Generic 1% 0603 extended resistor -> auto-fixable
        _comp(
            "r_gen",
            "R1",
            value="10kΩ",
            lcsc="C999001",
            jlc_class="Extended Part",
            footprint="0603",
            tolerance="±1%",
            tempco="±100ppm/℃",
        ),
        # 0.1% 15ppm precision thin-film resistor -> MUST be protected, auto_fixable=False
        _comp(
            "r_prec",
            "R2",
            value="10kΩ",
            lcsc="C999002",
            jlc_class="Extended Part",
            footprint="0603",
            tolerance="±0.1%",
            tempco="±15ppm/℃",
            description="薄膜精密电阻",
        ),
        # Missing LCSC ID
        _comp("r_nolcsc", "R3", value="1kΩ", lcsc="", jlc_class="Unknown"),
    )
    rep = run_audit(build_ir_from_netlist(nl), enabled_groups=["R5_BOM_JLC"])
    by_rule = {f.rule_id: f for f in rep.findings}

    assert "R5_BOM_EXTENDED_TO_BASIC" in by_rule
    assert by_rule["R5_BOM_EXTENDED_TO_BASIC"].auto_fixable is True
    assert by_rule["R5_BOM_EXTENDED_TO_BASIC"].component_designators == ["R1"]

    assert "R5_BOM_PRECISION_PROTECTED" in by_rule
    assert by_rule["R5_BOM_PRECISION_PROTECTED"].auto_fixable is False
    assert by_rule["R5_BOM_PRECISION_PROTECTED"].component_designators == ["R2"]

    assert "R5_BOM_MISSING_LCSC" in by_rule
    assert by_rule["R5_BOM_MISSING_LCSC"].component_designators == ["R3"]


# ------------------------------------------------------------------
# R6: MCU Min-System & Locked-Constraint Guardrail
# ------------------------------------------------------------------


def test_r6_mcu_reset_boot_and_locked_guardrail() -> None:
    nl = _netlist(
        _comp(
            "u_esp",
            "U1",
            name="ESP32-S3-WROOM-1",
            pins={
                "1": ("3V3", "3V3"),
                "2": ("EN", "MCU_EN"),
                "3": ("IO0", "MCU_BOOT"),
                "4": ("GND", "GND"),
            },
        ),
        # Also include an extended resistor R10 that we will lock
        _comp(
            "r10",
            "R10",
            value="10kΩ",
            lcsc="C888010",
            jlc_class="Extended Part",
            footprint="0603",
        ),
    )
    ir = build_ir_from_netlist(nl, project_name="esp32_test")
    rep = run_audit(
        ir,
        enabled_groups=["R5_BOM_JLC", "R6_MCU"],
        locked_components=["R10"],
        locked_nets=["MCU_EN"],
    )

    r10_f = next(f for f in rep.findings if "R10" in f.component_designators)
    assert r10_f.locked is True
    assert r10_f.auto_fixable is False

    en_f = next(f for f in rep.findings if f.rule_id == "R6_MCU_RESET_MISSING_PULLUP")
    assert en_f.locked is True
    assert en_f.auto_fixable is False

    assert any(f.rule_id == "R6_MCU_BOOT_FLOATING" for f in rep.findings)
