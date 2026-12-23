"""Deterministic functional circuit block synthesizers for all BlockKind archetypes."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from schguard.agent.datasheet import ChipApplicationCard
from schguard.core.units import classify_rail, format_ohms, normalize_footprint
from schguard.eco.bom_matcher import VERIFIED_BASIC_RESISTORS
from schguard.eco.layout import MAJOR_GRID, Rect, classify_net_flag, signal_stub_length, snap_grid
from schguard.eda import EdaClient, EdaCliError, PinGeometry, SessionHandle

from .page_titles import display_width
from .placer import (
    AllocatedZone,
    DesignatorAllocator,
    ZoneShelfPacker,
    pins_bounding_box,
    place_component_grid_aligned,
)
from .preflight import MCU_SAFE_GPIO_POOL, resolve_mcu_family
from .resolver import (
    DEFAULT_BUCK_INDUCTOR_LCSC,
    DEFAULT_HIGH_VIN_BUCK_LCSC,
    CatalogResolver,
    solve_synthesis_divider,
)
from .router import (
    estimate_ic_side_reaches,
    place_and_wire_cap_bank,
    place_and_wire_crystal_sandwich,
    place_and_wire_divider_ladder,
    place_and_wire_freewheel_diode,
    place_and_wire_horizontal_series,
    place_and_wire_led_chain,
    place_and_wire_reset_rc,
    place_and_wire_tactile_button,
    place_and_wire_vertical_cap,
    place_and_wire_vertical_resistor,
    route_ic_pins_zero_crossing,
)
from .spec import (
    BlockKind,
    BoardSynthesisSpec,
    FunctionalBlockSpec,
    IntendedCircuitGraph,
    PassiveAttachmentSpec,
    PlacedComponentRecord,
)

_GND_PIN_EXACT = {"GND", "PGND", "AGND", "DGND", "SGND", "VSS", "VSSA", "AVSS", "EP", "PAD", "SHIELD", "SHELL", "EH", "GND1", "GND2", "GND3"}
_PWR_IN_PIN_EXACT = {"VIN", "IN", "VI", "PVIN", "VCC", "VDD", "VBUS", "VSYS", "3V3", "3.3V", "5V", "VDD3P3", "VDD3P3_RTC", "VDD3P3_CPU", "VDDA", "VBAT", "AVDD", "AVCC", "VDDIO", "VDD_IO", "V3"}
_PWR_OUT_PIN_EXACT = {"VOUT", "OUT", "VO", "OUTPUT"}
_FB_PIN_EXACT = {"FB", "VFB", "VSENSE", "ADJ", "FEEDBACK"}
_SW_PIN_EXACT = {"SW", "LX", "PH", "SWITCH"}
_BST_PIN_EXACT = {"BST", "BOOT", "BS", "CB", "CBOOT"}
_EN_PIN_EXACT = {"EN", "ENABLE", "SHDN", "RUN", "CHIP_PU", "CHIP_EN", "NRST", "NRESET", "RESET", "RST"}
_SCL_PIN_EXACT = {"SCL", "I2C_SCL", "SCK"}
_SDA_PIN_EXACT = {"SDA", "I2C_SDA"}
_TX_PIN_EXACT = {"TX", "TXD", "TXD0", "U0TXD", "UART_TX"}
_RX_PIN_EXACT = {"RX", "RXD", "RXD0", "U0RXD", "UART_RX"}
_USB_DP_EXACT = {"DP", "D+", "DP1", "DP2", "UD+", "USB_DP", "USB_D+"}
_USB_DM_EXACT = {"DM", "D-", "DN", "DN1", "DN2", "UD-", "USB_DM", "USB_D-"}


@dataclass
class SynthesisContext:
    """Shared mutable state across functional blocks during a single board compilation."""

    eda: EdaClient
    handle: SessionHandle
    spec: BoardSynthesisSpec
    resolver: CatalogResolver
    packer: ZoneShelfPacker
    des_alloc: DesignatorAllocator
    graph: IntendedCircuitGraph
    create_page_fn: Any = None
    pulled_i2c_nets: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    zone_frames: list[dict[str, Any]] = field(default_factory=list)
    block_geometry_boxes: dict[str, list[Rect]] = field(default_factory=dict)

    def record_geometry(self, block_id: str, rect: Rect) -> None:
        """Record one drawn primitive envelope (wire/label/NetFlag) for zone-frame planning."""
        self.block_geometry_boxes.setdefault(block_id, []).append(rect)

    def rail_voltage(self, rail_name: str, default: float = 5.0) -> float:
        if rail_name in self.spec.power_rails:
            return float(self.spec.power_rails[rail_name])
        for k, v in self.spec.power_rails.items():
            if k.upper() == rail_name.upper():
                return float(v)
        inferred = classify_rail(rail_name).voltage
        return float(inferred) if inferred is not None else default


def _norm_pin(text: str) -> str:
    return re.sub(r"[^A-Z0-9+\-]+", "", (text or "").strip().upper())


def _geo(ctx: SynthesisContext, block_id: str) -> list[Rect]:
    """Return the mutable geometry-box sink for one functional block."""
    return ctx.block_geometry_boxes.setdefault(block_id, [])


def _apply_explicit_bindings(
    pins: list[PinGeometry],
    explicit: dict[str, str],
    pin_to_net: dict[str, str],
) -> None:
    """Overlay user/DSL `pin_bindings`, fail-closed when any key matches no real symbol pin.

    A silently dropped binding is the classic Gate-3 false-green: the compiler verifies the
    auto-assigned net it created instead of the user's intended net. Every requested binding must
    map to a physical pin, or synthesis refuses with `SYNTH_PIN_BINDING_UNMATCHED`.
    """
    if not explicit:
        return
    norm_explicit: dict[str, tuple[str, str]] = {}
    for key, net in explicit.items():
        net_s = (net or "").strip()
        nk = _norm_pin(key)
        if not nk or not net_s:
            continue
        norm_explicit[nk] = (key.strip(), net_s)

    matched: set[str] = set()
    for p in pins:
        pnum = p.pin_number.strip().upper()
        pname = _norm_pin(p.pin_name)
        candidates: list[str] = [pnum]
        if pname:
            candidates.append(pname)
        candidates.extend(
            cand
            for cand in (
                _norm_pin(t) for t in re.split(r"[/,;\s]+", (p.pin_name or "").upper())
            )
            if cand
        )
        hit = next((c for c in candidates if c in norm_explicit), None)
        if hit is not None:
            pin_to_net[p.pin_number] = norm_explicit[hit][1]
            matched.add(hit)

    unmatched = [norm_explicit[k][0] for k in sorted(set(norm_explicit) - matched)]
    if unmatched:
        available = ", ".join(f"{p.pin_number}:{p.pin_name or '?'}" for p in pins)
        raise EdaCliError(
            "pin_bindings 无法匹配真实符号引脚，已按防静默丢弃策略拒绝合成: "
            f"未匹配键 = {unmatched}；真实引脚 = [{available}]。"
            "请使用上表中的引脚编号或精确引脚名。",
            code="SYNTH_PIN_BINDING_UNMATCHED",
        )


_ROLE_TOKEN_SETS: dict[str, set[str]] = {
    "sw": _SW_PIN_EXACT,
    "fb": _FB_PIN_EXACT,
    "bst": _BST_PIN_EXACT,
    "en": _EN_PIN_EXACT,
    "scl": _SCL_PIN_EXACT,
    "sda": _SDA_PIN_EXACT,
    "tx": _TX_PIN_EXACT,
    "rx": _RX_PIN_EXACT,
    "dp": _USB_DP_EXACT,
    "dm": _USB_DM_EXACT,
    "v3": {"V3"},
    "xi": {"XI", "XIN", "OSCI", "OSC_IN"},
    "xo": {"XO", "XOUT", "OSCO", "OSC_OUT"},
    "r232": {"R232"},
    "bat": {"BAT", "BATT", "VBAT"},
    "prog": {"PROG"},
    "ce": {"CE", "CHIP_ENABLE"},
    "temp": {"TEMP"},
    "gate": {"G", "GATE"},
    "drain": {"D", "DRAIN"},
    "source": {"S", "SOURCE"},
}


def _pin_role(pin: PinGeometry) -> str:
    """Classify a real symbol pin into one coarse electrical role (first match wins)."""
    pname = _norm_pin(pin.pin_name)
    raw = (pin.pin_name or "").strip().upper()
    if pname in _PWR_OUT_PIN_EXACT or pname in {"SW", "LX", "PH"}:
        return "sw" if pname in _SW_PIN_EXACT else "power_out"
    if pname in _GND_PIN_EXACT or "GND" in pname or "VSS" in pname or pname in {"EP", "PAD"}:
        return "gnd"
    if "CC1" in pname:
        return "cc1"
    if "CC2" in pname:
        return "cc2"
    if pname in {"IO0", "GPIO0", "BOOT0", "BOOT", "IO46", "GPIO46"}:
        return "boot"
    for role, tokens in _ROLE_TOKEN_SETS.items():
        if pname in tokens or raw in tokens:
            return role
    if pname in _PWR_IN_PIN_EXACT or "VIN" in pname or "VCC" in pname or "VDD" in pname or pname in {"3V3", "VBUS"}:
        return "power_in"
    return ""


def _enforce_required_roles(
    *,
    designator: str,
    pins: list[PinGeometry],
    pin_to_net: dict[str, str],
    roles: dict[str, bool],
    block_id: str = "",
) -> None:
    """Fail-closed block-level pin-role contract (independent of routing success)."""
    for role, required in roles.items():
        matched = [p for p in pins if _pin_role(p) == role]
        if not matched:
            if required:
                available = ", ".join(f"{p.pin_number}:{p.pin_name or '?'}" for p in pins)
                raise EdaCliError(
                    f"模块 {block_id or designator} ({designator}) 未找到必需引脚角色 '{role}'。"
                    f"真实引脚 = [{available}]。请显式指定 primary_lcsc 或改用其他器件。",
                    code="SYNTH_REQUIRED_PIN_MISSING",
                )
            continue
        unbound = [p for p in matched if p.pin_number not in pin_to_net]
        if unbound and required:
            detail = ", ".join(f"{p.pin_number}:{p.pin_name}" for p in unbound)
            raise EdaCliError(
                f"模块 {block_id or designator} ({designator}) 的引脚角色 '{role}' 未被分配网络: {detail}。"
                "为防止关键电源/反馈/总线引脚悬空，已拒绝合成。",
                code="SYNTH_REQUIRED_PIN_UNCONNECTED",
            )
        # required=False means optional: unbound pins stay free for _finalize_block_pins auto-NC.


def _pin_matches_token(pin: PinGeometry, token: str) -> bool:
    tok = _norm_pin(token)
    if not tok:
        return False
    if pin.pin_number.strip().upper() == token.strip().upper():
        return True
    pname = _norm_pin(pin.pin_name)
    if pname == tok:
        return True
    return any(_norm_pin(t) == tok for t in re.split(r"[/,;\s]+", (pin.pin_name or "").upper()))


def _finalize_block_pins(
    ctx: SynthesisContext,
    block: FunctionalBlockSpec,
    rec: PlacedComponentRecord,
    pins: list[PinGeometry],
    pin_to_net: dict[str, str],
) -> None:
    """Resolve explicit `no_connect`, auto-mark all remaining pins as intentional NC, and record."""
    explicit_nc: set[str] = set()
    for token in block.no_connect:
        matched = [p for p in pins if _pin_matches_token(p, token)]
        if not matched:
            available = ", ".join(f"{p.pin_number}:{p.pin_name or '?'}" for p in pins)
            raise EdaCliError(
                f"模块 {block.block_id} 的 no_connect 条目 {token!r} 未匹配任何真实引脚。"
                f"真实引脚 = [{available}]。",
                code="SYNTH_NO_CONNECT_UNMATCHED",
            )
        for p in matched:
            if p.pin_number in pin_to_net:
                raise EdaCliError(
                    f"模块 {block.block_id} 的引脚 {p.pin_number}:{p.pin_name} 同时被绑定到 "
                    f"{pin_to_net[p.pin_number]} 且声明为 no_connect，语义冲突。",
                    code="SYNTH_PIN_BINDING_CONFLICT",
                )
            explicit_nc.add(p.pin_number)
            ctx.graph.expect_no_connect(
                designator=rec.designator,
                pin_number=p.pin_number,
                pin_name=p.pin_name,
                block_id=block.block_id,
            )
    for p in pins:
        if p.pin_number in pin_to_net or p.pin_number in explicit_nc:
            continue
        # Remaining pins are intentionally unconnected: Gate 3 still fails if a stray wire or
        # unintended overlap creates a net on them.
        ctx.graph.expect_no_connect(
            designator=rec.designator,
            pin_number=p.pin_number,
            pin_name=p.pin_name,
            block_id=block.block_id,
        )


_EXTRA_ITEM_GAP = 10.0
_EXTRA_ROW_GAP = 10.0
_EXTRA_SIDE_MARGIN = 20.0
_EXTRA_BOTTOM_MARGIN = 20.0
_EXTRA_TOP_BAND = 65.0


def _ceil_grid(value: float) -> float:
    return float(math.ceil((value - 1e-9) / MAJOR_GRID) * MAJOR_GRID)


def _floor_grid(value: float) -> float:
    return float(math.floor((value + 1e-9) / MAJOR_GRID) * MAJOR_GRID)


@dataclass(frozen=True)
class _ExtraCell:
    """Conservative layout cell (padded for grid snapping) for one extra passive item."""

    item: PassiveAttachmentSpec
    kind: str
    width: float
    height: float


def _extra_cell(item: PassiveAttachmentSpec) -> _ExtraCell | None:
    kind = item.kind
    if kind == "decoupling_cap":
        return _ExtraCell(item=item, kind=kind, width=60.0, height=120.0)
    if kind in {"pull_up", "pull_down"}:
        width = _ceil_grid(max(80.0, signal_stub_length(item.net_a) + 30.0))
        return _ExtraCell(item=item, kind=kind, width=width, height=120.0)
    if kind == "series_resistor":
        right_net = item.net_b.strip() or "GND"
        width = _ceil_grid(
            max(140.0, signal_stub_length(item.net_a) + signal_stub_length(right_net) + 20.0)
        )
        return _ExtraCell(item=item, kind=kind, width=width, height=80.0)
    if kind == "led_indicator":
        return _ExtraCell(item=item, kind=kind, width=280.0, height=120.0)
    if kind == "crystal":
        return _ExtraCell(item=item, kind=kind, width=200.0, height=250.0)
    return None


def _pack_extra_rows(
    cells: list[_ExtraCell], max_width: float
) -> list[list[_ExtraCell]] | None:
    """Greedily wrap ordered extra-passive cells into rows within `max_width`."""
    if not cells:
        return []
    rows: list[list[_ExtraCell]] = []
    cur: list[_ExtraCell] = []
    cur_w = 0.0
    for cell in cells:
        if cell.width > max_width + 1e-6:
            return None
        if not cur:
            cur = [cell]
            cur_w = cell.width
        elif cur_w + _EXTRA_ITEM_GAP + cell.width <= max_width + 1e-6:
            cur.append(cell)
            cur_w += _EXTRA_ITEM_GAP + cell.width
        else:
            rows.append(cur)
            cur = [cell]
            cur_w = cell.width
    if cur:
        rows.append(cur)
    return rows


def _extra_rows_height(rows: list[list[_ExtraCell]]) -> float:
    if not rows:
        return 0.0
    return sum(max(c.height for c in row) for row in rows) + _EXTRA_ROW_GAP * (len(rows) - 1)


def _base_zone_footprint(kind: BlockKind) -> tuple[float, float]:
    if kind == BlockKind.USBC_POWER_IN:
        return 580.0, 300.0
    if kind == BlockKind.BUCK_REGULATOR:
        return 680.0, 360.0
    if kind == BlockKind.LDO_REGULATOR:
        return 460.0, 260.0
    if kind == BlockKind.MCU_CORE:
        return 680.0, 400.0
    if kind == BlockKind.USB_UART_BRIDGE:
        return 760.0, 420.0
    if kind == BlockKind.I2C_PERIPHERAL:
        return 540.0, 280.0
    if kind == BlockKind.HEADER_IO:
        return 320.0, 240.0
    if kind == BlockKind.LIION_CHARGER:
        return 480.0, 300.0
    if kind == BlockKind.MOSFET_DRIVER:
        return 420.0, 280.0
    if kind == BlockKind.BUTTON_BANK:
        return 360.0, 300.0
    if kind == BlockKind.CUSTOM_SUBCIRCUIT:
        return 520.0, 320.0
    return 480.0, 280.0


def _title_min_width(title: str, subtitle: str) -> float:
    return max(
        display_width(title) * 9.5 + 36.0,
        display_width(subtitle) * 7.2 + 36.0,
        140.0,
    )


def _base_zone_footprint_for_block(block: FunctionalBlockSpec) -> tuple[float, float]:
    """Content-aware base zone envelope before wrapping extra passives."""
    kind = block.kind
    min_title_w = _title_min_width(block.display_title, block.display_subtitle)
    if kind == BlockKind.HEADER_IO:
        raw_signals = block.params.get("signals")
        sig_list = (
            [str(s).strip() for s in raw_signals if str(s).strip()]
            if isinstance(raw_signals, (list, tuple))
            else []
        )
        sig_count = max(1, len(sig_list))
        longest = max(sig_list, key=len) if sig_list else ""
        stub_need = (
            max(signal_stub_length(longest), len(longest) * 6.8 + 20.0)
            if longest
            else 40.0
        )
        width = _ceil_grid(max(220.0, 135.0 + stub_need, min_title_w + 20.0))
        height = _ceil_grid(max(180.0, 130.0 + sig_count * 15.0))
        return width, height
    if kind == BlockKind.BUTTON_BANK:
        raw_buttons = block.params.get("buttons")
        if isinstance(raw_buttons, list):
            btn_count = max(1, len(raw_buttons))
        elif isinstance(raw_buttons, int) and raw_buttons > 0:
            btn_count = raw_buttons
        else:
            btn_count = 1
        add_pullup = bool(block.params.get("add_pullup", True))
        add_debounce = bool(block.params.get("add_debounce_cap", True))
        layout_w = (
            220.0
            + max(0, btn_count - 1) * 200.0
            + (90.0 if add_pullup else 0.0)
            + (70.0 if add_debounce else 0.0)
        )
        width = _ceil_grid(max(260.0, layout_w, min_title_w + 20.0))
        height = _ceil_grid(
            max(
                190.0,
                180.0 + (20.0 if add_pullup else 0.0) + (20.0 if add_debounce else 0.0),
            )
        )
        return width, height
    return _base_zone_footprint(kind)


def _estimated_extra_start_offset(kind: BlockKind, base_w: float) -> float:
    """Conservative estimate of the x-offset where extra passives start, relative to zone left."""
    if kind == BlockKind.MCU_CORE:
        return max(base_w - 10.0, base_w * 0.85 + 50.0)
    if kind == BlockKind.USBC_POWER_IN:
        return max(base_w + 30.0, base_w * 0.85 + 50.0)
    return max(base_w, base_w * 0.85 + 50.0)


def _zone_footprint_for_block(
    block: FunctionalBlockSpec, *, sheet_size: str = "A4"
) -> tuple[float, float]:
    """Return content-aware `(width, height)` envelope, wrapping extra passives inside the zone."""
    base_w, base_h = _base_zone_footprint_for_block(block)
    if not block.extra_passives:
        return base_w, base_h
    cells = [c for c in (_extra_cell(item) for item in block.extra_passives) if c is not None]
    if not cells:
        return base_w, base_h

    if sheet_size.upper() == "A3":
        max_zone_w, max_zone_h = 1545.0, 860.0
    else:
        max_zone_w, max_zone_h = 1060.0, 525.0

    est_start = _estimated_extra_start_offset(block.kind, base_w)
    candidate_w = _ceil_grid(base_w)
    while candidate_w <= max_zone_w + 1e-6:
        region_w = candidate_w - _EXTRA_SIDE_MARGIN - est_start
        rows = _pack_extra_rows(cells, region_w) if region_w > 0 else None
        if rows:
            needed_h = max(base_h, _EXTRA_TOP_BAND + _extra_rows_height(rows) + _EXTRA_BOTTOM_MARGIN)
            if needed_h <= max_zone_h + 1e-6:
                return candidate_w, _ceil_grid(needed_h)
        candidate_w += MAJOR_GRID
    raise EdaCliError(
        f"模块 {block.block_id} 的 {len(cells)} 个 extra_passives 无法在 {sheet_size} 单页分区块内排布"
        f"（最大分区约 {max_zone_w:g}x{max_zone_h:g}）。已按防静默截断策略拒绝合成，请减少附加无源器件或拆分模块。",
        code="SYNTH_BLOCK_ZONE_OVERFLOW",
        details={
            "block_id": block.block_id,
            "extra_count": len(cells),
            "sheet_size": sheet_size,
            "max_zone_width": max_zone_w,
            "max_zone_height": max_zone_h,
        },
    )


def _allocate_block_zone(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    w, h = _zone_footprint_for_block(block, sheet_size=ctx.spec.sheet_size)
    allow_auto = ctx.spec.multi_page_strategy != "single_page"
    pref_page: str | None = block.page_hint.strip() or None
    if ctx.spec.multi_page_strategy == "single_page":
        pref_page = ctx.packer.page_order[0]
    return ctx.packer.allocate_zone(
        width=w,
        height=h,
        preferred_page=pref_page,
        allow_auto_page=allow_auto,
        create_page_fn=ctx.create_page_fn,
    )


def _content_bbox_for_zone(
    ctx: SynthesisContext,
    zone: AllocatedZone,
    block_id: str = "",
) -> tuple[float, float, float, float] | None:
    """Union of this block's component bboxes and routed-primitive geometry inside `zone`.

    When `block_id` is non-empty, every component and every recorded wire/flag/label box belonging
    to that block MUST lie inside the allocated zone; any overflow fails closed with
    `SYNTH_BLOCK_ZONE_OVERFLOW`. Legacy callers/tests with an empty `block_id` fall back to
    geometric inclusion of component boxes.
    """
    zx0, zy0, zx1, zy1 = zone.rect
    boxes: list[tuple[float, float, float, float]] = []
    if block_id:
        for comp in ctx.graph.components:
            box = comp.bbox
            if box is None or comp.page_name != zone.page_name or comp.block_id != block_id:
                continue
            cx0, cy0, cx1, cy1 = box
            if cx0 < zx0 - 1.0 or cy0 < zy0 - 1.0 or cx1 > zx1 + 1.0 or cy1 > zy1 + 1.0:
                raise EdaCliError(
                    f"模块 {block_id} 的器件 {comp.designator} bbox {box} 超出分区块 {zone.rect}"
                    f"（页面 {zone.page_name}）。已按防静默截断策略拒绝合成。",
                    code="SYNTH_BLOCK_ZONE_OVERFLOW",
                    details={
                        "block_id": block_id,
                        "designator": comp.designator,
                        "component_bbox": box,
                        "zone_rect": zone.rect,
                        "page_name": zone.page_name,
                    },
                )
            boxes.append(box)
        for geo_box in ctx.block_geometry_boxes.get(block_id, []):
            gx0, gy0, gx1, gy1 = geo_box
            if gx0 < zx0 - 1.0 or gy0 < zy0 - 1.0 or gx1 > zx1 + 1.0 or gy1 > zy1 + 1.0:
                raise EdaCliError(
                    f"模块 {block_id} 的走线/标签/符号包络 {geo_box} 超出分区块 {zone.rect}"
                    f"（页面 {zone.page_name}）。已按防静默截断策略拒绝合成。",
                    code="SYNTH_BLOCK_ZONE_OVERFLOW",
                    details={
                        "block_id": block_id,
                        "geometry_box": geo_box,
                        "zone_rect": zone.rect,
                        "page_name": zone.page_name,
                    },
                )
            boxes.append(geo_box)
        if boxes:
            return (
                min(b[0] for b in boxes),
                min(b[1] for b in boxes),
                max(b[2] for b in boxes),
                max(b[3] for b in boxes),
            )
    for comp in ctx.graph.components:
        box = comp.bbox
        if box is None or comp.page_name != zone.page_name:
            continue
        cx0, cy0, cx1, cy1 = box
        if cx0 >= zx0 - 1.0 and cy0 >= zy0 - 1.0 and cx1 <= zx1 + 1.0 and cy1 <= zy1 + 1.0:
            boxes.append(box)
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _draw_zone_frame(
    ctx: SynthesisContext,
    zone: AllocatedZone,
    title: str,
    *,
    block_id: str = "",
    subtitle: str = "",
) -> None:
    zx0, zy0, zx1, zy1 = zone.rect
    # Always validate that every component of this block stayed inside its allocated zone,
    # even when frame drawing is disabled (fail-closed against silent out-of-zone placement).
    content = _content_bbox_for_zone(ctx, zone, block_id)
    if not ctx.spec.draw_zone_frames:
        return
    min_title_w = _title_min_width(title, subtitle)
    if content is None:
        x0, y0, x1, y1 = (zx0, zy0, zx1, zy1)
    else:
        pad = 35.0
        top_pad = 70.0 if subtitle else 55.0
        x0 = max(zx0, snap_grid(content[0] - pad, MAJOR_GRID))
        y0 = max(zy0, snap_grid(content[1] - pad, MAJOR_GRID))
        x1 = min(zx1, snap_grid(content[2] + pad, MAJOR_GRID))
        y1 = min(zy1, snap_grid(content[3] + top_pad, MAJOR_GRID))
        # Guarantee enclosure even after grid snapping/clamping.
        x0 = min(x0, content[0])
        y0 = min(y0, content[1])
        x1 = max(x1, content[2])
        y1 = max(y1, content[3])
        # Keep frames readable: never collapse below one shelf pitch.
        if x1 - x0 < 140.0:
            x1 = min(zx1, snap_grid(x0 + 140.0, MAJOR_GRID))
        if y1 - y0 < 120.0:
            y1 = min(zy1, snap_grid(y0 + 120.0, MAJOR_GRID))
    # Ensure the title/subtitle real rendered width fits inside the dashed frame.
    if x1 - x0 < min_title_w:
        deficit = min_title_w - (x1 - x0)
        if x1 + deficit <= zx1:
            x1 = x1 + deficit
        else:
            x1 = zx1
            x0 = max(zx0, x1 - min_title_w)
            if content is not None:
                x0 = min(x0, content[0])
                x1 = max(x1, content[2])
    if x1 - x0 < min_title_w - 1.0:
        raise EdaCliError(
            f"模块 {block_id or title} 标题宽度 {min_title_w:g} 超出分区块宽度 {zx1 - zx0:g}",
            code="SYNTH_BLOCK_ZONE_OVERFLOW",
            details={
                "block_id": block_id,
                "title": title,
                "subtitle": subtitle,
                "min_title_width": min_title_w,
                "zone_rect": zone.rect,
            },
        )
    res = ctx.eda.add_zone_box(
        ctx.handle,
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        title=title,
        subtitle=subtitle,
        page_name=zone.page_name,
    )
    if (
        not isinstance(res, dict)
        or not res.get("rectOk")
        or not res.get("textOk")
        or (subtitle and res.get("subtitleOk") is False)
    ):
        raise EdaCliError(
            f"模块分区框/中文标题创建失败: {title!r} (page={zone.page_name}) result={res}",
            code="SYNTH_ZONE_FRAME_FAILED",
            details=res if isinstance(res, dict) else {"result": res},
        )
    ctx.zone_frames.append(
        {
            "block_id": block_id,
            "page_name": zone.page_name,
            "rect": (x0, y0, x1, y1),
            "title": title,
            "subtitle": subtitle,
        }
    )


def _default_power_rail(ctx: SynthesisContext) -> str:
    """Pick a deterministic low-voltage pull-up rail from the spec (3V3 preferred)."""
    preferred = ("3V3", "3.3V", "5V", "VBUS")
    for name in preferred:
        if name in ctx.spec.power_rails:
            return name
    for name, volt in ctx.spec.power_rails.items():
        if 0.0 < float(volt) <= 5.5 and name.upper() not in {"GND", ctx.spec.ground_net.upper()}:
            return name
    return "3V3"


def _shift_component_right_for_left_margin(
    ctx: SynthesisContext,
    *,
    device: Any,
    designator: str,
    rec: PlacedComponentRecord,
    pins: list[PinGeometry],
    pin_to_net: dict[str, str],
    x0: float,
    page_name: str,
    role: str,
    category: str,
    skip_pin_numbers: set[str] | None = None,
    mirror: bool = False,
    extra_left_margin: float = 0.0,
    x1: float | None = None,
) -> tuple[PlacedComponentRecord, list[PinGeometry]]:
    """Fail-safe right-shift of a main component when left-side routing would cross its zone."""
    if not hasattr(ctx.eda, "remove_component"):
        return rec, pins
    skipped = {s.strip().upper() for s in (skip_pin_numbers or set())}
    left_pins: list[PinGeometry] = []
    for p in pins:
        if p.pin_number.strip().upper() in skipped:
            continue
        side = (p.side or "").strip().lower()
        if side == "left" or (side not in {"right", "top", "bottom"} and p.x < rec.x):
            left_pins.append(p)
    if not left_pins:
        return rec, pins
    reaches = estimate_ic_side_reaches(
        pins, pin_to_net, rec.x, rec.y, skip_pin_numbers=skip_pin_numbers
    )
    min_left_pin_x = min(p.x for p in left_pins)
    required_left_edge = (
        min_left_pin_x - reaches["left"] - 15.0 - max(0.0, extra_left_margin)
    )
    target_left_edge = x0 + 10.0
    if required_left_edge >= target_left_edge - 1e-6:
        return rec, pins
    delta = _ceil_grid(target_left_edge - required_left_edge)
    if x1 is not None:
        rec_bbox = rec.bbox if rec.bbox is not None else pins_bounding_box(pins)
        max_delta = _floor_grid(float(x1) - float(rec_bbox[2]))
        if max_delta <= 0.0:
            return rec, pins
        delta = min(delta, max_delta)
    if delta <= 0:
        return rec, pins
    ctx.eda.remove_component(
        ctx.handle, primitive_id=rec.primitive_id, page_name=page_name
    )
    new_rec, new_pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=device,
        designator=designator,
        x=rec.x - rec.grid_shift_dx + delta,
        y=rec.y - rec.grid_shift_dy,
        rotation=rec.rotation,
        mirror=mirror,
        page_name=page_name,
        role=role,
        block_id=rec.block_id,
        category=category,
    )
    new_rec.pin_groups = list(rec.pin_groups)
    for idx, comp in enumerate(ctx.graph.components):
        if comp.designator == rec.designator:
            ctx.graph.components[idx] = new_rec
            break
    return new_rec, new_pins


def _snap_led_current_limit_ohms(ohms: float, footprint: str) -> float:
    """Snap a computed LED series resistor to the nearest verified Basic Part value.

    Prefers a value >= target (never over-currenting the LED) within +40%/-15% bounds.
    Explicit user-specified `ohms` bypasses this helper.
    """
    if ohms <= 0:
        return ohms
    fp = normalize_footprint(footprint) or "0603"
    candidates = VERIFIED_BASIC_RESISTORS.get(fp, [])
    in_range = [
        float(val)
        for val, _lcsc_id in candidates
        if 0.85 * ohms <= float(val) <= 1.40 * ohms
    ]
    if not in_range:
        return ohms
    at_or_above = [val for val in in_range if val >= ohms]
    if at_or_above:
        return min(at_or_above)
    return max(in_range)


def _place_extra_cell(
    ctx: SynthesisContext,
    cell: _ExtraCell,
    *,
    zone: AllocatedZone,
    cell_x: float,
    row_top: float,
    block_id: str,
    page_name: str,
) -> None:
    """Place one extra passive item at its planned cell coordinates."""
    item = cell.item
    if cell.kind == "decoupling_cap":
        farads = float(item.farads or 100e-9)
        v_rail = ctx.rail_voltage(item.net_a, default=5.0)
        dev = (
            ctx.resolver.get_by_lcsc(item.lcsc_id)
            if item.lcsc_id
            else ctx.resolver.resolve_capacitor(farads, rail_voltage_v=v_rail, footprint=item.footprint)
        )
        des = ctx.des_alloc.claim(item.designator, prefix="C")
        place_and_wire_vertical_cap(
            ctx.eda,
            ctx.handle,
            device=dev,
            designator=des,
            x=cell_x + cell.width / 2.0,
            y=row_top - 60.0,
            rail_net=item.net_a,
            ground_net=item.net_b or ctx.spec.ground_net,
            graph=ctx.graph,
            role="extra_decoupling_cap",
            block_id=block_id,
            page_name=page_name,
            geometry_sink=_geo(ctx, block_id),
        )
        return
    if cell.kind in {"pull_up", "pull_down"}:
        gnd_default = ctx.spec.ground_net
        ohms = float(item.ohms or (4_700.0 if cell.kind == "pull_up" else 10_000.0))
        dev = (
            ctx.resolver.get_by_lcsc(item.lcsc_id)
            if item.lcsc_id
            else ctx.resolver.resolve_resistor(ohms, footprint=item.footprint)
        )
        des = ctx.des_alloc.claim(item.designator, prefix="R")
        if cell.kind == "pull_up":
            rail = item.net_b.strip()
            if not rail or classify_rail(rail).is_ground or rail.upper() == gnd_default.upper():
                rail = _default_power_rail(ctx)
            top_net, bot_net = rail, item.net_a
        else:
            ground = item.net_b.strip()
            if not ground or not (classify_rail(ground).is_ground or ground.upper() == gnd_default.upper()):
                ground = gnd_default
            top_net, bot_net = item.net_a, ground
        place_and_wire_vertical_resistor(
            ctx.eda,
            ctx.handle,
            device=dev,
            designator=des,
            x=cell_x + cell.width / 2.0,
            y=row_top - 60.0,
            top_net=top_net,
            bot_net=bot_net,
            graph=ctx.graph,
            role=f"extra_{cell.kind}",
            block_id=block_id,
            page_name=page_name,
            geometry_sink=_geo(ctx, block_id),
        )
        return
    if cell.kind == "series_resistor":
        ohms = float(item.ohms or 100.0)
        dev = (
            ctx.resolver.get_by_lcsc(item.lcsc_id)
            if item.lcsc_id
            else ctx.resolver.resolve_resistor(ohms, footprint=item.footprint)
        )
        des = ctx.des_alloc.claim(item.designator, prefix="R")
        right_net = item.net_b.strip() or ctx.spec.ground_net
        place_and_wire_horizontal_series(
            ctx.eda,
            ctx.handle,
            device=dev,
            designator=des,
            x=cell_x + cell.width / 2.0,
            y=row_top - 40.0,
            left_net=item.net_a,
            right_net=right_net,
            graph=ctx.graph,
            role="extra_series_resistor",
            category="resistor",
            block_id=block_id,
            page_name=page_name,
            geometry_sink=_geo(ctx, block_id),
        )
        return
    if cell.kind == "led_indicator":
        gnd_default = ctx.spec.ground_net
        source = item.net_a.strip()
        sink = item.net_b.strip() or gnd_default
        if item.active_low:
            source = _default_power_rail(ctx)
            sink = item.net_a.strip()
        v_source = ctx.rail_voltage(source, default=3.3)
        vf = float(item.forward_v if item.forward_v is not None else 2.0)
        i_ma = float(item.current_ma if item.current_ma is not None else 5.0)
        if item.ohms is not None:
            ohms = float(item.ohms)
        else:
            ohms = max(100.0, (v_source - vf) / max(i_ma, 0.1) * 1000.0)
            if ctx.spec.prefer_basic_parts:
                ohms = _snap_led_current_limit_ohms(ohms, item.footprint)
        r_dev = ctx.resolver.resolve_resistor(ohms, footprint=item.footprint)
        led_dev = (
            ctx.resolver.get_by_lcsc(item.lcsc_id)
            if item.lcsc_id
            else ctx.resolver.resolve_led(
                forward_v=vf,
                color=item.led_color,
                footprint=item.footprint,
            )
        )
        place_and_wire_led_chain(
            ctx.eda,
            ctx.handle,
            resistor=r_dev,
            resistor_designator=ctx.des_alloc.claim(prefix="R"),
            led_device=led_dev,
            led_designator=ctx.des_alloc.claim(prefix="D"),
            x=cell_x + 220.0,
            y=row_top - 60.0,
            source_net=source,
            ground_net=sink,
            graph=ctx.graph,
            link_net=f"{block_id.upper()}_LED_A",
            block_id=block_id,
            page_name=page_name,
            led_forward_v=vf,
            led_current_ma=i_ma,
            normalize_anode_left=True,
            geometry_sink=_geo(ctx, block_id),
        )
        return
    if cell.kind == "crystal":
        gnd_default = ctx.spec.ground_net
        crystal_dev = ctx.resolver.resolve_crystal(
            frequency_hz=float(item.frequency_hz),
            footprint=item.footprint,
            preferred_lcsc=item.lcsc_id,
        )
        cap_dev = ctx.resolver.resolve_crystal_load_cap(float(item.farads or 22e-12), footprint="0603")
        place_and_wire_crystal_sandwich(
            ctx.eda,
            ctx.handle,
            crystal_device=crystal_dev,
            crystal_designator=ctx.des_alloc.claim(item.designator, prefix="Y"),
            x=cell_x + 100.0,
            y=row_top - 80.0,
            net_a=item.net_a,
            net_b=item.net_b,
            ground_net=item.ground_net or gnd_default,
            graph=ctx.graph,
            load_cap_device=cap_dev,
            load_cap_designator_a=ctx.des_alloc.claim(prefix="C"),
            load_cap_designator_b=ctx.des_alloc.claim(prefix="C"),
            block_id=block_id,
            page_name=page_name,
            geometry_sink=_geo(ctx, block_id),
        )


def _place_extra_passives(
    ctx: SynthesisContext,
    extras: list[PassiveAttachmentSpec],
    *,
    zone: AllocatedZone,
    start_x: float,
    center_y: float,
    block_id: str,
    page_name: str = "",
) -> None:
    """Place extra local passives in wrapped rows strictly inside the block's allocated zone.

    Prefers the area to the right of the block's existing content; falls back to the area below it.
    Raises `SYNTH_BLOCK_ZONE_OVERFLOW` (never clamps or overhangs) when the items cannot fit.
    """
    del center_y  # rows are packed from the available region top deterministically
    if not page_name:
        page_name = zone.page_name
    cells = [c for c in (_extra_cell(item) for item in extras) if c is not None]
    if not cells:
        return
    zx0, zy0, zx1, zy1 = zone.rect
    existing = [
        c.bbox
        for c in ctx.graph.components
        if c.page_name == page_name
        and (not block_id or c.block_id == block_id)
        and c.bbox is not None
    ]
    content_right = max((b[2] for b in existing), default=zx0)
    content_bottom = min((b[1] for b in existing), default=zy0 + (zy1 - zy0) * 0.5)

    side = _EXTRA_SIDE_MARGIN
    bottom_margin = _EXTRA_BOTTOM_MARGIN
    top_band = _EXTRA_TOP_BAND if ctx.spec.draw_zone_frames else bottom_margin

    right_x0 = _ceil_grid(max(start_x, content_right + 20.0))
    right_x1 = zx1 - side
    right_top = zy1 - top_band
    right_bottom = zy0 + bottom_margin

    below_x0 = zx0 + side
    below_x1 = zx1 - side
    below_top = _floor_grid(content_bottom - 40.0)
    below_bottom = zy0 + bottom_margin

    chosen: tuple[float, float, list[list[_ExtraCell]]] | None = None
    for rx0, rx1, rtop, rbot in (
        (right_x0, right_x1, right_top, right_bottom),
        (below_x0, below_x1, below_top, below_bottom),
    ):
        avail_w = rx1 - rx0
        avail_h = rtop - rbot
        if avail_w <= 0 or avail_h <= 0:
            continue
        rows = _pack_extra_rows(cells, avail_w)
        if rows is None:
            continue
        if _extra_rows_height(rows) > avail_h + 1e-6:
            continue
        chosen = (rx0, rtop, rows)
        break

    if chosen is None:
        raise EdaCliError(
            f"模块 {block_id} 的 {len(cells)} 个 extra_passives 无法放入分区 {zone.rect} "
            f"（页面 {zone.page_name}）。已按防静默截断策略拒绝合成，请减少附加无源器件或拆分模块。",
            code="SYNTH_BLOCK_ZONE_OVERFLOW",
            details={
                "block_id": block_id,
                "page_name": page_name,
                "zone_rect": zone.rect,
                "extra_count": len(cells),
            },
        )

    rx0, cur_top, rows = chosen
    for row in rows:
        x = rx0
        idx = 0
        while idx < len(row):
            cell = row[idx]
            if cell.kind == "decoupling_cap":
                gnd_net = cell.item.net_b.strip() or ctx.spec.ground_net
                rail_net = cell.item.net_a.strip()
                group = [cell]
                j = idx + 1
                while j < len(row):
                    nxt = row[j]
                    if nxt.kind != "decoupling_cap":
                        break
                    if nxt.item.net_a.strip().upper() != rail_net.upper():
                        break
                    nxt_gnd = nxt.item.net_b.strip() or ctx.spec.ground_net
                    if nxt_gnd.upper() != gnd_net.upper():
                        break
                    group.append(nxt)
                    j += 1
                if len(group) > 1:
                    devices = []
                    designators = []
                    for gcell in group:
                        item = gcell.item
                        farads = float(item.farads or 100e-9)
                        v_rail = ctx.rail_voltage(item.net_a, default=5.0)
                        dev = (
                            ctx.resolver.get_by_lcsc(item.lcsc_id)
                            if item.lcsc_id
                            else ctx.resolver.resolve_capacitor(
                                farads, rail_voltage_v=v_rail, footprint=item.footprint
                            )
                        )
                        devices.append(dev)
                        designators.append(ctx.des_alloc.claim(item.designator, prefix="C"))
                    place_and_wire_cap_bank(
                        ctx.eda,
                        ctx.handle,
                        devices=devices,
                        designators=designators,
                        x=snap_grid(x + cell.width / 2.0, MAJOR_GRID),
                        y=snap_grid(cur_top - 60.0, MAJOR_GRID),
                        rail_net=rail_net,
                        ground_net=gnd_net,
                        graph=ctx.graph,
                        roles=["extra_decoupling_cap"] * len(group),
                        block_id=block_id,
                        page_name=page_name,
                        geometry_sink=_geo(ctx, block_id),
                    )
                    for gcell in group:
                        x += gcell.width + _EXTRA_ITEM_GAP
                    idx = j
                    continue
            _place_extra_cell(
                ctx,
                cell,
                zone=zone,
                cell_x=x,
                row_top=cur_top,
                block_id=block_id,
                page_name=page_name,
            )
            x += cell.width + _EXTRA_ITEM_GAP
            idx += 1
        cur_top -= max(c.height for c in row) + _EXTRA_ROW_GAP

    for comp in ctx.graph.components:
        if comp.page_name != page_name or comp.bbox is None:
            continue
        if block_id and comp.block_id != block_id:
            continue
        b = comp.bbox
        if b[0] < zx0 - 1.0 or b[1] < zy0 - 1.0 or b[2] > zx1 + 1.0 or b[3] > zy1 + 1.0:
            raise EdaCliError(
                f"模块 {block_id} 的器件 {comp.designator} bbox {b} 超出分区块 {zone.rect}"
                f"（页面 {page_name}）。已按防静默截断策略拒绝合成。",
                code="SYNTH_BLOCK_ZONE_OVERFLOW",
                details={
                    "block_id": block_id,
                    "designator": comp.designator,
                    "component_bbox": b,
                    "zone_rect": zone.rect,
                    "page_name": page_name,
                },
            )


def _assign_safe_signal_pin(
    pins: list[PinGeometry],
    pin_to_net: dict[str, str],
    signal_net: str,
    *,
    family: str,
    exclude: set[str],
) -> bool:
    """Bind `signal_net` to the first free pin from the family's safe GPIO pool."""
    pool = MCU_SAFE_GPIO_POOL.get(family, [])
    used_names = {_norm_pin(p.pin_name) for p in pins if p.pin_number in pin_to_net}
    for cand in pool:
        variants = {_norm_pin(cand)}
        if cand.startswith("IO"):
            variants.add(_norm_pin(cand.replace("IO", "GPIO", 1)))
        if variants & used_names:
            continue
        for p in pins:
            if p.pin_number in pin_to_net or p.pin_number in exclude:
                continue
            if _norm_pin(p.pin_name) in variants:
                pin_to_net[p.pin_number] = signal_net
                return True
    for p in pins:
        if p.pin_number in pin_to_net or p.pin_number in exclude:
            continue
        np = _norm_pin(p.pin_name)
        if np.startswith("IO") or np.startswith("GPIO"):
            pin_to_net[p.pin_number] = signal_net
            return True
    return False


def _synth_usbc_power_in(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    vbus = str(block.params.get("vbus_rail") or "VBUS")
    cc1_net = str(block.params.get("cc1_net") or "USB_CC1")
    cc2_net = str(block.params.get("cc2_net") or "USB_CC2")
    dp_net = str(block.params.get("usb_dp_net") or "")
    dm_net = str(block.params.get("usb_dm_net") or "")
    add_vbus_cap = bool(block.params.get("add_vbus_cap", True))

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="J")
    # Mirror C2765186-style Type-C symbols so electrical pins face RIGHT (left->right flow)
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 110.0,
        y=cy,
        mirror=True,
        page_name=zone.page_name,
        role="usbc_connector",
        block_id=block.block_id,
        category="connector",
    )
    ctx.graph.register_component(rec)

    pin_to_net: dict[str, str] = {}
    for p in pins:
        pnum = p.pin_number.strip().upper()
        pname = _norm_pin(p.pin_name)
        if pname in _GND_PIN_EXACT or pnum in {"13", "14", "15", "16", "A1", "B12", "A1B12", "B1A12", "B1", "A12"} or "GND" in pname or "SHELL" in pname or "SHIELD" in pname:
            pin_to_net[p.pin_number] = gnd
        elif "VBUS" in pname or pnum in {"A4", "B9", "A4B9", "B4A9", "B4", "A9"}:
            pin_to_net[p.pin_number] = vbus
        elif "CC1" in pname or pnum == "A5":
            pin_to_net[p.pin_number] = cc1_net
        elif "CC2" in pname or pnum == "B5":
            pin_to_net[p.pin_number] = cc2_net
        elif dp_net and (pname in _USB_DP_EXACT or "DP" in pname or pnum in {"A6", "B6"}):
            pin_to_net[p.pin_number] = dp_net
        elif dm_net and (pname in _USB_DM_EXACT or "DN" in pname or "DM" in pname or pnum in {"A7", "B7"}):
            pin_to_net[p.pin_number] = dm_net
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={
            "gnd": True,
            "power_in": True,
            "cc1": True,
            "cc2": True,
            "dp": bool(dp_net),
            "dm": bool(dm_net),
        },
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)
    env = route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    # Mandatory independent 5.1kΩ Basic pull-downs on CC1 and CC2 (satisfies R1 with 0 findings)
    bbox = pins_bounding_box(pins)
    r5k1_dev = ctx.resolver.resolve_resistor(5_100.0, footprint="0603", preferred_lcsc="C23186")
    stub_cc = max(signal_stub_length(cc1_net), signal_stub_length(cc2_net))
    # Place CC pull-downs strictly right of J1's routing envelope (incl. VBUS vertical trunk),
    # so R_cc1's left-going USB_CC1 stub can never cross the VBUS trunk or collide with its label.
    cc1_x = snap_grid(max(env.max_x + stub_cc + 40.0, bbox[2] + 100.0), MAJOR_GRID)
    cc2_x = snap_grid(cc1_x + max(100.0, stub_cc + 40.0), MAJOR_GRID)
    r_cc1 = ctx.des_alloc.claim(prefix="R")
    r_cc2 = ctx.des_alloc.claim(prefix="R")
    place_and_wire_vertical_resistor(
        ctx.eda,
        ctx.handle,
        device=r5k1_dev,
        designator=r_cc1,
        x=cc1_x,
        y=cy,
        top_net=cc1_net,
        bot_net=gnd,
        graph=ctx.graph,
        role="usbc_cc1_pulldown",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    place_and_wire_vertical_resistor(
        ctx.eda,
        ctx.handle,
        device=r5k1_dev,
        designator=r_cc2,
        x=cc2_x,
        y=cy,
        top_net=cc2_net,
        bot_net=gnd,
        graph=ctx.graph,
        role="usbc_cc2_pulldown",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    next_x = cc2_x + 70.0
    if add_vbus_cap:
        c_vbus_dev = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=ctx.rail_voltage(vbus, 5.0), preferred_lcsc="C19702")
        place_and_wire_vertical_cap(
            ctx.eda,
            ctx.handle,
            device=c_vbus_dev,
            designator=ctx.des_alloc.claim(prefix="C"),
            x=next_x,
            y=cy,
            rail_net=vbus,
            ground_net=gnd,
            graph=ctx.graph,
            role="vbus_bulk_cap",
            block_id=block.block_id,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )
        next_x += 70.0

    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=next_x, center_y=cy, block_id=block.block_id, page_name=zone.page_name)

    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_buck_regulator(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    gnd = ctx.spec.ground_net
    vin_rail = str(block.params.get("vin_rail") or "VBUS")
    vout_rail = str(block.params.get("vout_rail") or "3V3")
    vout_v = float(block.params.get("vout_v") or ctx.rail_voltage(vout_rail, 3.3))
    vin_v = ctx.rail_voltage(vin_rail, 5.0)
    fb_net = str(block.params.get("fb_net") or f"{block.block_id.upper()}_FB")
    sw_net = str(block.params.get("sw_net") or f"{block.block_id.upper()}_SW")
    bst_net = str(block.params.get("bst_net") or f"{block.block_id.upper()}_BST")
    add_inductor = bool(block.params.get("add_inductor", True))
    if not add_inductor:
        raise EdaCliError(
            f"模块 {block.block_id}: 同步 Buck 必须通过功率电感连接 SW 与 VOUT；"
            "`add_inductor=False` 会把 SW 直接短接到输出轨，已按硬件安全策略拒绝。"
            "如需绕过降压请改用 LDO 或显式自定义子电路。",
            code="SYNTH_BUCK_INDUCTOR_REQUIRED",
        )
    en_net = str(block.params.get("en_net") or vin_rail)

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="U")
    spec_card, _app = ctx.resolver.resolve_chip_spec(dev, designator=des, require_vref=True)

    vin_max = spec_card.vin_max_v
    if vin_max is not None and vin_v > float(vin_max) + 1e-6:
        raise EdaCliError(
            f"Buck 稳压器 {des} ({dev.mpn or dev.lcsc_id}) 最大输入 {float(vin_max):g}V，"
            f"当前 {vin_rail}={vin_v:g}V 超压。高压场景请使用 36V 耐压型号 "
            f"{DEFAULT_HIGH_VIN_BUCK_LCSC} (LMR33630) 或显式指定更高耐压 Buck。",
            code="SYNTH_BUCK_OVERVOLTAGE",
        )
    vin_min = spec_card.vin_min_v
    if vin_min is not None and vin_v < float(vin_min) - 1e-6:
        raise EdaCliError(
            f"Buck 稳压器 {des} ({dev.mpn or dev.lcsc_id}) 最低输入 {float(vin_min):g}V，"
            f"当前 {vin_rail}={vin_v:g}V 过低。",
            code="SYNTH_BUCK_UNDERVOLTAGE",
        )

    vref_override = block.params.get("vref_v")
    vref_v = float(vref_override) if vref_override is not None else spec_card.vref_v
    if vref_v is None:
        raise EdaCliError(
            f"Buck 稳压器 {des} ({dev.mpn or dev.lcsc_id}) 未解析到官方基准电压 Vref，"
            "按防幻觉铁律已拒绝盲猜 0.6V。请提供本地数据手册 PDF（配置 LLM 自动学习）或在 params.vref_v 显式指定。",
            code="SYNTH_VREF_UNKNOWN",
        )

    divider = solve_synthesis_divider(vref_v, vout_v, footprint="0603")
    ctx.notes.append(
        f"{des} ({dev.mpn or dev.lcsc_id}) 反馈分压精确求解: Vref={vref_v}V -> "
        f"R_top={format_ohms(divider.r_top_ohms)}, R_bot={format_ohms(divider.r_bot_ohms)} -> "
        f"Vout={divider.vout_calc_v:.3f}V ({divider.rel_err_pct:+.2f}%)"
    )

    cy = snap_grid(y0 + 125.0, MAJOR_GRID)
    ic_x = snap_grid(x0 + 200.0, MAJOR_GRID)
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=ic_x,
        y=cy,
        page_name=zone.page_name,
        role="buck_regulator",
        block_id=block.block_id,
        category="ic",
    )
    ctx.graph.register_component(rec)

    fb_pin: PinGeometry | None = None
    sw_pin: PinGeometry | None = None
    has_bst = False
    has_sw = False
    pin_to_net: dict[str, str] = {}
    for p in pins:
        pname = _norm_pin(p.pin_name)
        if pname in _GND_PIN_EXACT or "GND" in pname:
            pin_to_net[p.pin_number] = gnd
        elif pname in _FB_PIN_EXACT:
            pin_to_net[p.pin_number] = fb_net
            fb_pin = p
        elif pname in _SW_PIN_EXACT:
            pin_to_net[p.pin_number] = sw_net
            has_sw = True
            sw_pin = p
        elif pname in _BST_PIN_EXACT:
            pin_to_net[p.pin_number] = bst_net
            has_bst = True
        elif pname in _EN_PIN_EXACT:
            pin_to_net[p.pin_number] = en_net
        elif pname in _PWR_IN_PIN_EXACT or "VIN" in pname:
            pin_to_net[p.pin_number] = vin_rail
        elif pname in _PWR_OUT_PIN_EXACT:
            pin_to_net[p.pin_number] = vout_rail
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={
            "gnd": True,
            "power_in": True,
            "sw": True,
            "fb": True,
            # A pin literally named BOOT (e.g. LMR33630) is classified as MCU `boot` by
            # `_pin_role`, yet `has_bst` above already detected & bound it via `_BST_PIN_EXACT`.
            "bst": has_bst and any(_pin_role(p) == "bst" for p in pins),
            "en": any(_pin_role(p) == "en" for p in pins),
        },
        block_id=block.block_id,
    )
    if sw_pin is None or fb_pin is None or not has_sw:
        raise EdaCliError(
            f"Buck {des} 缺少 SW 或 FB 引脚，无法构建降压功率级与反馈分压。",
            code="SYNTH_BUCK_POWER_PINS_UNKNOWN",
        )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)

    # Place divider ladder aligned to right-side FB pin for direct horizontal T-junction wire
    bbox = pins_bounding_box(pins)
    r_top_dev = ctx.resolver.resolve_resistor(divider.r_top_ohms, footprint="0603", preferred_lcsc=divider.r_top_lcsc)
    r_bot_dev = ctx.resolver.resolve_resistor(divider.r_bot_ohms, footprint="0603", preferred_lcsc=divider.r_bot_lcsc)

    # Keep the divider vertical ladder strictly beyond every right-side signal stub reach so a
    # bootstrap (BST/BOOT) or SW stub can never cross the BUCK_FB vertical wire.
    right_reach = estimate_ic_side_reaches(
        pins,
        pin_to_net,
        rec.x,
        rec.y,
        skip_pin_numbers={fb_pin.pin_number} if fb_pin is not None else None,
    )["right"]
    div_x = snap_grid(
        max(bbox[2] + 100.0, bbox[2] + right_reach, x0 + 340.0), MAJOR_GRID
    )
    direct_pin: PinGeometry | None = None
    div_mid_y = cy
    if fb_pin is not None and (fb_pin.side or "").strip().lower() == "right":
        direct_pin = fb_pin
        div_mid_y = fb_pin.y

    _rt_rec, _rb_rec, direct_fb = place_and_wire_divider_ladder(
        ctx.eda,
        ctx.handle,
        r_top_dev=r_top_dev,
        r_top_des=ctx.des_alloc.claim(prefix="R"),
        r_bot_dev=r_bot_dev,
        r_bot_des=ctx.des_alloc.claim(prefix="R"),
        x=div_x,
        mid_y=div_mid_y,
        top_rail=vout_rail,
        fb_net=fb_net,
        gnd_net=gnd,
        graph=ctx.graph,
        direct_left_pin=direct_pin,
        direct_left_designator=des,
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    skip_pins: set[str] = set()
    if direct_fb and fb_pin is not None:
        skip_pins.add(fb_pin.pin_number)
        ctx.graph.expect_pin(
            designator=des,
            pin_number=fb_pin.pin_number,
            pin_name=fb_pin.pin_name,
            expected_net=fb_net,
            block_id=block.block_id,
        )

    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        skip_pin_numbers=skip_pins,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    # Input bulk cap on left inside zone
    c_in_dev = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=vin_v, preferred_lcsc="C19702")
    place_and_wire_vertical_cap(
        ctx.eda,
        ctx.handle,
        device=c_in_dev,
        designator=ctx.des_alloc.claim(prefix="C"),
        x=snap_grid(x0 + 50.0, MAJOR_GRID),
        y=cy,
        rail_net=vin_rail,
        ground_net=gnd,
        graph=ctx.graph,
        role="buck_input_cap",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    # Output bulk cap (10uF Basic -> satisfies R3 bulk cap >= 1uF) + 100nF HF cap share ONE VOUT bus.
    c_out_bulk = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=vout_v, preferred_lcsc="C19702")
    c_out_hf = ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=vout_v, preferred_lcsc="C14663")
    out_x1 = snap_grid(div_x + 70.0, MAJOR_GRID)
    place_and_wire_cap_bank(
        ctx.eda,
        ctx.handle,
        devices=[c_out_bulk, c_out_hf],
        designators=[ctx.des_alloc.claim(prefix="C"), ctx.des_alloc.claim(prefix="C")],
        x=out_x1,
        y=cy,
        rail_net=vout_rail,
        ground_net=gnd,
        graph=ctx.graph,
        roles=["buck_output_bulk_cap", "buck_output_hf_cap"],
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    out_x2 = snap_grid(out_x1 + 70.0, MAJOR_GRID)

    # Top shelf inside Buck zone (`y = y1 - 45`, strictly clear of lower row power flags)
    top_shelf_y = snap_grid(y1 - 45.0, MAJOR_GRID)
    if has_sw:
        ind_lcsc = str(block.params.get("inductor_lcsc") or DEFAULT_BUCK_INDUCTOR_LCSC)
        try:
            ind_dev = ctx.resolver.get_by_lcsc(ind_lcsc)
        except EdaCliError:
            ind_dev = ctx.resolver.search_best_device("4.7uH 3A SMD inductor")
        place_and_wire_horizontal_series(
            ctx.eda,
            ctx.handle,
            device=ind_dev,
            designator=ctx.des_alloc.claim(prefix="L"),
            x=snap_grid(div_x + 60.0, MAJOR_GRID),
            y=top_shelf_y,
            left_net=sw_net,
            right_net=vout_rail,
            graph=ctx.graph,
            role="buck_inductor",
            category="inductor",
            block_id=block.block_id,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )

    # Bootstrap capacitor placed horizontally on upper-left shelf (0 collision with input cap below)
    if has_bst:
        c_bst_dev = ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=max(16.0, vin_v), preferred_lcsc="C14663")
        place_and_wire_horizontal_series(
            ctx.eda,
            ctx.handle,
            device=c_bst_dev,
            designator=ctx.des_alloc.claim(prefix="C"),
            x=snap_grid(x0 + 160.0, MAJOR_GRID),
            y=top_shelf_y,
            left_net=bst_net,
            right_net=sw_net,
            graph=ctx.graph,
            role="buck_bootstrap_cap",
            category="capacitor",
            block_id=block.block_id,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )

    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=out_x2 + 70.0, center_y=cy, block_id=block.block_id, page_name=zone.page_name)

    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_ldo_regulator(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    vin_rail = str(block.params.get("vin_rail") or "VBUS")
    vout_rail = str(block.params.get("vout_rail") or "3V3")
    vin_v = ctx.rail_voltage(vin_rail, 5.0)
    vout_v = float(block.params.get("vout_v") or ctx.rail_voltage(vout_rail, 3.3))

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="U")
    spec_card, _ = ctx.resolver.resolve_chip_spec(dev, designator=des)
    if spec_card.dropout_v is not None and (vin_v - vout_v) < spec_card.dropout_v:
        raise EdaCliError(
            f"LDO {des} ({dev.mpn or dev.lcsc_id}) 压差裕量不足: "
            f"{vin_rail}({vin_v}V) - {vout_rail}({vout_v}V) = {vin_v - vout_v:.2f}V < Dropout {spec_card.dropout_v}V，"
            "已按物理安全门限拦截，请换低压差 LDO（如 ME6211/RT9013）或提高输入电压。",
            code="SYNTH_LDO_DROPOUT_INSUFFICIENT",
        )
    if spec_card.vin_max_v is not None and vin_v > float(spec_card.vin_max_v) + 1e-6:
        raise EdaCliError(
            f"LDO {des} ({dev.mpn or dev.lcsc_id}) 最大输入 {float(spec_card.vin_max_v):g}V，"
            f"当前 {vin_rail}={vin_v:g}V 超压，已拒绝合成。请改用高压 LDO 或 36V Buck。",
            code="SYNTH_LDO_OVERVOLTAGE",
        )
    load_ma = block.params.get("load_current_ma")
    if load_ma is not None:
        try:
            i_a = float(load_ma) / 1000.0
        except (TypeError, ValueError):
            i_a = 0.0
        p_w = max(0.0, (vin_v - vout_v) * i_a)
        if p_w > 1.0:
            raise EdaCliError(
                f"LDO {des} 耗散 ({vin_v:g}-{vout_v:g})V × {float(load_ma):g}mA ≈ {p_w:.2f}W，"
                "SOT-223 封装过热风险高；请改用 Buck 或降低负载电流。",
                code="SYNTH_LDO_THERMAL_RISK",
            )

    ic_x = snap_grid(x0 + 230.0, MAJOR_GRID)
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=ic_x,
        y=cy,
        page_name=zone.page_name,
        role="ldo_regulator",
        block_id=block.block_id,
        category="ic",
    )
    ctx.graph.register_component(rec)

    pin_to_net: dict[str, str] = {}
    for p in pins:
        pname = _norm_pin(p.pin_name)
        if pname in _GND_PIN_EXACT or "GND" in pname or pname == "ADJ":
            pin_to_net[p.pin_number] = gnd
        elif pname in _PWR_OUT_PIN_EXACT or "OUT" in pname or "TAB" in pname:
            pin_to_net[p.pin_number] = vout_rail
        elif pname in _PWR_IN_PIN_EXACT or pname in _EN_PIN_EXACT or "IN" in pname:
            pin_to_net[p.pin_number] = vin_rail
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={"gnd": True, "power_in": True, "power_out": True},
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)

    def _pin_side(p: PinGeometry) -> str:
        s = (p.side or "").strip().lower()
        if s in {"left", "right", "top", "bottom"}:
            return s
        if abs(p.x - rec.x) >= abs(p.y - rec.y):
            return "right" if p.x >= rec.x else "left"
        return "top" if p.y >= rec.y else "bottom"

    def _is_vin_pin(p: PinGeometry) -> bool:
        pname = _norm_pin(p.pin_name)
        return pname in _PWR_IN_PIN_EXACT or "VIN" in pname or pname == "IN"

    def _is_vout_pin(p: PinGeometry) -> bool:
        pname = _norm_pin(p.pin_name)
        return pname in _PWR_OUT_PIN_EXACT or "OUT" in pname or "TAB" in pname

    left_pins = [p for p in pins if _pin_side(p) == "left"]
    left_vin_pins = [
        p
        for p in left_pins
        if pin_to_net.get(p.pin_number) == vin_rail and _is_vin_pin(p)
    ]
    direct_left_vin = (
        left_vin_pins[0] if len(left_vin_pins) == 1 and len(left_pins) >= 2 else None
    )
    right_pins = [p for p in pins if _pin_side(p) == "right"]
    right_vout_pins = [
        p
        for p in right_pins
        if pin_to_net.get(p.pin_number) == vout_rail and _is_vout_pin(p)
    ]
    direct_right_vout = right_vout_pins[0] if right_vout_pins else None

    skip_pins: set[str] = set()
    if direct_left_vin is not None:
        skip_pins.add(direct_left_vin.pin_number)
    if direct_right_vout is not None:
        skip_pins.add(direct_right_vout.pin_number)

    rec, pins = _shift_component_right_for_left_margin(
        ctx,
        device=dev,
        designator=des,
        rec=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        x0=x0,
        page_name=zone.page_name,
        role="ldo_regulator",
        category="ic",
        skip_pin_numbers=skip_pins,
        extra_left_margin=60.0 if direct_left_vin is not None else 0.0,
        x1=x1,
    )
    if direct_left_vin is not None:
        direct_left_vin = next(
            p for p in pins if p.pin_number == direct_left_vin.pin_number
        )
    if direct_right_vout is not None:
        direct_right_vout = next(
            p for p in pins if p.pin_number == direct_right_vout.pin_number
        )
    left_pins = [p for p in pins if _pin_side(p) == "left"]

    c_in_x = snap_grid(x0 + 50.0, MAJOR_GRID)
    if direct_left_vin is not None:
        reaches = estimate_ic_side_reaches(
            pins,
            pin_to_net,
            rec.x,
            rec.y,
            skip_pin_numbers=skip_pins,
        )
        min_left_pin_x = min(p.x for p in left_pins)
        c_in_x = max(
            _floor_grid(min_left_pin_x - reaches["left"] - 30.0),
            snap_grid(x0 + 30.0, MAJOR_GRID),
        )

    env = route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        skip_pin_numbers=skip_pins,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    c_in_dev = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=vin_v, preferred_lcsc="C19702")
    c_out_bulk = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=vout_v, preferred_lcsc="C19702")
    c_out_hf = ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=vout_v, preferred_lcsc="C14663")

    if direct_left_vin is not None:
        c_in_des = ctx.des_alloc.claim(prefix="C")
        rec_cin, cin_pins_raw = place_component_grid_aligned(
            ctx.eda,
            ctx.handle,
            device=c_in_dev,
            designator=c_in_des,
            x=c_in_x,
            y=cy,
            rotation=90,
            page_name=zone.page_name,
            role="ldo_input_cap",
            block_id=block.block_id,
            category="capacitor",
        )
        cin_ordered = sorted(cin_pins_raw[:2], key=lambda p: p.y, reverse=True)
        cin_top, cin_bot = cin_ordered[0], cin_ordered[1]
        pts = [
            [direct_left_vin.x, direct_left_vin.y],
            [cin_top.x, direct_left_vin.y],
            [cin_top.x, cin_top.y],
        ]
        flag_y = snap_grid(cin_top.y + 10.0, MAJOR_GRID)
        if flag_y <= cin_top.y:
            flag_y = snap_grid(cin_top.y + 10.0, 5.0)
        gnd_flag_y = snap_grid(cin_bot.y - 10.0, MAJOR_GRID)
        if gnd_flag_y >= cin_bot.y:
            gnd_flag_y = snap_grid(cin_bot.y - 10.0, 5.0)
        top_stub = [[cin_top.x, cin_top.y], [cin_top.x, flag_y]]
        bot_stub = [[cin_bot.x, cin_bot.y], [cin_bot.x, gnd_flag_y]]
        if hasattr(ctx.eda, "add_canvas_wires"):
            ctx.eda.add_canvas_wires(
                ctx.handle,
                segments=[pts, top_stub, bot_stub],
                page_name=zone.page_name,
            )
        else:
            for seg in (pts, top_stub, bot_stub):
                ctx.eda.add_wire(ctx.handle, points=seg, page_name=zone.page_name)
        for seg in (pts, top_stub, bot_stub):
            ctx.record_geometry(
                block.block_id,
                (
                    min(pt[0] for pt in seg),
                    min(pt[1] for pt in seg),
                    max(pt[0] for pt in seg),
                    max(pt[1] for pt in seg),
                ),
            )
        ctx.eda.add_net_flag(
            ctx.handle,
            flag_type="Power",
            net=vin_rail,
            x=cin_top.x,
            y=flag_y,
            rotation=0,
            page_name=zone.page_name,
        )
        ctx.record_geometry(
            block.block_id,
            (cin_top.x - 20.0, flag_y - 20.0, cin_top.x + 20.0, flag_y + 20.0),
        )
        ctx.eda.add_net_flag(
            ctx.handle,
            flag_type=classify_net_flag(gnd) or "Ground",
            net=gnd,
            x=cin_bot.x,
            y=gnd_flag_y,
            rotation=0,
            page_name=zone.page_name,
        )
        ctx.record_geometry(
            block.block_id,
            (cin_bot.x - 20.0, gnd_flag_y - 20.0, cin_bot.x + 20.0, gnd_flag_y + 20.0),
        )
        ctx.graph.register_component(rec_cin)
        ctx.graph.expect_pin(
            designator=des,
            pin_number=direct_left_vin.pin_number,
            pin_name=direct_left_vin.pin_name,
            expected_net=vin_rail,
            block_id=block.block_id,
        )
        ctx.graph.expect_pin(
            designator=c_in_des,
            pin_number=cin_top.pin_number,
            pin_name=cin_top.pin_name,
            expected_net=vin_rail,
            block_id=block.block_id,
        )
        ctx.graph.expect_pin(
            designator=c_in_des,
            pin_number=cin_bot.pin_number,
            pin_name=cin_bot.pin_name,
            expected_net=gnd,
            block_id=block.block_id,
        )
        ctx.graph.mark_direct_wire(des, direct_left_vin.pin_number)
        ctx.graph.mark_direct_wire(c_in_des, cin_top.pin_number)
    else:
        place_and_wire_vertical_cap(
            ctx.eda, ctx.handle, device=c_in_dev, designator=ctx.des_alloc.claim(prefix="C"),
            x=c_in_x, y=cy, rail_net=vin_rail, ground_net=gnd, graph=ctx.graph,
            role="ldo_input_cap", block_id=block.block_id, page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )

    bbox = pins_bounding_box(pins)
    ox1 = snap_grid(
        max(bbox[2] + max(70.0, env.right_reach + 30.0), rec.x + 110.0),
        MAJOR_GRID,
    )
    place_and_wire_cap_bank(
        ctx.eda,
        ctx.handle,
        devices=[c_out_bulk, c_out_hf],
        designators=[ctx.des_alloc.claim(prefix="C"), ctx.des_alloc.claim(prefix="C")],
        x=ox1,
        y=cy,
        rail_net=vout_rail,
        ground_net=gnd,
        graph=ctx.graph,
        direct_left_pin=direct_right_vout,
        direct_left_designator=des if direct_right_vout is not None else "",
        roles=["ldo_output_bulk_cap", "ldo_output_hf_cap"],
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    ox2 = snap_grid(ox1 + 70.0, MAJOR_GRID)
    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=ox2 + 70.0, center_y=cy, block_id=block.block_id, page_name=zone.page_name)

    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_mcu_core(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    vdd_rail = str(block.params.get("vdd_rail") or "3V3")
    vdd_v = ctx.rail_voltage(vdd_rail, 3.3)
    reset_net = str(block.params.get("reset_net") or "MCU_EN")
    boot_net = str(block.params.get("boot_net") or "MCU_BOOT")
    uart_tx_net = str(block.params.get("uart_tx_net") or "MCU_UART_TX")
    uart_rx_net = str(block.params.get("uart_rx_net") or "MCU_UART_RX")
    i2c_scl_net = str(block.params.get("i2c_scl_net") or "")
    i2c_sda_net = str(block.params.get("i2c_sda_net") or "")

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="U")
    spec_card, _ = ctx.resolver.resolve_chip_spec(dev, designator=des)

    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 180.0,
        y=cy,
        page_name=zone.page_name,
        role="mcu_core",
        block_id=block.block_id,
        category="ic",
    )
    ctx.graph.register_component(rec)

    boot_pin_targets = {_norm_pin(b) for b in spec_card.boot_pins} or {"IO0", "GPIO0", "BOOT0", "BOOT"}
    reset_pin_targets = {_norm_pin(spec_card.reset_pin)} if spec_card.reset_pin else _EN_PIN_EXACT
    mcu_family = resolve_mcu_family(block)
    is_stm_like = any(
        k in f"{dev.mpn} {dev.name} {dev.description} {mcu_family}".upper()
        for k in ("STM32", "GD32", "CH32")
    )

    pin_to_net: dict[str, str] = {}
    has_reset = False
    has_boot = False
    i2c_scl_assigned = False
    i2c_sda_assigned = False

    # Prefer left/right side pins first when choosing flexible GPIO matrix I2C pins
    # so signals never crowd bottom antenna/text labels on module symbols like ESP32-S3-WROOM-1.
    ordered_pins = sorted(
        pins,
        key=lambda p: (0 if (p.side or "").strip().lower() in ("left", "right") else 1, p.pin_number),
    )
    for p in ordered_pins:
        pname = _norm_pin(p.pin_name)
        if pname in _GND_PIN_EXACT or "GND" in pname or "VSS" in pname:
            pin_to_net[p.pin_number] = gnd
        elif pname in _PWR_IN_PIN_EXACT or "VDD" in pname or "VCC" in pname or pname in {"3V3", "VBAT", "VDDA"}:
            pin_to_net[p.pin_number] = vdd_rail
        elif pname in reset_pin_targets:
            pin_to_net[p.pin_number] = reset_net
            has_reset = True
        elif pname in boot_pin_targets:
            pin_to_net[p.pin_number] = boot_net
            has_boot = True
        elif uart_tx_net and (pname in _TX_PIN_EXACT or "TXD0" in pname):
            pin_to_net[p.pin_number] = uart_tx_net
        elif uart_rx_net and (pname in _RX_PIN_EXACT or "RXD0" in pname):
            pin_to_net[p.pin_number] = uart_rx_net

    if i2c_scl_net and not i2c_scl_assigned:
        i2c_scl_assigned = _assign_safe_signal_pin(
            pins, pin_to_net, i2c_scl_net, family=mcu_family, exclude={p.pin_number for p in pins if _pin_role(p) in {"en", "boot"}}
        )
        if not i2c_scl_assigned:
            raise EdaCliError(
                f"MCU {des} 无法在安全 GPIO 池中分配 I2C SCL（{mcu_family or '未知家族'}），"
                "请显式指定 pin_bindings。",
                code="SYNTH_MCU_GPIO_EXHAUSTED",
            )
    if i2c_sda_net and not i2c_sda_assigned:
        i2c_sda_assigned = _assign_safe_signal_pin(
            pins, pin_to_net, i2c_sda_net, family=mcu_family, exclude={p.pin_number for p in pins if _pin_role(p) in {"en", "boot"}}
        )
        if not i2c_sda_assigned:
            raise EdaCliError(
                f"MCU {des} 无法在安全 GPIO 池中分配 I2C SDA（{mcu_family or '未知家族'}），"
                "请显式指定 pin_bindings。",
                code="SYNTH_MCU_GPIO_EXHAUSTED",
            )

    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={
            "gnd": True,
            "power_in": True,
            "en": any(_pin_role(p) == "en" for p in pins),
        },
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)
    rec, pins = _shift_component_right_for_left_margin(
        ctx,
        device=dev,
        designator=des,
        rec=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        x0=x0,
        page_name=zone.page_name,
        role="mcu_core",
        category="ic",
    )
    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    bbox = pins_bounding_box(pins)
    col1_x = snap_grid(max(bbox[2] + 170.0, x0 + 440.0), MAJOR_GRID)
    r10k_dev = ctx.resolver.resolve_resistor(10_000.0, footprint="0603", preferred_lcsc="C25804")
    c100n_dev = ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=vdd_v, preferred_lcsc="C14663")
    c10u_dev = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=vdd_v, preferred_lcsc="C19702")

    # Reset RC totem-pole (10kΩ + 100nF with real T-junction)
    if has_reset:
        place_and_wire_reset_rc(
            ctx.eda,
            ctx.handle,
            res_dev=r10k_dev,
            res_des=ctx.des_alloc.claim(prefix="R"),
            cap_dev=c100n_dev,
            cap_des=ctx.des_alloc.claim(prefix="C"),
            x=col1_x,
            mid_y=snap_grid(y0 + 230.0, MAJOR_GRID),
            signal_net=reset_net,
            rail_net=vdd_rail,
            gnd_net=gnd,
            graph=ctx.graph,
            block_id=block.block_id,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )

    # Boot strapping resistor (pull-down for STM32 BOOT0, pull-up for ESP32 IO0/GPIO0)
    if has_boot:
        top_net, bot_net = (boot_net, gnd) if is_stm_like else (vdd_rail, boot_net)
        place_and_wire_vertical_resistor(
            ctx.eda,
            ctx.handle,
            device=r10k_dev,
            designator=ctx.des_alloc.claim(prefix="R"),
            x=col1_x,
            y=snap_grid(y0 + 70.0, MAJOR_GRID),
            top_net=top_net,
            bot_net=bot_net,
            graph=ctx.graph,
            role="mcu_boot_strap",
            block_id=block.block_id,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )

    # MCU VDD decoupling bank (10uF + 100nF) shares a single 3V3 top bus.
    col2_x = snap_grid(col1_x + 50.0, MAJOR_GRID)
    place_and_wire_cap_bank(
        ctx.eda,
        ctx.handle,
        devices=[c10u_dev, c100n_dev],
        designators=[ctx.des_alloc.claim(prefix="C"), ctx.des_alloc.claim(prefix="C")],
        x=col2_x,
        y=snap_grid(y0 + 230.0, MAJOR_GRID),
        rail_net=vdd_rail,
        ground_net=gnd,
        graph=ctx.graph,
        roles=["mcu_bulk_cap", "mcu_hf_cap"],
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=snap_grid(col2_x + 110.0, MAJOR_GRID), center_y=cy, block_id=block.block_id, page_name=zone.page_name)

    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_usb_uart_bridge(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    # Keep the IC in the upper band so the crystal sandwich below (crystal at y0+160,
    # load caps at y0+60 and their downward GND flags) stays inside the zone frame.
    cy = snap_grid(y0 + 270.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    vdd_rail = str(block.params.get("vdd_rail") or "3V3")
    vdd_v = ctx.rail_voltage(vdd_rail, 3.3)
    usb_dp = str(block.params.get("usb_dp_net") or "USB_DP")
    usb_dm = str(block.params.get("usb_dm_net") or "USB_DM")
    # Deterministic UART crossover: MCU_TX -> Bridge RXD, MCU_RX -> Bridge TXD (prevents R2_UART_TX_TO_TX!)
    mcu_tx = str(block.params.get("mcu_tx_net") or "MCU_UART_TX")
    mcu_rx = str(block.params.get("mcu_rx_net") or "MCU_UART_RX")

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="U")
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 320.0,
        y=cy,
        page_name=zone.page_name,
        role="usb_uart_bridge",
        block_id=block.block_id,
        category="ic",
    )
    ctx.graph.register_component(rec)

    pin_to_net: dict[str, str] = {}
    v3_pin: PinGeometry | None = None
    xi_pin: PinGeometry | None = None
    xo_pin: PinGeometry | None = None
    r232_pin: PinGeometry | None = None
    xi_net = str(block.params.get("crystal_xi_net") or f"{block.block_id.upper()}_XI")
    xo_net = str(block.params.get("crystal_xo_net") or f"{block.block_id.upper()}_XO")
    v3_net = f"{block.block_id.upper()}_V3"
    r232_net = f"{block.block_id.upper()}_R232"
    for p in pins:
        pname = _norm_pin(p.pin_name)
        if pname in _GND_PIN_EXACT or "GND" in pname:
            pin_to_net[p.pin_number] = gnd
        elif pname in {"V3"}:
            v3_pin = p
        elif pname in _ROLE_TOKEN_SETS["xi"] or pname in {"OSCI", "XIN"}:
            pin_to_net[p.pin_number] = xi_net
            xi_pin = p
        elif pname in _ROLE_TOKEN_SETS["xo"] or pname in {"OSCO", "XOUT"}:
            pin_to_net[p.pin_number] = xo_net
            xo_pin = p
        elif pname in _ROLE_TOKEN_SETS["r232"]:
            pin_to_net[p.pin_number] = r232_net
            r232_pin = p
        elif pname in _PWR_IN_PIN_EXACT or "VCC" in pname or "VDD" in pname:
            pin_to_net[p.pin_number] = vdd_rail
        elif pname in _USB_DP_EXACT or "UD+" in pname:
            pin_to_net[p.pin_number] = usb_dp
        elif pname in _USB_DM_EXACT or "UD-" in pname:
            pin_to_net[p.pin_number] = usb_dm
        elif pname in _TX_PIN_EXACT:
            # Bridge TXD connects to MCU RX!
            pin_to_net[p.pin_number] = mcu_rx
        elif pname in _RX_PIN_EXACT:
            # Bridge RXD connects to MCU TX!
            pin_to_net[p.pin_number] = mcu_tx

    if (xi_pin is None) != (xo_pin is None):
        available = ", ".join(f"{p.pin_number}:{p.pin_name}" for p in pins)
        raise EdaCliError(
            f"USB-UART 桥 {des} 只找到 XI/XO 之一，无法自动配置晶振。真实引脚 = [{available}]。",
            code="SYNTH_CRYSTAL_PINS_UNKNOWN",
        )
    has_crystal_pins = xi_pin is not None and xo_pin is not None
    if v3_pin is not None:
        # CH340 family: 5V mode decouples V3 with 100nF; 3.3V mode ties V3 to VCC.
        pin_to_net[v3_pin.pin_number] = v3_net if vdd_v >= 4.5 else vdd_rail

    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={
            "gnd": True,
            "power_in": True,
            "dp": True,
            "dm": True,
            "tx": True,
            "rx": True,
            "v3": v3_pin is not None,
            "xi": has_crystal_pins,
            "xo": has_crystal_pins,
            "r232": r232_pin is not None,
        },
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)
    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    bbox = pins_bounding_box(pins)
    cap_x = snap_grid(max(bbox[2] + 150.0, x0 + 380.0), MAJOR_GRID)
    c100n = ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=vdd_v, preferred_lcsc="C14663")
    place_and_wire_vertical_cap(
        ctx.eda, ctx.handle, device=c100n, designator=ctx.des_alloc.claim(prefix="C"),
        x=cap_x, y=cy, rail_net=vdd_rail, ground_net=gnd, graph=ctx.graph,
        role="bridge_decoupling_cap", block_id=block.block_id, page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    shelf_x = cap_x
    # Non-power auxiliary bridge caps (V3/R232) use long left-side NetLabel stubs; put them on
    # a second row below the decoupling cap so each stub stays clear of neighboring caps/flags.
    aux_y = snap_grid(cy - 110.0, MAJOR_GRID)
    aux_slot = 0
    if v3_pin is not None and vdd_v >= 4.5:
        aux_x = snap_grid(cap_x + aux_slot * 140.0, MAJOR_GRID)
        aux_slot += 1
        shelf_x = aux_x
        place_and_wire_vertical_cap(
            ctx.eda, ctx.handle, device=c100n, designator=ctx.des_alloc.claim(prefix="C"),
            x=aux_x, y=aux_y, rail_net=v3_net, ground_net=gnd, graph=ctx.graph,
            role="bridge_v3_cap", block_id=block.block_id, page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )
    if r232_pin is not None:
        aux_x = snap_grid(cap_x + aux_slot * 140.0, MAJOR_GRID)
        aux_slot += 1
        shelf_x = aux_x
        place_and_wire_vertical_cap(
            ctx.eda, ctx.handle, device=c100n, designator=ctx.des_alloc.claim(prefix="C"),
            x=aux_x, y=aux_y, rail_net=r232_net, ground_net=gnd, graph=ctx.graph,
            role="bridge_r232_cap", block_id=block.block_id, page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )

    if has_crystal_pins:
        freq_hz = float(block.params.get("crystal_hz") or 12_000_000.0)
        load_pf = float(block.params.get("crystal_load_pf") or 22.0)
        crystal_dev = ctx.resolver.resolve_crystal(
            frequency_hz=freq_hz,
            preferred_lcsc=str(block.params.get("crystal_lcsc") or ""),
        )
        load_cap = ctx.resolver.resolve_crystal_load_cap(load_pf * 1e-12, footprint="0603")
        place_and_wire_crystal_sandwich(
            ctx.eda,
            ctx.handle,
            crystal_device=crystal_dev,
            crystal_designator=ctx.des_alloc.claim(prefix="Y"),
            x=snap_grid(x0 + 150.0, MAJOR_GRID),
            y=snap_grid(y0 + 160.0, MAJOR_GRID),
            net_a=xi_net,
            net_b=xo_net,
            ground_net=gnd,
            graph=ctx.graph,
            load_cap_device=load_cap,
            load_cap_designator_a=ctx.des_alloc.claim(prefix="C"),
            load_cap_designator_b=ctx.des_alloc.claim(prefix="C"),
            block_id=block.block_id,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )

    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=shelf_x + 90.0, center_y=cy, block_id=block.block_id, page_name=zone.page_name)

    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_i2c_peripheral(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    vdd_rail = str(block.params.get("vdd_rail") or "3V3")
    vdd_v = ctx.rail_voltage(vdd_rail, 3.3)
    scl_net = str(block.params.get("scl_net") or "I2C_SCL")
    sda_net = str(block.params.get("sda_net") or "I2C_SDA")
    add_pullups = bool(block.params.get("add_pullups", True))
    pullup_ohms = float(block.params.get("pullup_ohms") or 4_700.0)

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="U")
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 120.0,
        y=cy,
        page_name=zone.page_name,
        role="i2c_peripheral",
        block_id=block.block_id,
        category="ic",
    )
    ctx.graph.register_component(rec)

    pin_to_net: dict[str, str] = {}
    for p in pins:
        pname = _norm_pin(p.pin_name)
        if pname in _GND_PIN_EXACT or pname in {"A0", "A1", "A2", "WP", "ADDR", "SDO"} or "GND" in pname or "VSS" in pname:
            pin_to_net[p.pin_number] = gnd
        elif pname in _PWR_IN_PIN_EXACT or "VCC" in pname or "VDD" in pname:
            pin_to_net[p.pin_number] = vdd_rail
        elif pname in _SCL_PIN_EXACT or "SCL" in pname:
            pin_to_net[p.pin_number] = scl_net
        elif pname in _SDA_PIN_EXACT or "SDA" in pname:
            pin_to_net[p.pin_number] = sda_net
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={"gnd": True, "power_in": True, "scl": True, "sda": True},
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)

    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    bbox = pins_bounding_box(pins)
    next_x = snap_grid(max(bbox[2] + 90.0, x0 + 240.0), MAJOR_GRID)
    c100n = ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=vdd_v, preferred_lcsc="C14663")
    place_and_wire_vertical_cap(
        ctx.eda, ctx.handle, device=c100n, designator=ctx.des_alloc.claim(prefix="C"),
        x=next_x, y=cy, rail_net=vdd_rail, ground_net=gnd, graph=ctx.graph,
        role="i2c_decoupling_cap", block_id=block.block_id, page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    next_x += 90.0

    # Idempotent bus-level I2C pull-ups (never duplicates pull-ups across sibling sensors on the same bus)
    if add_pullups:
        r_pu_dev = ctx.resolver.resolve_resistor(pullup_ohms, footprint="0603", preferred_lcsc="C23162" if abs(pullup_ohms - 4700.0) < 100 else "")
        for sig_net in (scl_net, sda_net):
            key = sig_net.upper()
            if key in ctx.pulled_i2c_nets:
                continue
            ctx.pulled_i2c_nets.add(key)
            place_and_wire_vertical_resistor(
                ctx.eda,
                ctx.handle,
                device=r_pu_dev,
                designator=ctx.des_alloc.claim(prefix="R"),
                x=next_x,
                y=cy,
                top_net=vdd_rail,
                bot_net=sig_net,
                graph=ctx.graph,
                role="i2c_pullup",
                block_id=block.block_id,
                page_name=zone.page_name,
                geometry_sink=_geo(ctx, block.block_id),
            )
            next_x += max(90.0, signal_stub_length(sig_net) + 30.0)

    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=next_x, center_y=cy, block_id=block.block_id, page_name=zone.page_name)

    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_generic_ic_module(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    vdd_rail = str(block.params.get("vdd_rail") or "3V3")
    vdd_v = ctx.rail_voltage(vdd_rail, 3.3)
    add_decoupling = bool(block.params.get("add_decoupling", True))
    learn_ds = bool(block.params.get("learn_datasheet", ctx.resolver.llm_client is not None))

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="U")
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 180.0,
        y=cy,
        page_name=zone.page_name,
        role="generic_ic",
        block_id=block.block_id,
        category="ic",
    )
    ctx.graph.register_component(rec)

    app_card: ChipApplicationCard | None = None
    if learn_ds:
        _spec, app_card = ctx.resolver.resolve_chip_spec(
            dev,
            designator=des,
            learn_application=True,
            symbol_pin_names=[p.pin_name for p in pins if p.pin_name],
        )

    pin_to_net: dict[str, str] = {}
    # 1. Apply Datasheet ApplicationCard pin-role hints when bound to real symbol pins
    if app_card is not None:
        role_by_pin = {_norm_pin(pr.pin_name): pr for pr in app_card.pin_roles if pr.pin_name}
        for p in pins:
            pr = role_by_pin.get(_norm_pin(p.pin_name))
            if pr is None:
                continue
            if pr.role == "ground":
                pin_to_net[p.pin_number] = gnd
            elif pr.role == "power_in":
                pin_to_net[p.pin_number] = vdd_rail
            elif pr.role == "i2c_scl":
                pin_to_net[p.pin_number] = str(block.params.get("scl_net") or "I2C_SCL")
            elif pr.role == "i2c_sda":
                pin_to_net[p.pin_number] = str(block.params.get("sda_net") or "I2C_SDA")
            elif pr.role == "enable":
                pin_to_net[p.pin_number] = str(block.params.get("en_net") or vdd_rail)

    # 2. Deterministic pin-name fallback for standard power/ground rails
    for p in pins:
        if p.pin_number in pin_to_net:
            continue
        pname = _norm_pin(p.pin_name)
        if pname in _GND_PIN_EXACT or "GND" in pname or "VSS" in pname:
            pin_to_net[p.pin_number] = gnd
        elif pname in _PWR_IN_PIN_EXACT or "VCC" in pname or "VDD" in pname:
            pin_to_net[p.pin_number] = vdd_rail

    # 3. Explicit DSL pin_bindings always win
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    has_gnd_pin = any(_pin_role(p) == "gnd" for p in pins)
    has_power_pin = any(_pin_role(p) == "power_in" for p in pins)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={"gnd": has_gnd_pin, "power_in": has_power_pin},
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)

    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    bbox = pins_bounding_box(pins)
    next_x = snap_grid(max(bbox[2] + 130.0, x0 + 360.0), MAJOR_GRID)
    if add_decoupling and any(n == vdd_rail for n in pin_to_net.values()):
        c100n = ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=vdd_v, preferred_lcsc="C14663")
        place_and_wire_vertical_cap(
            ctx.eda, ctx.handle, device=c100n, designator=ctx.des_alloc.claim(prefix="C"),
            x=next_x, y=cy, rail_net=vdd_rail, ground_net=gnd, graph=ctx.graph,
            role="ic_decoupling_cap", block_id=block.block_id, page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )
        next_x += 70.0

    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=next_x, center_y=cy, block_id=block.block_id, page_name=zone.page_name)

    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_header_io(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="J")
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 130.0,
        y=snap_grid(cy - 20.0, MAJOR_GRID),
        page_name=zone.page_name,
        role="header_io",
        block_id=block.block_id,
        category="connector",
    )
    ctx.graph.register_component(rec)

    pin_to_net: dict[str, str] = {}
    signals = block.params.get("signals") or []
    if isinstance(signals, list) and signals:
        ordered_pins = sorted(
            pins,
            key=lambda p: (int(p.pin_number) if p.pin_number.isdigit() else 9999, p.pin_number),
        )
        if len(signals) > len(ordered_pins):
            raise EdaCliError(
                f"模块 {block.block_id} ({des}) 提供 {len(signals)} 个信号，但排针符号只有 "
                f"{len(ordered_pins)} 个引脚；拒绝静默丢弃多余信号。",
                code="SYNTH_HEADER_SIGNAL_OVERFLOW",
            )
        for p, sig in zip(ordered_pins, signals, strict=False):
            sig_s = str(sig or "").strip()
            if sig_s:
                pin_to_net[p.pin_number] = sig_s
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)
    rec, pins = _shift_component_right_for_left_margin(
        ctx,
        device=dev,
        designator=des,
        rec=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        x0=x0,
        page_name=zone.page_name,
        role="header_io",
        category="connector",
    )

    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_liion_charger(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    """TP4056-style single-cell Li-ion charger with PROG resistor and BAT/VIN bulk caps."""
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    vin_rail = str(block.params.get("vin_rail") or "VBUS")
    vin_v = ctx.rail_voltage(vin_rail, 5.0)
    bat_net = str(block.params.get("bat_net") or "VBAT")
    charge_ma = float(block.params.get("charge_current_ma") or 500.0)
    if charge_ma > 1000.0 + 1e-6:
        raise EdaCliError(
            f"模块 {block.block_id}: TP4056 充电电流 {charge_ma:g}mA 超过 1000mA 上限。",
            code="SYNTH_CHARGER_CURRENT_EXCEEDS_MAX",
        )
    prog_net = str(block.params.get("prog_net") or f"{block.block_id.upper()}_PROG")

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="U")
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 170.0,
        y=cy,
        page_name=zone.page_name,
        role="liion_charger",
        block_id=block.block_id,
        category="ic",
    )
    ctx.graph.register_component(rec)

    pin_to_net: dict[str, str] = {}
    for p in pins:
        role = _pin_role(p)
        if role == "gnd" or role == "temp":
            pin_to_net[p.pin_number] = gnd
        elif role == "power_in":
            pin_to_net[p.pin_number] = vin_rail
        elif role == "bat":
            pin_to_net[p.pin_number] = bat_net
        elif role == "prog":
            pin_to_net[p.pin_number] = prog_net
        elif role == "ce":
            pin_to_net[p.pin_number] = vin_rail
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={
            "gnd": True,
            "power_in": True,
            "bat": True,
            "prog": True,
            "ce": any(_pin_role(p) == "ce" for p in pins),
            "temp": any(_pin_role(p) == "temp" for p in pins),
        },
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)
    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    bbox = pins_bounding_box(pins)
    base_x = snap_grid(max(bbox[2] + 110.0, x0 + 350.0), MAJOR_GRID)
    r_prog_ohms = 1200.0 / max(charge_ma / 1000.0, 0.05)
    r_prog = ctx.resolver.resolve_resistor(r_prog_ohms, footprint="0603")
    place_and_wire_vertical_resistor(
        ctx.eda,
        ctx.handle,
        device=r_prog,
        designator=ctx.des_alloc.claim(prefix="R"),
        x=base_x,
        y=cy,
        top_net=prog_net,
        bot_net=gnd,
        graph=ctx.graph,
        role="charger_prog_resistor",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    c_in = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=vin_v, preferred_lcsc="C19702")
    c_bat = ctx.resolver.resolve_capacitor(10e-6, rail_voltage_v=4.2, preferred_lcsc="C19702")
    place_and_wire_vertical_cap(
        ctx.eda,
        ctx.handle,
        device=c_in,
        designator=ctx.des_alloc.claim(prefix="C"),
        x=base_x + 70.0,
        y=cy,
        rail_net=vin_rail,
        ground_net=gnd,
        graph=ctx.graph,
        role="charger_vin_cap",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    place_and_wire_vertical_cap(
        ctx.eda,
        ctx.handle,
        device=c_bat,
        designator=ctx.des_alloc.claim(prefix="C"),
        x=base_x + 140.0,
        y=cy,
        rail_net=bat_net,
        ground_net=gnd,
        graph=ctx.graph,
        role="charger_bat_cap",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=base_x + 210.0, center_y=cy, block_id=block.block_id, page_name=zone.page_name)
    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_mosfet_driver(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    """Low-side N-MOSFET switch with gate series resistor, gate pull-down and optional flyback."""
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    control_net = str(block.params.get("control_net") or f"{block.block_id.upper()}_CTRL")
    drain_net = str(block.params.get("drain_net") or f"{block.block_id.upper()}_DRAIN")
    source_net = str(block.params.get("source_net") or gnd)
    gate_net = str(block.params.get("gate_net") or f"{block.block_id.upper()}_GATE")
    gate_ohms = float(block.params.get("gate_resistor_ohms") or 100.0)
    pulldown_ohms = float(block.params.get("pulldown_ohms") or 10_000.0)
    add_flyback = bool(block.params.get("add_flyback", False))
    load_rail = str(block.params.get("load_rail") or "")

    dev = ctx.resolver.resolve_primary_device(block)
    des = ctx.des_alloc.claim(block.designator_hint, prefix="Q")
    rec, pins = place_component_grid_aligned(
        ctx.eda,
        ctx.handle,
        device=dev,
        designator=des,
        x=x0 + 160.0,
        y=cy,
        page_name=zone.page_name,
        role="mosfet_driver",
        block_id=block.block_id,
        category="transistor",
    )
    ctx.graph.register_component(rec)

    pin_to_net: dict[str, str] = {}
    for p in pins:
        role = _pin_role(p)
        if role == "gate":
            pin_to_net[p.pin_number] = gate_net
        elif role == "drain":
            pin_to_net[p.pin_number] = drain_net
        elif role == "source":
            pin_to_net[p.pin_number] = source_net
    _apply_explicit_bindings(pins, block.pin_bindings, pin_to_net)
    _enforce_required_roles(
        designator=des,
        pins=pins,
        pin_to_net=pin_to_net,
        roles={"gate": True, "drain": True, "source": True},
        block_id=block.block_id,
    )
    _finalize_block_pins(ctx, block, rec, pins, pin_to_net)
    route_ic_pins_zero_crossing(
        ctx.eda,
        ctx.handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=ctx.graph,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )

    bbox = pins_bounding_box(pins)
    base_x = snap_grid(max(bbox[2] + 100.0, x0 + 280.0), MAJOR_GRID)
    gate_pin = next((p for p in pins if _pin_role(p) == "gate"), None)
    gate_y = gate_pin.y if gate_pin is not None else cy
    r_gate = ctx.resolver.resolve_resistor(gate_ohms, footprint="0603")
    place_and_wire_horizontal_series(
        ctx.eda,
        ctx.handle,
        device=r_gate,
        designator=ctx.des_alloc.claim(prefix="R"),
        x=base_x,
        y=gate_y,
        left_net=control_net,
        right_net=gate_net,
        graph=ctx.graph,
        role="mosfet_gate_resistor",
        category="resistor",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    r_pd = ctx.resolver.resolve_resistor(pulldown_ohms, footprint="0603")
    place_and_wire_vertical_resistor(
        ctx.eda,
        ctx.handle,
        device=r_pd,
        designator=ctx.des_alloc.claim(prefix="R"),
        x=base_x + 180.0,
        y=cy,
        top_net=gate_net,
        bot_net=source_net,
        graph=ctx.graph,
        role="mosfet_gate_pulldown",
        block_id=block.block_id,
        page_name=zone.page_name,
        geometry_sink=_geo(ctx, block.block_id),
    )
    if add_flyback:
        if not load_rail:
            raise EdaCliError(
                f"模块 {block.block_id}: add_flyback=True 时必须提供 load_rail 以确定续流二极管阴极电源。",
                code="SYNTH_FLYBACK_RAIL_MISSING",
            )
        diode = ctx.resolver.resolve_diode()
        place_and_wire_freewheel_diode(
            ctx.eda,
            ctx.handle,
            device=diode,
            designator=ctx.des_alloc.claim(prefix="D"),
            x=base_x + 260.0,
            y=cy,
            anode_net=drain_net,
            cathode_net=load_rail,
            graph=ctx.graph,
            block_id=block.block_id,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )
    if block.extra_passives:
        _place_extra_passives(ctx, block.extra_passives, zone=zone, start_x=base_x + 340.0, center_y=cy, block_id=block.block_id, page_name=zone.page_name)
    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_button_bank(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    """Tactile button bank with same-pole protection, pull-ups and optional debounce caps."""
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    cy = snap_grid((y0 + y1) / 2.0, MAJOR_GRID)
    gnd = ctx.spec.ground_net
    raw_buttons = block.params.get("buttons")
    signal_nets: list[str] = []
    if isinstance(raw_buttons, str) and raw_buttons.strip():
        signal_nets = [raw_buttons.strip()]
    elif isinstance(raw_buttons, int) and raw_buttons > 0:
        signal_nets = [f"{block.block_id.upper()}_BTN{i + 1}" for i in range(raw_buttons)]
    elif isinstance(raw_buttons, list):
        for idx, item in enumerate(raw_buttons):
            if isinstance(item, dict):
                net = str(item.get("signal_net") or item.get("net") or "").strip()
            else:
                net = str(item or "").strip()
            signal_nets.append(net or f"{block.block_id.upper()}_BTN{idx + 1}")
    if not signal_nets:
        signal_nets = [str(block.params.get("signal_net") or f"{block.block_id.upper()}_BTN1")]

    add_pullup = bool(block.params.get("add_pullup", True))
    add_debounce = bool(block.params.get("add_debounce_cap", True))
    pullup_ohms = float(block.params.get("pullup_ohms") or 10_000.0)
    rail = _default_power_rail(ctx)
    device = ctx.resolver.resolve_primary_device(block)
    debounce_dev = (
        ctx.resolver.resolve_capacitor(100e-9, rail_voltage_v=ctx.rail_voltage(rail, 3.3), preferred_lcsc="C14663")
        if add_debounce
        else None
    )
    r_pu = ctx.resolver.resolve_resistor(pullup_ohms, footprint="0603") if add_pullup else None

    for idx, sig in enumerate(signal_nets):
        btn_x = snap_grid(x0 + 140.0 + idx * 200.0, MAJOR_GRID)
        place_and_wire_tactile_button(
            ctx.eda,
            ctx.handle,
            device=device,
            designator=ctx.des_alloc.claim(prefix="SW"),
            x=btn_x,
            y=cy,
            net_a=sig,
            net_b=gnd,
            graph=ctx.graph,
            block_id=block.block_id,
            page_name=zone.page_name,
            debounce_cap_device=debounce_dev,
            debounce_cap_designator=ctx.des_alloc.claim(prefix="C") if add_debounce else "",
            geometry_sink=_geo(ctx, block.block_id),
        )
        if r_pu is not None:
            place_and_wire_vertical_resistor(
                ctx.eda,
                ctx.handle,
                device=r_pu,
                designator=ctx.des_alloc.claim(prefix="R"),
                x=btn_x + 130.0,
                y=cy,
                top_net=rail,
                bot_net=sig,
                graph=ctx.graph,
                role="button_pullup",
                block_id=block.block_id,
                page_name=zone.page_name,
                geometry_sink=_geo(ctx, block.block_id),
            )
    if block.extra_passives:
        _place_extra_passives(
            ctx,
            block.extra_passives,
            zone=zone,
            start_x=snap_grid(x0 + 160.0 + len(signal_nets) * 200.0, MAJOR_GRID),
            center_y=cy,
            block_id=block.block_id,
            page_name=zone.page_name,
        )
    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


def _synth_custom_subcircuit(ctx: SynthesisContext, block: FunctionalBlockSpec) -> AllocatedZone:
    """Coordinate-free custom mini-netlist: local `sub_parts` + `nets` + per-pin no-connect."""
    zone = _allocate_block_zone(ctx, block)
    x0, y0, x1, y1 = zone.rect
    sub_parts = block.params.get("sub_parts")
    nets = block.params.get("nets")
    if not isinstance(sub_parts, list) or not sub_parts:
        raise EdaCliError(
            f"模块 {block.block_id}: custom_subcircuit 需要 params.sub_parts 列表。",
            code="SYNTH_CUSTOM_SUBPARTS_MISSING",
        )
    if not isinstance(nets, list) or not nets:
        raise EdaCliError(
            f"模块 {block.block_id}: custom_subcircuit 需要 params.nets 列表（每项 name + pins）。",
            code="SYNTH_CUSTOM_NETS_MISSING",
        )

    placed: dict[str, tuple[PlacedComponentRecord, list[PinGeometry]]] = {}
    for idx, part in enumerate(sub_parts):
        if not isinstance(part, dict):
            raise EdaCliError(
                f"模块 {block.block_id}: sub_parts[{idx}] 必须是对象（ref + lcsc/part_query）。",
                code="SYNTH_CUSTOM_SUBPART_INVALID",
            )
        ref = str(part.get("ref") or part.get("refdes") or "").strip().upper()
        if not ref:
            raise EdaCliError(
                f"模块 {block.block_id}: sub_parts[{idx}] 缺少唯一 ref。",
                code="SYNTH_CUSTOM_SUBPART_INVALID",
            )
        if ref in placed:
            raise EdaCliError(
                f"模块 {block.block_id}: sub_parts 中 ref={ref} 重复。",
                code="SYNTH_CUSTOM_SUBPART_INVALID",
            )
        lcsc = str(part.get("lcsc") or part.get("lcsc_id") or "").strip()
        query = str(part.get("part_query") or part.get("query") or "").strip()
        if lcsc:
            dev = ctx.resolver.get_by_lcsc(lcsc)
        elif query:
            dev = ctx.resolver.search_best_device(query)
        else:
            raise EdaCliError(
                f"模块 {block.block_id}: sub_parts {ref} 需要 lcsc 或 part_query。",
                code="SYNTH_CUSTOM_SUBPART_INVALID",
            )
        prefix = str(part.get("designator_prefix") or ref[0] or "U").upper()[:2]
        des = ctx.des_alloc.claim(str(part.get("designator") or ref), prefix=prefix)
        row, col = divmod(idx, 3)
        px = snap_grid(x0 + 150.0 + col * 150.0, MAJOR_GRID)
        py = snap_grid(y0 + 190.0 - row * 130.0, MAJOR_GRID)
        rec, pins = place_component_grid_aligned(
            ctx.eda,
            ctx.handle,
            device=dev,
            designator=des,
            x=px,
            y=py,
            page_name=zone.page_name,
            role="custom_subpart",
            block_id=block.block_id,
            category=str(part.get("category") or ""),
        )
        ctx.graph.register_component(rec)
        placed[ref] = (rec, pins)

    def _match_pin(rec: PlacedComponentRecord, pins: list[PinGeometry], token: str) -> PinGeometry:
        tok = token.strip()
        for p in pins:
            if p.pin_number.strip().upper() == tok.upper() or _norm_pin(p.pin_name) == _norm_pin(tok):
                return p
        raise EdaCliError(
            f"模块 {block.block_id}: 自定义网络引用了 {rec.designator} 不存在的引脚 {token!r}。"
            f"真实引脚 = [{', '.join(f'{p.pin_number}:{p.pin_name}' for p in pins)}]",
            code="SYNTH_CUSTOM_NET_UNMATCHED",
        )

    part_pin_nets: dict[str, dict[str, str]] = {ref: {} for ref in placed}
    for idx, net in enumerate(nets):
        if not isinstance(net, dict):
            raise EdaCliError(
                f"模块 {block.block_id}: nets[{idx}] 必须是对象（name + pins）。",
                code="SYNTH_CUSTOM_NET_INVALID",
            )
        net_name = str(net.get("name") or net.get("net") or "").strip()
        endpoints = net.get("pins") or net.get("connections") or []
        if not net_name or not isinstance(endpoints, list) or not endpoints:
            raise EdaCliError(
                f"模块 {block.block_id}: nets[{idx}] 需要非空 name 和 pins 列表。",
                code="SYNTH_CUSTOM_NET_INVALID",
            )
        for ep in endpoints:
            text = str(ep).strip()
            ref_part, sep, pin_tok = text.partition(".")
            if not sep:
                ref_part, sep, pin_tok = text.partition(":")
            ref_key = ref_part.strip().upper()
            if not sep or ref_key not in placed or not pin_tok.strip():
                raise EdaCliError(
                    f"模块 {block.block_id}: 网络 {net_name} 的端点 {text!r} 必须写成 REF.PIN。",
                    code="SYNTH_CUSTOM_NET_UNMATCHED",
                )
            rec, pins = placed[ref_key]
            pin = _match_pin(rec, pins, pin_tok)
            if pin.pin_number in part_pin_nets[ref_key]:
                raise EdaCliError(
                    f"模块 {block.block_id}: 引脚 {ref_key}.{pin_tok} 同时属于多个网络，已拒绝。",
                    code="SYNTH_CUSTOM_PIN_CONFLICT",
                )
            part_pin_nets[ref_key][pin.pin_number] = net_name

    for ref, (rec, pins) in placed.items():
        pin_to_net = part_pin_nets[ref]
        route_ic_pins_zero_crossing(
            ctx.eda,
            ctx.handle,
            comp_record=rec,
            pins=pins,
            pin_to_net=pin_to_net,
            graph=ctx.graph,
            page_name=zone.page_name,
            geometry_sink=_geo(ctx, block.block_id),
        )
        for p in pins:
            if p.pin_number not in pin_to_net:
                ctx.graph.expect_no_connect(
                    designator=rec.designator,
                    pin_number=p.pin_number,
                    pin_name=p.pin_name,
                    block_id=block.block_id,
                )
    if block.extra_passives:
        _place_extra_passives(
            ctx,
            block.extra_passives,
            zone=zone,
            start_x=snap_grid(x1 - 200.0, MAJOR_GRID),
            center_y=snap_grid(y0 + 100.0, MAJOR_GRID),
            block_id=block.block_id,
            page_name=zone.page_name,
        )
    _draw_zone_frame(ctx, zone, block.display_title, block_id=block.block_id, subtitle=block.display_subtitle)
    return zone


_BLOCK_DISPATCH = {
    BlockKind.USBC_POWER_IN: _synth_usbc_power_in,
    BlockKind.BUCK_REGULATOR: _synth_buck_regulator,
    BlockKind.LDO_REGULATOR: _synth_ldo_regulator,
    BlockKind.MCU_CORE: _synth_mcu_core,
    BlockKind.USB_UART_BRIDGE: _synth_usb_uart_bridge,
    BlockKind.I2C_PERIPHERAL: _synth_i2c_peripheral,
    BlockKind.GENERIC_IC_MODULE: _synth_generic_ic_module,
    BlockKind.HEADER_IO: _synth_header_io,
    BlockKind.LIION_CHARGER: _synth_liion_charger,
    BlockKind.MOSFET_DRIVER: _synth_mosfet_driver,
    BlockKind.BUTTON_BANK: _synth_button_bank,
    BlockKind.CUSTOM_SUBCIRCUIT: _synth_custom_subcircuit,
}


def synthesize_functional_block(ctx: SynthesisContext, block: FunctionalBlockSpec) -> Rect:
    """Dispatch and synthesize one FunctionalBlockSpec, returning its allocated zone Rect."""
    fn = _BLOCK_DISPATCH.get(block.kind)
    if fn is None:
        raise ValueError(f"Unsupported BlockKind: {block.kind}")
    zone = fn(ctx, block)
    return zone.rect
