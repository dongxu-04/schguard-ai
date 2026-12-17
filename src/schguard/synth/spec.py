"""Declarative coordinate-free schematic synthesis DSL and verification report schemas."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from schguard.core.ir import AuditReport
from schguard.core.knowledge import ChipSpecCard


class BlockKind(StrEnum):
    """Supported deterministic functional circuit block archetypes."""

    USBC_POWER_IN = "usbc_power_in"
    LDO_REGULATOR = "ldo_regulator"
    BUCK_REGULATOR = "buck_regulator"
    MCU_CORE = "mcu_core"
    USB_UART_BRIDGE = "usb_uart_bridge"
    I2C_PERIPHERAL = "i2c_peripheral"
    GENERIC_IC_MODULE = "generic_ic_module"
    HEADER_IO = "header_io"
    LIION_CHARGER = "liion_charger"
    MOSFET_DRIVER = "mosfet_driver"
    BUTTON_BANK = "button_bank"
    CUSTOM_SUBCIRCUIT = "custom_subcircuit"


DEFAULT_BLOCK_TITLES_ZH: dict[BlockKind, str] = {
    BlockKind.USBC_POWER_IN: "USB Type-C 供电输入",
    BlockKind.LDO_REGULATOR: "LDO 线性稳压",
    BlockKind.BUCK_REGULATOR: "Buck 降压稳压",
    BlockKind.MCU_CORE: "MCU 主控核心",
    BlockKind.USB_UART_BRIDGE: "USB 转串口",
    BlockKind.I2C_PERIPHERAL: "I2C 外设模块",
    BlockKind.GENERIC_IC_MODULE: "通用 IC 模块",
    BlockKind.HEADER_IO: "排针接口",
    BlockKind.LIION_CHARGER: "锂电池充电",
    BlockKind.MOSFET_DRIVER: "MOSFET 驱动",
    BlockKind.BUTTON_BANK: "按键模块",
    BlockKind.CUSTOM_SUBCIRCUIT: "自定义子电路",
}


class PassiveAttachmentSpec(BaseModel):
    """Declarative local passive sub-element attached to a functional block (no coordinates)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "pull_up",
        "pull_down",
        "decoupling_cap",
        "series_resistor",
        "led_indicator",
        "crystal",
    ]
    net_a: str
    net_b: str = "GND"
    ground_net: str = ""
    ohms: float | None = None
    farads: float | None = None
    lcsc_id: str = ""
    footprint: str = "0603"
    designator: str = ""
    label: str = ""
    # LED indicator parameters (led_indicator)
    led_color: str = "red"
    forward_v: float | None = None
    current_ma: float | None = None
    active_low: bool = False
    # Crystal parameters (crystal)
    frequency_hz: float = 12_000_000.0
    load_pf: float | None = None

    @model_validator(mode="after")
    def _validate_kind(self) -> PassiveAttachmentSpec:
        if self.kind == "series_resistor" and self.ohms is None:
            raise ValueError("series_resistor requires `ohms`")
        if self.kind == "crystal" and self.net_a.strip().upper() == self.net_b.strip().upper():
            raise ValueError("crystal requires two distinct oscillator nets in net_a/net_b")
        return self


class FunctionalBlockSpec(BaseModel):
    """Coordinate-free specification of one functional circuit block.

    LLMs emit this schema; absolute `(x, y)` coordinates and wire polylines are strictly forbidden
    and synthesized deterministically by `synth.placer` and `synth.router`.
    """

    model_config = ConfigDict(extra="forbid")

    block_id: str
    title: str
    # Optional Chinese module label shown inside the zone frame; defaults per BlockKind.
    title_zh: str = ""
    kind: BlockKind
    # Optional grouping hint for page packing; final page names are content-summary Chinese titles.
    page_hint: str = ""
    primary_lcsc: str = ""
    part_query: str = ""
    designator_hint: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    pin_bindings: dict[str, str] = Field(default_factory=dict)
    extra_passives: list[PassiveAttachmentSpec] = Field(default_factory=list)
    no_connect: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_block_id(self) -> FunctionalBlockSpec:
        self.block_id = self.block_id.strip()
        if not self.block_id:
            raise ValueError("FunctionalBlockSpec.block_id must be non-empty")
        self.title_zh = self.title_zh.strip()
        if not self.title.strip():
            self.title = self.block_id
        return self

    @property
    def display_title(self) -> str:
        """Chinese main title for the module frame (falls back to the block title)."""
        return self.title_zh or DEFAULT_BLOCK_TITLES_ZH.get(self.kind, self.title)

    @property
    def display_subtitle(self) -> str:
        """Optional secondary title shown under the Chinese main title."""
        title = self.title.strip()
        if not title or title == self.display_title.strip():
            return ""
        return title


class BoardSynthesisSpec(BaseModel):
    """Top-level coordinate-free schematic synthesis specification."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = "schguard_board"
    description: str = ""
    sheet_size: Literal["A4", "A3"] = "A4"
    multi_page_strategy: Literal["auto", "single_page", "per_domain"] = "auto"
    power_rails: dict[str, float] = Field(default_factory=dict)
    ground_net: str = "GND"
    prefer_basic_parts: bool = True
    draw_zone_frames: bool = True
    blocks: list[FunctionalBlockSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_blocks(self) -> BoardSynthesisSpec:
        if not self.blocks:
            raise ValueError("BoardSynthesisSpec.blocks must contain at least one functional block")
        seen: set[str] = set()
        for blk in self.blocks:
            key = blk.block_id.upper()
            if key in seen:
                raise ValueError(f"Duplicate block_id in BoardSynthesisSpec: {blk.block_id!r}")
            seen.add(key)
        self.project_name = self.project_name.strip() or "schguard_board"
        self.ground_net = self.ground_net.strip() or "GND"
        return self


class PlacedComponentRecord(BaseModel):
    """Auditable record of a component placed and grid-aligned during synthesis."""

    designator: str
    primitive_id: str = ""
    lcsc_id: str = ""
    mpn: str = ""
    name: str = ""
    display_value: str = ""
    role: str = ""
    block_id: str = ""
    page_name: str = "P1"
    is_basic_part: bool = False
    category: str = ""
    x: float = 0.0
    y: float = 0.0
    rotation: int = 0
    grid_shift_dx: float = 0.0
    grid_shift_dy: float = 0.0
    pins_aligned_to_grid: bool = True
    bbox: tuple[float, float, float, float] | None = None
    # Complete physical pin inventory: pin_number -> pin_name (for fail-closed Gate 3 audit).
    pins: dict[str, str] = Field(default_factory=dict)
    # Internally shorted pin groups (e.g. 4-pin tactile switch poles [["1","2"],["3","4"]]).
    pin_groups: list[list[str]] = Field(default_factory=list)


class IntendedPinBinding(BaseModel):
    """Single expected `(designator, pin_number) -> net_name` electrical connection."""

    designator: str
    pin_number: str
    pin_name: str = ""
    expected_net: str
    block_id: str = ""


class IntendedCircuitGraph(BaseModel):
    """Deterministic electrical truth table generated by the compiler for Gate 3 isomorphism check."""

    components: list[PlacedComponentRecord] = Field(default_factory=list)
    bindings: list[IntendedPinBinding] = Field(default_factory=list)
    # Pins explicitly declared as intentionally unconnected (must have no realized net).
    no_connect_bindings: list[IntendedPinBinding] = Field(default_factory=list)
    # Pins whose connection is realized by a direct physical wire segment between component pins.
    direct_wire_pins: list[tuple[str, str]] = Field(default_factory=list)

    def register_component(self, rec: PlacedComponentRecord) -> None:
        self.components.append(rec)

    def component(self, designator: str) -> PlacedComponentRecord | None:
        key = designator.strip().upper()
        return next((c for c in self.components if c.designator.strip().upper() == key), None)

    def has_binding(self, designator: str, pin_number: str) -> bool:
        d = designator.strip().upper()
        p = str(pin_number).strip().upper()
        return any(
            b.designator.strip().upper() == d and str(b.pin_number).strip().upper() == p
            for b in self.bindings
        ) or any(
            b.designator.strip().upper() == d and str(b.pin_number).strip().upper() == p
            for b in self.no_connect_bindings
        )

    def expect_pin(
        self,
        *,
        designator: str,
        pin_number: str,
        expected_net: str,
        pin_name: str = "",
        block_id: str = "",
    ) -> None:
        net = expected_net.strip()
        if not net:
            return
        self.bindings.append(
            IntendedPinBinding(
                designator=designator.strip(),
                pin_number=str(pin_number).strip(),
                pin_name=pin_name.strip(),
                expected_net=net,
                block_id=block_id,
            )
        )

    def expect_no_connect(
        self,
        *,
        designator: str,
        pin_number: str,
        pin_name: str = "",
        block_id: str = "",
    ) -> None:
        self.no_connect_bindings.append(
            IntendedPinBinding(
                designator=designator.strip(),
                pin_number=str(pin_number).strip(),
                pin_name=pin_name.strip(),
                expected_net="",
                block_id=block_id,
            )
        )

    def mark_direct_wire(self, designator: str, pin_number: str) -> None:
        key = (designator.strip(), str(pin_number).strip())
        if key not in self.direct_wire_pins:
            self.direct_wire_pins.append(key)


class SynthesisGateResult(BaseModel):
    """Outcome of one of the 5 deterministic synthesis verification gates."""

    gate_id: str
    name: str
    passed: bool
    detail: str


class RefusalReason(BaseModel):
    """Structured offline preflight refusal with actionable alternatives."""

    code: str
    detail: str
    alternatives: list[str] = Field(default_factory=list)


class ComponentSelectionSummary(BaseModel):
    """Canonical per-block primary component selection derived from a normalized spec."""

    block_id: str = ""
    kind: str = ""
    primary_lcsc: str = ""
    part_query: str = ""
    mpn: str = ""
    key_params: dict[str, Any] = Field(default_factory=dict)


class PreflightReport(BaseModel):
    """Offline (zero-EDA) preflight feasibility and auto-completion result."""

    feasible: bool
    refusal_reasons: list[RefusalReason] = Field(default_factory=list)
    auto_completions: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    normalized_spec: BoardSynthesisSpec | None = None
    selection_summary: list[ComponentSelectionSummary] = Field(default_factory=list)


class BoardSynthesisReport(BaseModel):
    """Complete auditable output of a closed-loop schematic synthesis run."""

    project_name: str
    project_dir: str = ""
    mode: Literal["from_scratch", "attach_incremental"] = "from_scratch"
    status: Literal["COMMITTED", "ROLLED_BACK", "FAILED", "REFUSED"]
    pages_used: list[str] = Field(default_factory=list)
    placed_components: list[PlacedComponentRecord] = Field(default_factory=list)
    learned_specs: list[ChipSpecCard] = Field(default_factory=list)
    gates: list[SynthesisGateResult] = Field(default_factory=list)
    drc_errors: int = 0
    offgrid_warnings: int = 0
    overlaps: int = 0
    topology_missing_bindings: int = 0
    topology_mismatched_bindings: int = 0
    unconnected_mandatory_pins: int = 0
    direct_wire_ratio: float = 0.0
    preview_markdown_path: str = ""
    preflight_refusal_reasons: list[RefusalReason] = Field(default_factory=list)
    auto_completions: list[str] = Field(default_factory=list)
    format_errors: int = 0
    audit_critical_or_error_count: int = 0
    audit_report: AuditReport | None = None
    auto_eco_applied: bool = False
    basic_passive_count: int = 0
    extended_passive_count: int = 0
    basic_passive_ratio: float = 1.0
    png_paths: dict[str, str] = Field(default_factory=dict)
    baseline_digest: str = ""
    final_digest: str = ""
    rollback_reason: str = ""
    notes: list[str] = Field(default_factory=list)
    spec_used: BoardSynthesisSpec | None = None
