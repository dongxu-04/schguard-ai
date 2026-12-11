"""Unified Schematic Intermediate Representation (IR) and Audit Report models."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

from .units import (
    infer_rail_voltage,
    is_ground_net,
    is_signal_like_net,
    normalize_footprint,
    parse_capacitance_farads,
    parse_current_amps,
    parse_dielectric_rank,
    parse_power_watts,
    parse_resistance_ohms,
    parse_tempco_ppm,
    parse_tolerance_pct,
    parse_voltage_range,
    parse_voltage_volts,
)

_RES_DES_RE = re.compile(r"^R(?:\d+|_)")
_CAP_DES_RE = re.compile(r"^C(?:\d+|_)")
_IND_DES_RE = re.compile(r"^L(?:\d+|_)")
_LED_DES_RE = re.compile(r"^(?:LED|DS)(?:\d+|_|$)")
_CONN_DES_RE = re.compile(r"^(?:J|P|CN|CON|USB|TYPEC)(?:\d+|_)")
_DIODE_DES_RE = re.compile(r"^(?:D|TVS|ESD|ZD|CR)(?:\d+|_)")
_TRANSISTOR_DES_RE = re.compile(r"^(?:Q|M)(?:\d+|_)")
_IC_DES_RE = re.compile(r"^(?:U|IC|REG|MCU)(?:\d+|_)")
_NON_GENERIC_DES_RE = re.compile(r"^(?:RT|RV|RN|RY|RL|CLK|CP|LS|LCD|Y|X|SW|KEY|BT|BAT|F|FB)\d+")
_FUSE_CURRENT_LABEL_RE = re.compile(
    r"(?:保持电流(?:\([^)]*\))?|Ihold|Hold\s*Current|额定电流)\s*[:：=]?\s*([0-9]+(?:\.[0-9]+)?\s*(?:uA|μA|µA|mA|A))",
    re.IGNORECASE,
)
_GENERAL_CURRENT_LABEL_RE = re.compile(
    r"(?:触点电流|额定电流(?:\s*-\s*电源)?|连续负载电流|连续漏极电流(?:\([^)]*\))?|整流电流|输出电流|最大充电电流|Current\s*Rating|Contact\s*Current)\s*[:：=]?\s*([0-9]+(?:\.[0-9]+)?\s*(?:uA|μA|µA|mA|A))",
    re.IGNORECASE,
)


class Severity(str, Enum):
    """Severity levels for deterministic schematic engineering findings."""

    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class PinConnection(BaseModel):
    """Single pin of a component and the net it connects to."""

    number: str
    name: str = ""
    net: str = ""


class ComponentIR(BaseModel):
    """Normalized schematic component fused from JLCEDA netlist and .esch2 source."""

    unique_id: str
    primitive_id: str = ""
    designator: str
    name: str = ""
    value: str = ""
    lcsc_id: str = ""
    mpn: str = ""
    manufacturer: str = ""
    footprint: str = ""
    jlc_part_class: str = "Unknown"
    tolerance: str = ""
    tempco: str = ""
    power: str = ""
    max_voltage: str = ""
    description: str = ""
    datasheet_url: str = ""
    add_into_bom: bool = True
    x: float | None = None
    y: float | None = None
    rotation: float = 0.0
    bbox: tuple[float, float, float, float] | None = None
    page_name: str = "P1"
    pins: dict[str, PinConnection] = Field(default_factory=dict)
    raw_props: dict[str, Any] = Field(default_factory=dict)

    @property
    def normalized_footprint(self) -> str:
        return normalize_footprint(self.footprint)

    @property
    def is_basic_part(self) -> bool:
        return self.jlc_part_class.strip().lower() in {"basic part", "basic", "standard", "基础库"}

    @property
    def is_extended_part(self) -> bool:
        return self.jlc_part_class.strip().lower() in {"extended part", "extended", "extend", "扩展库"}

    @property
    def is_two_pin(self) -> bool:
        """Return True if the component is a standard 2-pin device (or pins unknown in offline mode)."""
        return len(self.pins) in {0, 2}

    @property
    def tolerance_pct(self) -> float | None:
        return parse_tolerance_pct(self.tolerance) or parse_tolerance_pct(self.description)

    @property
    def tempco_ppm(self) -> float | None:
        return parse_tempco_ppm(self.tempco) or parse_tempco_ppm(self.description)

    @property
    def voltage_rating_v(self) -> float | None:
        """Rated voltage for capacitors/resistors from LCSC attributes or description."""
        for key in ("Voltage Rated", "Voltage-Supply(Max)", "Overload Voltage (Max)", "Voltage Rating"):
            v = parse_voltage_volts(self.raw_props.get(key))
            if v is not None:
                return v
        return parse_voltage_volts(self.max_voltage) or parse_voltage_volts(self.description)

    @property
    def power_rating_w(self) -> float | None:
        """Rated power dissipation in Watts for resistors/passives."""
        return (
            parse_power_watts(self.power)
            or parse_power_watts(self.raw_props.get("Power(Watts)"))
            or parse_power_watts(self.description)
        )

    @property
    def current_rating_a(self) -> float | None:
        """Rated continuous/contact/hold current in Amperes from LCSC properties or description."""
        for key in (
            "Hold Current",
            "Current - Hold",
            "Contact Current",
            "Current Rating",
            "Current - Rating",
            "Continuous Current",
            "Current - Output",
            "Current - Max",
        ):
            val = parse_current_amps(self.raw_props.get(key))
            if val is not None:
                return val

        desc = str(self.description or "")
        des_upper = self.designator.strip().upper()
        is_fuse = (des_upper.startswith("F") and not des_upper.startswith("FB")) or any(
            k in desc.lower() for k in ("保险丝", "fuse", "ihold", "保持电流")
        )
        if is_fuse:
            m_fuse = _FUSE_CURRENT_LABEL_RE.search(desc)
            if m_fuse:
                return parse_current_amps(m_fuse.group(1))
        m_gen = _GENERAL_CURRENT_LABEL_RE.search(desc)
        if m_gen:
            return parse_current_amps(m_gen.group(1))
        return parse_current_amps(desc)

    @property
    def dielectric_rank(self) -> tuple[str, int] | None:
        """Capacitor dielectric code & grade rank (e.g., ('X7R', 3))."""
        for key in ("Temperature Coefficient", "Dielectric", "Material"):
            res = parse_dielectric_rank(self.raw_props.get(key))
            if res is not None:
                return res
        return parse_dielectric_rank(self.tempco) or parse_dielectric_rank(self.description)

    @property
    def supply_range_v(self) -> tuple[float, float] | None:
        """L1 embedded LCSC IC operating supply range (vmin, vmax) from 'Voltage - Supply'."""
        raw = self.raw_props.get("Voltage - Supply") or self.raw_props.get("Supply Voltage")
        return parse_voltage_range(raw)

    @property
    def max_supply_v(self) -> float | None:
        """Single max supply voltage when LCSC specifies e.g. 'Voltage - Supply': '15V'."""
        rng = self.supply_range_v
        if rng is not None:
            return rng[1]
        raw = self.raw_props.get("Voltage - Supply") or self.raw_props.get("Supply Voltage")
        return parse_voltage_volts(raw)

    @property
    def dropout_v(self) -> float | None:
        """L1 embedded LCSC LDO dropout voltage from 'Voltage Dropout' (e.g. '1.1V@(800mA)')."""
        raw = self.raw_props.get("Voltage Dropout") or self.raw_props.get("Dropout Voltage")
        return parse_voltage_volts(raw)

    @property
    def output_voltage_v(self) -> float | None:
        """L1 embedded LCSC fixed regulator output voltage from 'Output Voltage'."""
        raw = self.raw_props.get("Output Voltage")
        if not raw or str(raw).strip() in {"-", "可调", "Adjustable"}:
            return None
        return parse_voltage_volts(raw)

    @property
    def resistance_ohms(self) -> float | None:
        if self.category != "resistor":
            return None
        return parse_resistance_ohms(self.value) or parse_resistance_ohms(self.description)

    @property
    def capacitance_farads(self) -> float | None:
        if self.category != "capacitor":
            return None
        return parse_capacitance_farads(self.value) or parse_capacitance_farads(self.description)

    @property
    def category(
        self,
    ) -> Literal["resistor", "capacitor", "inductor", "ic", "connector", "diode", "led", "transistor", "other"]:
        des = self.designator.strip().upper()
        desc_all = f"{self.name} {self.mpn} {self.description} {self.footprint}".lower()
        # Reject specialty prefixes (thermistors RT, varistors RV, arrays RN, relays RL/RY, crystals Y/CLK, buzzers LS)
        if _NON_GENERIC_DES_RE.match(des):
            return "other"
        # Detect passive/mechanical connectors & pads BEFORE generic `U` designator fallback
        # (many user libraries place USB Type-C / FPC / test-points with `U` or bare letter designators)
        _active_usb_ic_hints = ("ch340", "cp210", "ft232", "ch224", "fusb", "tusb", "usblc", "tps", "uart", "bridge", "hub")
        if (
            any(
                k in desc_all
                for k in (
                    "type-c",
                    "type_c",
                    "usb-c",
                    "usb_c",
                    "usb receptacle",
                    "usb connector",
                    "fpc-",
                    "pin header",
                    "连接器",
                    "插座",
                    "母座",
                )
            )
            and not any(ic_k in desc_all for ic_k in _active_usb_ic_hints)
        ):
            return "connector"
        if any(k in desc_all for k in ("test-point", "test_point", "testpoint", "fiducial", "mounting hole", "buzzer", "蜂鸣器")):
            return "other"
        if _RES_DES_RE.match(des):
            return "resistor"
        if _CAP_DES_RE.match(des):
            return "capacitor"
        if _LED_DES_RE.match(des):
            return "led"
        if _IND_DES_RE.match(des):
            return "inductor"
        if _CONN_DES_RE.match(des):
            return "connector"
        if _DIODE_DES_RE.match(des):
            return "diode"
        if _TRANSISTOR_DES_RE.match(des):
            return "transistor"
        if _IC_DES_RE.match(des):
            return "ic"
        if "排阻" in desc_all or "resistor array" in desc_all or "热敏" in desc_all or "压敏" in desc_all:
            return "other"
        if "电阻" in desc_all or "resistor" in desc_all:
            return "resistor"
        if "电容" in desc_all or "capacitor" in desc_all:
            return "capacitor"
        if "type-c" in desc_all or ("usb" in desc_all and "连接器" in desc_all):
            return "connector"
        return "other"

    def pin_nets(self) -> set[str]:
        return {p.net for p in self.pins.values() if p.net}

    def find_pins_matching(self, *keywords: str) -> list[PinConnection]:
        """Return pins whose name matches any keyword (case-insensitive substring)."""
        out: list[PinConnection] = []
        kws = [k.upper() for k in keywords]
        for pin in self.pins.values():
            pname = pin.name.upper()
            if any(k in pname for k in kws):
                out.append(pin)
        return out


class NetPinRef(BaseModel):
    """Reference from a net back to a specific component pin."""

    designator: str
    unique_id: str
    pin_number: str
    pin_name: str = ""


class NetIR(BaseModel):
    """Electrical net with all attached pins and inferred voltage domain."""

    name: str
    pins: list[NetPinRef] = Field(default_factory=list)
    inferred_voltage: float | None = None
    is_ground: bool = False
    is_power: bool = False

    @classmethod
    def from_name(cls, name: str, pins: list[NetPinRef] | None = None) -> NetIR:
        gnd = is_ground_net(name)
        sig = is_signal_like_net(name)
        v = infer_rail_voltage(name)
        pwr = (not gnd) and (not sig) and (
            v is not None
            or any(
                k in name.upper()
                for k in ("VCC", "VDD", "VBUS", "VIN", "VOUT", "VBAT", "VSYS", "PVDD", "AVDD")
            )
        )
        return cls(
            name=name,
            pins=pins or [],
            inferred_voltage=v,
            is_ground=gnd,
            is_power=pwr,
        )


class SchematicIR(BaseModel):
    """Complete deterministic hardware topology graph for a schematic project."""

    project_id: str = ""
    project_name: str = ""
    schematic_name: str = "Schematic1"
    page_name: str = "P1"
    components: list[ComponentIR] = Field(default_factory=list)
    nets: dict[str, NetIR] = Field(default_factory=dict)

    def component_by_designator(self, designator: str) -> ComponentIR | None:
        target = designator.strip().upper()
        for c in self.components:
            if c.designator.strip().upper() == target:
                return c
        return None

    def components_on_net(self, net_name: str) -> list[ComponentIR]:
        net = self.nets.get(net_name)
        if not net:
            return []
        seen: set[str] = set()
        result: list[ComponentIR] = []
        for pref in net.pins:
            if pref.designator not in seen:
                comp = self.component_by_designator(pref.designator)
                if comp is not None:
                    seen.add(pref.designator)
                    result.append(comp)
        return result

    def other_net_of_two_pin(self, comp: ComponentIR, known_net: str) -> str | None:
        """For a 2-pin passive (R/C/L), return the net connected to its opposite pin."""
        if len(comp.pins) != 2:
            return None
        nets = [p.net for p in comp.pins.values() if p.net]
        for n in nets:
            if n != known_net:
                return n
        return None

    def preferred_ground_net(self) -> str:
        """Return the schematic's actual primary ground net name (e.g. 'GND', 'DGND')."""
        gnd_nets = [n for n in self.nets.values() if n.is_ground]
        if not gnd_nets:
            return "GND"
        for exact in ("GND", "DGND", "PGND", "AGND", "VSS"):
            for n in gnd_nets:
                if n.name.upper() == exact:
                    return n.name
        gnd_nets.sort(key=lambda n: len(n.pins), reverse=True)
        return gnd_nets[0].name

    def preferred_power_rail(
        self,
        comp: ComponentIR | None = None,
        fallback_voltage: float = 3.3,
    ) -> tuple[str, float | None]:
        """Resolve an actual positive supply rail name in this schematic (never blind hardcoding)."""
        if comp is not None:
            power_pin_kws = ("VCC", "VDD", "VIN", "VSYS", "PVDD", "AVDD", "DVDD", "IOVDD", "3V3", "5V")
            comp_rails: list[tuple[float, str]] = []
            for pin in comp.pins.values():
                if not pin.net:
                    continue
                net = self.nets.get(pin.net)
                if not net or net.is_ground or not net.is_power:
                    continue
                pname = pin.name.upper()
                if any(k in pname for k in power_pin_kws) or pname in {"IN", "V+", "PWR"}:
                    comp_rails.append((net.inferred_voltage or fallback_voltage, net.name))
            if comp_rails:
                comp_rails.sort(key=lambda x: x[0])
                return comp_rails[0][1], comp_rails[0][0]

        # Fallback: closest real power net in schematic to fallback_voltage
        board_rails = [
            (abs((n.inferred_voltage or fallback_voltage) - fallback_voltage), n.name, n.inferred_voltage)
            for n in self.nets.values()
            if n.is_power and not n.is_ground and n.inferred_voltage is not None and n.inferred_voltage > 0
        ]
        if board_rails:
            board_rails.sort(key=lambda x: x[0])
            return board_rails[0][1], board_rails[0][2]
        return ("5V", 5.0) if fallback_voltage >= 4.5 else ("3V3", 3.3)

    def component_supply_voltage(self, comp: ComponentIR) -> float | None:
        """Infer an IC's supply voltage from its VCC/VDD/VIN/3V3/5V power pins."""
        power_pin_kws = ("VCC", "VDD", "VIN", "VSYS", "PVDD", "AVDD", "DVDD", "IOVDD", "3V3", "5V")
        voltages: list[float] = []
        for pin in comp.pins.values():
            if not pin.net:
                continue
            pname = pin.name.upper()
            net = self.nets.get(pin.net)
            if not net or net.is_ground or not net.is_power:
                continue
            if net.inferred_voltage is not None and (
                any(k in pname for k in power_pin_kws) or pname in {"IN", "V+", "PWR"}
            ):
                voltages.append(net.inferred_voltage)
        if voltages:
            return max(voltages)
        for pin in comp.pins.values():
            net = self.nets.get(pin.net)
            if net and net.is_power and net.inferred_voltage is not None:
                voltages.append(net.inferred_voltage)
        return max(voltages) if voltages else None


class EcoActionHint(BaseModel):
    """Structured machine-actionable ECO suggestion attached to a Finding."""

    action_type: Literal[
        "add_pull_resistor",
        "replace_component",
        "update_resistor_value",
        "add_decoupling_cap",
        "add_reset_rc",
        "swap_net_labels",
        "manual_tradeoff",
    ]
    target_designator: str = ""
    target_net: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class Finding(BaseModel):
    """Single engineering defect or optimization item detected by the rule engine."""

    rule_id: str
    rule_group: Literal["R1_USBC", "R2_BUS", "R3_POWER", "R4_VOLTAGE_DOMAIN", "R5_BOM_JLC", "R6_MCU"]
    severity: Severity
    title: str
    description: str
    component_designators: list[str] = Field(default_factory=list)
    net_names: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    auto_fixable: bool = False
    blocked_reason: str = ""
    locked: bool = False
    suggested_actions: list[EcoActionHint] = Field(default_factory=list)


class AuditReport(BaseModel):
    """Complete deterministic audit result over a SchematicIR."""

    project_id: str = ""
    project_name: str = ""
    board_name: str = ""
    schematic_name: str = "Schematic1"
    page_name: str = "P1"
    pages_scanned: list[str] = Field(default_factory=list)
    other_schematics_in_project: list[str] = Field(default_factory=list)
    l1_metadata_loaded: bool = False
    coverage_notes: list[str] = Field(default_factory=list)
    component_count: int = 0
    net_count: int = 0
    locked_components: list[str] = Field(default_factory=list)
    locked_nets: list[str] = Field(default_factory=list)
    drc_errors: int = 0
    drc_warnings: int = 0
    drc_summary: dict[str, Any] = Field(default_factory=dict)
    overlap_count: int = 0
    findings: list[Finding] = Field(default_factory=list)

    @property
    def critical_or_error_count(self) -> int:
        return sum(1 for f in self.findings if f.severity in {Severity.CRITICAL, Severity.ERROR})

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == Severity.WARNING)

    @property
    def auto_fixable_count(self) -> int:
        return sum(1 for f in self.findings if f.auto_fixable and not f.locked)
