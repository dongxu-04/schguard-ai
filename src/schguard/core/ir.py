"""Unified Schematic Intermediate Representation (IR) and Audit Report models."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

from .units import (
    infer_rail_voltage,
    is_ground_net,
    normalize_footprint,
    parse_capacitance_farads,
    parse_resistance_ohms,
    parse_tempco_ppm,
    parse_tolerance_pct,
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
    def tolerance_pct(self) -> float | None:
        return parse_tolerance_pct(self.tolerance) or parse_tolerance_pct(self.description)

    @property
    def tempco_ppm(self) -> float | None:
        return parse_tempco_ppm(self.tempco) or parse_tempco_ppm(self.description)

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
        desc_all = f"{self.name} {self.mpn} {self.description}".lower()
        if des.startswith("RN") or (des.startswith("R") and not des.startswith("REG")):
            return "resistor"
        if des.startswith("C") and not des.startswith(("CN", "CON")):
            return "capacitor"
        if des.startswith("LED"):
            return "led"
        if des.startswith("L") and not des.startswith("LED"):
            return "inductor"
        if des.startswith(("J", "P", "CN", "CON", "USB", "TYPEC")):
            return "connector"
        if des.startswith(("D", "TVS", "ESD", "ZD")):
            return "diode"
        if des.startswith(("Q", "M")):
            return "transistor"
        if des.startswith(("U", "IC", "REG", "MCU")):
            return "ic"
        if "电阻" in desc_all or "resistor" in desc_all:
            return "resistor"
        if "电容" in desc_all or "capacitor" in desc_all:
            return "capacitor"
        if "type-c" in desc_all or "usb" in desc_all and "连接器" in desc_all:
            return "connector"
        return "other"

    def pin_nets(self) -> set[str]:
        return {p.net for p in self.pins.values() if p.net}

    def find_pins_matching(self, *keywords: str) -> list[PinConnection]:
        """Return pins whose name or number matches any keyword (case-insensitive substring)."""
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
        v = infer_rail_voltage(name)
        pwr = (not gnd) and (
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
        nets = [p.net for p in comp.pins.values() if p.net]
        for n in nets:
            if n != known_net:
                return n
        return None

    def component_supply_voltage(self, comp: ComponentIR) -> float | None:
        """Infer an IC's supply voltage from its VCC/VDD/VIN/3V3/5V power pins."""
        power_pin_kws = ("VCC", "VDD", "VIN", "VSYS", "PVDD", "AVDD", "DVDD", "IOVDD", "3V3", "5V")
        voltages: list[float] = []
        for pin in comp.pins.values():
            if not pin.net:
                continue
            pname = pin.name.upper()
            net = self.nets.get(pin.net)
            if not net or net.is_ground:
                continue
            if net.inferred_voltage is not None and (
                any(k in pname for k in power_pin_kws) or pname in {"IN", "V+", "PWR"}
            ):
                voltages.append(net.inferred_voltage)
        if voltages:
            return max(voltages)
        # Fallback: inspect any power rail attached to the IC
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
    schematic_name: str = "Schematic1"
    page_name: str = "P1"
    component_count: int = 0
    net_count: int = 0
    locked_components: list[str] = Field(default_factory=list)
    locked_nets: list[str] = Field(default_factory=list)
    drc_errors: int = 0
    drc_warnings: int = 0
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
