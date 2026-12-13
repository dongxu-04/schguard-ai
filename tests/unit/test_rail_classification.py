"""One classifier decides whether a net is a rail, so the IR and the layout engine cannot disagree."""

from __future__ import annotations

from typing import Any

import pytest

from schguard.core import SchematicIR, build_ir_from_netlist
from schguard.core.ir import NetIR
from schguard.core.rules import run_audit
from schguard.core.units import classify_rail, infer_rail_voltage, is_signal_like_net
from schguard.eco.layout import classify_net_flag

NET_NAMES = [
    # rails named by voltage, with the forms a schematic actually uses
    "3V3", "+5V", "5V", "12V", "1V8", "3.3V", "3V3_AUX", "VDD_1V8", "USB_5V",
    # rails with a single-letter power domain
    "3V3A", "1V8A", "5VA", "3V3D", "PWR_3V3A",
    # negative rails
    "-5V", "-12V", "NET_-5V",
    # rails named by role, without a voltage
    "VDD", "VCC", "VDDA", "AVDD", "VBUS", "VBAT", "VSYS", "VIN", "VOUT", "VPP", "VGH", "VREG", "PWR", "PWR_IN",
    # grounds
    "GND", "AGND", "DGND", "PGND", "VSS", "GNDA", "EARTH", "EARTH_GND", "PWR_GND", "GND_A",
    # nets that only look like rails
    "PWR_IND", "PWR_GOOD", "PWR_LED", "PWR_SEQ", "VBUS_DET", "VBAT_SENSE", "3V3_EN", "3V3_SS", "5V_OK", "VDD_FLT",
    "VCC_SHDN", "5VIN", "SVDD",
    # signals and auto-generated names
    "I2C_SCL", "USB_CC1", "SPI_MOSI", "UART_TX", "NRST", "LED_DRIVE", "MCU_EN", "$1N12",
]


def _flag_kind(net_name: str, ir: SchematicIR | None = None) -> str:
    flag = classify_net_flag(net_name, ir)
    if flag is None:
        return "none"
    return "ground" if flag.endswith("Ground") else flag.lower()


def test_ir_and_layout_engine_agree_on_every_net() -> None:
    assert len(NET_NAMES) >= 24
    ir = SchematicIR(nets={name: NetIR.from_name(name) for name in NET_NAMES})
    for name in NET_NAMES:
        net = NetIR.from_name(name)
        if net.is_ground:
            expected = "ground"
        elif net.is_power:
            expected = "power"
        else:
            expected = "none"
        assert _flag_kind(name) == expected, name
        assert _flag_kind(name, ir) == expected, name


@pytest.mark.parametrize(
    ("name", "voltage", "domain"),
    [
        ("3V3A", 3.3, "3V3A"),
        ("1V8A", 1.8, "1V8A"),
        ("5VA", 5.0, "5VA"),
        ("3V3D", 3.3, "3V3D"),
        ("PWR_3V3A", 3.3, "3V3A"),
        ("3V3", 3.3, "3V3"),
        ("3V3_AUX", 3.3, "3V3"),
        ("3.3V", 3.3, "3.3V"),
    ],
)
def test_rails_with_a_power_domain_letter_carry_their_voltage(name: str, voltage: float, domain: str) -> None:
    rail = classify_rail(name)

    assert rail.is_power is True
    assert rail.voltage == pytest.approx(voltage)
    # Nets of the analog domain are told apart from the digital one they share a voltage with.
    assert rail.domain == domain
    assert infer_rail_voltage(name) == pytest.approx(voltage)


def test_a_letter_that_is_part_of_a_longer_word_is_not_a_domain() -> None:
    for name in ("3V3AUX", "5VIN", "12VIN", "5VV0"):
        assert classify_rail(name).voltage is None, name
    # `5VIN` is still a supply, by its name rather than by a voltage.
    assert classify_rail("5VIN").is_power is True
    assert classify_rail("5VIN").domain == "5VIN"


def test_negative_rails_keep_their_sign() -> None:
    for name in ("-5V", "NET_-5V", "-12V", "-5VA"):
        rail = classify_rail(name)
        assert rail.is_power is True, name
        assert rail.voltage is not None and rail.voltage < 0, name
    assert classify_rail("-5V").voltage == pytest.approx(-5.0)
    assert classify_rail("-5V").domain == "-5V"
    assert classify_rail("+5V").domain == "5V"
    assert classify_rail("-12V").domain == "-12V"
    assert classify_rail("+12V").domain == "12V"
    assert classify_rail("-5VA").voltage == pytest.approx(-5.0)
    assert classify_rail("-5VA").domain == "-5VA"
    # Explicit voltage in battery/USB rail name takes precedence over generic VBAT/VBUS defaults.
    assert classify_rail("VBAT_12V").voltage == pytest.approx(12.0)
    assert classify_rail("VBUS_20V").voltage == pytest.approx(20.0)
    assert classify_rail("VBAT").voltage == pytest.approx(3.7)
    assert classify_rail("VBUS").voltage == pytest.approx(5.0)
    # A hyphen between two words is a separator, not a sign.
    assert infer_rail_voltage("VDD-3V3") == pytest.approx(3.3)


def test_dual_supply_opamp_supply_check_and_preferred_positive_rail() -> None:
    from schguard.core import ComponentIR, PinConnection

    opamp_ok = ComponentIR(
        unique_id="u1",
        designator="U1",
        name="TL072CDR",
        mpn="TL072CDR",
        raw_props={"Voltage - Supply": "7V~36V"},
        pins={
            "4": PinConnection(number="4", name="VCC-", net="-6V"),
            "8": PinConnection(number="8", name="VCC+", net="+6V"),
        },
    )
    ir_ok = SchematicIR(
        components=[opamp_ok],
        nets={"-6V": NetIR.from_name("-6V"), "+6V": NetIR.from_name("+6V")},
    )
    # Total span is (+6V) - (-6V) = 12V, well within 7V~36V -> zero supply warnings.
    assert [f for f in run_audit(ir_ok).findings if f.rule_id == "R3_IC_SUPPLY_OUT_OF_RANGE"] == []
    # preferred_power_rail must pick the positive rail (+6V), never the negative rail (-6V).
    assert ir_ok.preferred_power_rail(opamp_ok) == ("+6V", pytest.approx(6.0))

    # Over-span (±20V -> 40V > 36V) must still trigger CRITICAL.
    opamp_over = opamp_ok.model_copy(
        update={
            "pins": {
                "4": PinConnection(number="4", name="VCC-", net="-20V"),
                "8": PinConnection(number="8", name="VCC+", net="+20V"),
            }
        }
    )
    ir_over = SchematicIR(
        components=[opamp_over],
        nets={"-20V": NetIR.from_name("-20V"), "+20V": NetIR.from_name("+20V")},
    )
    over_findings = [f for f in run_audit(ir_over).findings if f.rule_id == "R3_IC_SUPPLY_OUT_OF_RANGE"]
    assert len(over_findings) == 1
    assert over_findings[0].evidence["actual_v"] == pytest.approx(40.0)


@pytest.mark.parametrize("name", ["PWR_IND", "3V3_SS", "5V_OK", "VDD_FLT", "VCC_SHDN", "3V3_COMP", "5V_CTL", "VBUS_DET"])
def test_a_signal_token_disqualifies_a_rail_in_both_engines(name: str) -> None:
    assert is_signal_like_net(name) is True
    net = NetIR.from_name(name)
    assert net.is_power is False
    assert net.inferred_voltage is None
    assert classify_net_flag(name) is None


def test_rails_named_by_role_are_power_without_a_voltage() -> None:
    for name in ("VPP", "VGH", "VREG", "PWR", "PWR_IN", "SVDD"):
        assert NetIR.from_name(name).is_power is True, name
        assert infer_rail_voltage(name) is None, name
    # The IR used to leave these to the layout engine; both now treat them the same way.
    assert classify_net_flag("SVDD") == "Power"
    assert classify_net_flag("PWR_SEQ") is None


def _netlist(in_net: str, out_net: str) -> dict[str, Any]:
    pins = {"1": ("IN", in_net), "2": ("OUT", out_net), "3": ("GND", "GND")}
    return {
        "projectId": "p",
        "components": {
            "u1": {
                "props": {"Unique ID": "u1", "Designator": "U1", "DeviceName": "AMS1117-3.3", "Value": ""},
                "pinInfoMap": {num: {"number": num, "name": pin, "net": net} for num, (pin, net) in pins.items()},
            }
        },
    }


def _dropout_headroom(in_net: str, out_net: str) -> float | None:
    report = run_audit(build_ir_from_netlist(_netlist(in_net, out_net)))
    finding = next((f for f in report.findings if f.rule_id == "R3_LDO_DROPOUT_INSUFFICIENT"), None)
    return None if finding is None else finding.evidence["headroom"]


def test_ldo_headroom_is_measured_across_the_regulator_on_both_kinds_of_rail() -> None:
    # -12 V in and -5 V out leaves 7 V across the regulator, which is plenty for a 1.1 V dropout.
    assert _dropout_headroom("-12V", "-5V") is None
    # The other way round the regulator is reversed, and that has to be reported.
    assert _dropout_headroom("-5V", "-12V") == pytest.approx(-7.0)
    # Positive rails keep in minus out, so an output above the input is still reported.
    assert _dropout_headroom("3V3", "5V") == pytest.approx(-1.7)
