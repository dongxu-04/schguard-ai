"""Rebuild examples/case01..case05 with native JLCEDA Power/Ground NetFlags and senior-grade schematic layout.

Preserves 100% of original component designators, LCSC IDs, net topologies, READMEs, and datasheets,
while replacing text Power/Ground NetLabels with native Power/Ground symbols, vertical passives,
real T-junctions / rail trunks via `add_canvas_wires`, and zero-crossing routing.
"""

from __future__ import annotations

import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from schguard.core import ChipKnowledgeStore, build_ir_from_netlist, load_esch2_overlays
from schguard.core.rules import run_audit
from schguard.eco.layout import (
    FINE_GRID,
    MAJOR_GRID,
    attach_net_endpoint,
    classify_net_flag,
    signal_stub_length,
    snap_grid,
    wire_vertical_decoupling_cap,
)
from schguard.eda import EdaClient, PinGeometry, SessionHandle

REPO_ROOT = Path(__file__).resolve().parent.parent
MINIMAL_TEMPLATE = REPO_ROOT / "tests" / "fixtures" / "minimal_board"
EXAMPLES_ROOT = REPO_ROOT / "examples"


def _pins_by_num(eda: EdaClient, h: SessionHandle, primitive_id: str) -> dict[str, PinGeometry]:
    return {p.pin_number.upper(): p for p in eda.get_pin_geometry(h, primitive_id)}


def _wire_shared_rail_trunk(
    eda: EdaClient,
    h: SessionHandle,
    pins: list[PinGeometry],
    *,
    net: str,
    side: str,
    offset: float = 20.0,
    extend: float = 15.0,
) -> None:
    """Connect multiple same-side pins of an IC/connector to a single Power or Ground symbol via canvas wires."""
    ordered = sorted(pins, key=lambda p: p.y, reverse=True)
    flag = classify_net_flag(net) or "Ground"
    ref_x = ordered[0].x
    trunk_x = snap_grid(ref_x - offset if side == "left" else ref_x + offset, FINE_GRID)
    top_y = ordered[0].y
    bot_y = ordered[-1].y

    segments: list[list[list[float]]] = [[[p.x, p.y], [trunk_x, p.y]] for p in ordered]
    if flag == "Power":
        flag_y = snap_grid(top_y + extend, FINE_GRID)
        segments.append([[trunk_x, flag_y], [trunk_x, bot_y]])
        eda.add_canvas_wires(h, segments=segments)
        eda.add_net_flag(h, flag_type="Power", net=net, x=trunk_x, y=flag_y, rotation=0)
    else:
        flag_y = snap_grid(bot_y - extend, FINE_GRID)
        segments.append([[trunk_x, top_y], [trunk_x, flag_y]])
        eda.add_canvas_wires(h, segments=segments)
        eda.add_net_flag(h, flag_type=flag, net=net, x=trunk_x, y=flag_y, rotation=0)


def _wire_l_power(
    eda: EdaClient,
    h: SessionHandle,
    pin: PinGeometry,
    *,
    net: str,
    dx: float,
    up_to_y: float,
) -> None:
    """Route a horizontal pin outward by `dx` and UP to `up_to_y`, terminating in an upright Power NetFlag."""
    mx = snap_grid(pin.x + dx, FINE_GRID)
    ey = snap_grid(up_to_y, FINE_GRID)
    eda.add_wire(h, points=[[pin.x, pin.y], [mx, pin.y], [mx, ey]])
    eda.add_net_flag(h, flag_type="Power", net=net, x=mx, y=ey, rotation=0)


def _wire_l_ground(
    eda: EdaClient,
    h: SessionHandle,
    pin: PinGeometry,
    *,
    net: str = "GND",
    dx: float,
    down_to_y: float,
) -> None:
    """Route a horizontal pin outward by `dx` and DOWN to `down_to_y`, terminating in a downward Ground NetFlag."""
    mx = snap_grid(pin.x + dx, FINE_GRID)
    ey = snap_grid(down_to_y, FINE_GRID)
    eda.add_wire(h, points=[[pin.x, pin.y], [mx, pin.y], [mx, ey]])
    eda.add_net_flag(h, flag_type="Ground", net=net, x=mx, y=ey, rotation=0)


def _wire_side_ground(
    eda: EdaClient,
    h: SessionHandle,
    pin: PinGeometry,
    *,
    net: str = "GND",
    side: str,
    offset: float = 20.0,
) -> None:
    """Attach a horizontal sideways Ground symbol (`rotation=270` left / `90` right) to avoid vertical collisions."""
    mx = snap_grid(pin.x - offset if side == "left" else pin.x + offset, FINE_GRID)
    rot = 270 if side == "left" else 90
    eda.add_wire(h, points=[[pin.x, pin.y], [mx, pin.y]])
    eda.add_net_flag(h, flag_type="Ground", net=net, x=mx, y=pin.y, rotation=rot)


def _wire_signal_stub(
    eda: EdaClient,
    h: SessionHandle,
    pin: PinGeometry,
    *,
    net: str,
    side: str,
    length: float | None = None,
    label_offset: float = 10.0,
) -> None:
    """Draw a straight horizontal signal stub from exact `(pin.x, pin.y)` with underlined NetLabel."""
    stub = length if length is not None else signal_stub_length(net)
    if side == "left":
        ex = snap_grid(pin.x - stub, MAJOR_GRID)
        eda.add_wire(h, points=[[pin.x, pin.y], [ex, pin.y]])
        eda.add_net_label(h, x=ex, y=pin.y, net=net, rotation=0)
    else:
        ex = snap_grid(pin.x + stub, MAJOR_GRID)
        eda.add_wire(h, points=[[pin.x, pin.y], [ex, pin.y]])
        eda.add_net_label(h, x=snap_grid(pin.x + label_offset, FINE_GRID), y=pin.y, net=net, rotation=0)


def _place_vertical_resistor(
    eda: EdaClient,
    h: SessionHandle,
    *,
    lcsc: str,
    designator: str,
    x: float,
    y: float,
    top_net: str,
    bot_net: str,
) -> dict[str, Any]:
    dev = eda.get_device_by_lcsc(h, lcsc)
    placed = eda.add_component(h, library_uuid=dev.library_uuid, name=dev.name, x=x, y=y, rotation=90, designator=designator)
    pins = sorted(eda.get_pin_geometry(h, placed["primitiveId"]), key=lambda p: p.y, reverse=True)
    attach_net_endpoint(eda, h, pin_x=pins[0].x, pin_y=pins[0].y, net_name=top_net, direction="up")
    attach_net_endpoint(eda, h, pin_x=pins[1].x, pin_y=pins[1].y, net_name=bot_net, direction="down")
    return placed


def _place_vertical_divider_ladder(
    eda: EdaClient,
    h: SessionHandle,
    *,
    r_top_lcsc: str,
    r_top_des: str,
    r_bot_lcsc: str,
    r_bot_des: str,
    x: float,
    mid_y: float,
    top_rail: str,
    fb_net: str,
    gnd_net: str = "GND",
    direct_left_pin: PinGeometry | None = None,
) -> None:
    """Place a textbook vertical voltage divider ladder with a real JLCEDA red junction dot."""
    d_top = eda.get_device_by_lcsc(h, r_top_lcsc)
    d_bot = eda.get_device_by_lcsc(h, r_bot_lcsc)
    p_top = eda.add_component(h, library_uuid=d_top.library_uuid, name=d_top.name, x=x, y=mid_y + 40.0, rotation=90, designator=r_top_des)
    p_bot = eda.add_component(h, library_uuid=d_bot.library_uuid, name=d_bot.name, x=x, y=mid_y - 40.0, rotation=90, designator=r_bot_des)

    tpins = sorted(eda.get_pin_geometry(h, p_top["primitiveId"]), key=lambda p: p.y, reverse=True)
    bpins = sorted(eda.get_pin_geometry(h, p_bot["primitiveId"]), key=lambda p: p.y, reverse=True)

    # Top Power symbol & Bottom Ground symbol
    attach_net_endpoint(eda, h, pin_x=tpins[0].x, pin_y=tpins[0].y, net_name=top_rail, direction="up")
    attach_net_endpoint(eda, h, pin_x=bpins[1].x, pin_y=bpins[1].y, net_name=gnd_net, direction="down")

    # Real canvas T-junction connecting R_top.bot <-> R_bot.top <-> FB horizontal branch
    cx = float(tpins[1].x)
    tby = float(tpins[1].y)
    bty = float(bpins[0].y)
    if direct_left_pin is not None and abs(direct_left_pin.y - mid_y) < 1e-3:
        eda.add_canvas_wires(
            h,
            segments=[
                [[cx, tby], [cx, bty]],
                [[direct_left_pin.x, direct_left_pin.y], [cx, mid_y]],
            ],
        )
        lx = snap_grid((direct_left_pin.x + cx) / 2.0 - 25.0, MAJOR_GRID)
        eda.add_net_label(h, x=lx, y=mid_y, net=fb_net, rotation=0)
    else:
        stub = signal_stub_length(fb_net)
        ex = snap_grid(cx - stub, MAJOR_GRID)
        eda.add_canvas_wires(
            h,
            segments=[
                [[cx, tby], [cx, bty]],
                [[cx, mid_y], [ex, mid_y]],
            ],
        )
        eda.add_net_label(h, x=ex, y=mid_y, net=fb_net, rotation=0)


def _place_vertical_cap(
    eda: EdaClient,
    h: SessionHandle,
    *,
    lcsc: str,
    designator: str,
    x: float,
    y: float,
    top_rail: str,
    gnd_net: str = "GND",
) -> None:
    dev = eda.get_device_by_lcsc(h, lcsc)
    placed = eda.add_component(h, library_uuid=dev.library_uuid, name=dev.name, x=x, y=y, rotation=90, designator=designator)
    wire_vertical_decoupling_cap(eda, h, primitive_id=placed["primitiveId"], rail_net=top_rail, ground_net=gnd_net)


def _prepare_fresh_project(case_name: str, scratch_root: Path) -> Path:
    dst = scratch_root / case_name
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(MINIMAL_TEMPLATE, dst)
    old_idx = dst / "minimal_board.eprj3"
    new_idx = dst / f"{case_name}.eprj3"
    old_idx.rename(new_idx)
    orig_dir = EXAMPLES_ROOT / case_name
    for keep in ("README.md", "datasheets"):
        src_item = orig_dir / keep
        if src_item.is_file():
            shutil.copy2(src_item, dst / keep)
        elif src_item.is_dir():
            shutil.copytree(src_item, dst / keep)
    return new_idx


# ----------------------------------------------------------------------
# Case Builders (Zero-Crossing, Native Power/Ground NetFlags, Clean Grids)
# ----------------------------------------------------------------------


def _build_case01(eda: EdaClient, h: SessionHandle) -> None:
    # J1: USB Type-C 16-pin on left, mirrored so electrical pins face RIGHT (left->right signal flow!)
    d_j1 = eda.get_device_by_lcsc(h, "C2765186")
    p_j1 = eda.add_component(h, library_uuid=d_j1.library_uuid, name=d_j1.name, x=220.0, y=560.0, mirror=True, designator="J1")
    jp = _pins_by_num(eda, h, p_j1["primitiveId"])

    # Left shield pins (13, 14) -> shared vertical GND trunk
    _wire_shared_rail_trunk(eda, h, [jp["13"], jp["14"]], net="GND", side="left", offset=20.0, extend=15.0)
    # Right electrical pins: zero crossings!
    _wire_side_ground(eda, h, jp["A1B12"], net="GND", side="right", offset=20.0)
    _wire_l_power(eda, h, jp["A4B9"], net="VBUS", dx=65.0, up_to_y=jp["A1B12"].y + 20.0)
    _wire_signal_stub(eda, h, jp["A5"], net="USB_CC1", side="right", length=70.0)
    _wire_signal_stub(eda, h, jp["B5"], net="USB_CC2", side="right", length=70.0)
    _wire_l_power(eda, h, jp["B4A9"], net="VBUS", dx=105.0, up_to_y=jp["B5"].y + 20.0)
    _wire_l_ground(eda, h, jp["B1A12"], net="GND", dx=25.0, down_to_y=jp["B1A12"].y - 15.0)

    # U1: AT24C256 I2C EEPROM on right half (missing SCL/SDA pull-ups -> R2)
    d_u1 = eda.get_device_by_lcsc(h, "C6482")
    p_u1 = eda.add_component(h, library_uuid=d_u1.library_uuid, name=d_u1.name, x=720.0, y=560.0, designator="U1")
    up = _pins_by_num(eda, h, p_u1["primitiveId"])
    _wire_shared_rail_trunk(eda, h, [up["1"], up["2"], up["3"], up["4"]], net="GND", side="left", offset=20.0, extend=15.0)
    _wire_l_power(eda, h, up["8"], net="3V3", dx=25.0, up_to_y=up["8"].y + 15.0)
    _wire_side_ground(eda, h, up["7"], net="GND", side="right", offset=15.0)
    # Offset SCL/SDA text start to +35 so it never touches pin 7's sideways GND symbol at +15..+27
    _wire_signal_stub(eda, h, up["6"], net="I2C_SCL", side="right", length=90.0, label_offset=35.0)
    _wire_signal_stub(eda, h, up["5"], net="I2C_SDA", side="right", length=90.0, label_offset=35.0)

    # C1: Extended 100nF vertical decoupling cap cleanly beside U1
    _place_vertical_cap(eda, h, lcsc="C1591", designator="C1", x=600.0, y=560.0, top_rail="3V3", gnd_net="GND")

    # R1 & R2: Extended pull-up passives neatly aligned in lower-left zone (strictly outside A4 Title Block!)
    _place_vertical_resistor(eda, h, lcsc="C98220", designator="R1", x=220.0, y=320.0, top_net="3V3", bot_net="LED_DRIVE")
    _place_vertical_resistor(eda, h, lcsc="C22548", designator="R2", x=360.0, y=320.0, top_net="VBUS", bot_net="PWR_IND")


def _build_case02(eda: EdaClient, h: SessionHandle) -> None:
    # U1: SY8113 Buck converter at y=575 -> FB pin (dy=-15) sits on exact 10-grid y=560!
    d_u1 = eda.get_device_by_lcsc(h, "C78989")
    p_u1 = eda.add_component(h, library_uuid=d_u1.library_uuid, name=d_u1.name, x=300.0, y=575.0, designator="U1")
    up = _pins_by_num(eda, h, p_u1["primitiveId"])

    # Left: GND (middle) sideways at offset=20; IN & EN (12V) outer trunk at offset=65 -> ZERO crossings!
    _wire_side_ground(eda, h, up["2"], net="GND", side="left", offset=20.0)
    _wire_shared_rail_trunk(eda, h, [up["5"], up["4"]], net="12V", side="left", offset=65.0, extend=15.0)
    # Right: LX -> BUCK_SW stub; FB -> directly wired into R1/R2 vertical divider midpoint!
    _wire_signal_stub(eda, h, up["6"], net="BUCK_SW", side="right", length=70.0)
    _place_vertical_divider_ladder(
        eda,
        h,
        r_top_lcsc="C25803",
        r_top_des="R1",
        r_bot_lcsc="C25804",
        r_bot_des="R2",
        x=500.0,
        mid_y=560.0,
        top_rail="3V3",
        fb_net="BUCK_FB",
        gnd_net="GND",
        direct_left_pin=up["3"],
    )

    # U2: AMS1117-3.3 with VBAT (3.7V) -> 3V3_AUX insufficient dropout
    d_u2 = eda.get_device_by_lcsc(h, "C6186")
    p_u2 = eda.add_component(h, library_uuid=d_u2.library_uuid, name=d_u2.name, x=300.0, y=320.0, designator="U2")
    lp = _pins_by_num(eda, h, p_u2["primitiveId"])
    _wire_side_ground(eda, h, lp["1"], net="GND", side="left", offset=20.0)
    _wire_l_power(eda, h, lp["2"], net="3V3_AUX", dx=-65.0, up_to_y=lp["1"].y + 20.0)
    _wire_l_power(eda, h, lp["3"], net="VBAT", dx=-115.0, up_to_y=lp["1"].y + 20.0)
    _wire_l_power(eda, h, lp["4"], net="3V3_AUX", dx=25.0, up_to_y=lp["4"].y + 25.0)


def _build_case03(eda: EdaClient, h: SessionHandle) -> None:
    # U1: ESP32-S3-WROOM-1 (missing EN RC, floating BOOT GPIO0, UART TX-to-TX conflict)
    d_u1 = eda.get_device_by_lcsc(h, "C2913202")
    p_u1 = eda.add_component(h, library_uuid=d_u1.library_uuid, name=d_u1.name, x=340.0, y=500.0, designator="U1")
    up = _pins_by_num(eda, h, p_u1["primitiveId"])
    _wire_side_ground(eda, h, up["1"], net="GND", side="left", offset=20.0)
    _wire_l_power(eda, h, up["2"], net="3V3", dx=-65.0, up_to_y=up["1"].y + 20.0)
    _wire_signal_stub(eda, h, up["3"], net="MCU_EN", side="left", length=60.0)
    # Join pins 41 & 40 on right and exit sideways RIGHT at pin 40 so GND never drops onto TXD0 (pin 37)
    tx_r = snap_grid(up["40"].x + 20.0, FINE_GRID)
    eda.add_canvas_wires(
        h,
        segments=[
            [[up["41"].x, up["41"].y], [tx_r, up["41"].y]],
            [[up["40"].x, up["40"].y], [tx_r + 15.0, up["40"].y]],
            [[tx_r, up["41"].y], [tx_r, up["40"].y]],
        ],
    )
    eda.add_net_flag(h, flag_type="Ground", net="GND", x=tx_r + 15.0, y=up["40"].y, rotation=90)
    _wire_signal_stub(eda, h, up["37"], net="UART_BAD_TX", side="right", length=90.0)

    # U2: CH340G USB-UART bridge
    d_u2 = eda.get_device_by_lcsc(h, "C14267")
    p_u2 = eda.add_component(h, library_uuid=d_u2.library_uuid, name=d_u2.name, x=840.0, y=540.0, designator="U2")
    cp = _pins_by_num(eda, h, p_u2["primitiveId"])
    _wire_side_ground(eda, h, cp["1"], net="GND", side="left", offset=20.0)
    _wire_signal_stub(eda, h, cp["2"], net="UART_BAD_TX", side="left", length=90.0)
    _wire_l_power(eda, h, cp["4"], net="3V3", dx=-120.0, up_to_y=cp["1"].y + 20.0)
    _wire_l_power(eda, h, cp["16"], net="3V3", dx=25.0, up_to_y=cp["16"].y + 20.0)

    # R10 (locked in case03 prompt) & R11 (replaceable Extended Part), well above A4 Title Block
    _place_vertical_resistor(eda, h, lcsc="C98220", designator="R10", x=720.0, y=320.0, top_net="3V3", bot_net="LED_NET")
    _place_vertical_resistor(eda, h, lcsc="C22548", designator="R11", x=880.0, y=320.0, top_net="3V3", bot_net="STAT_LED")


def _build_case04(eda: EdaClient, h: SessionHandle) -> None:
    # U1 (3.3V domain) <-> U2 (5V domain) cross-voltage-domain conflict
    d_u1 = eda.get_device_by_lcsc(h, "C6482")
    p_u1 = eda.add_component(h, library_uuid=d_u1.library_uuid, name=d_u1.name, x=280.0, y=560.0, designator="U1")
    up1 = _pins_by_num(eda, h, p_u1["primitiveId"])
    _wire_shared_rail_trunk(eda, h, [up1["1"], up1["2"], up1["3"], up1["4"]], net="GND", side="left", offset=20.0, extend=15.0)
    _wire_l_power(eda, h, up1["8"], net="3V3", dx=25.0, up_to_y=up1["8"].y + 15.0)
    _wire_signal_stub(eda, h, up1["7"], net="CROSS_DOMAIN_SIG", side="right", length=120.0)

    d_u2 = eda.get_device_by_lcsc(h, "C18164493")
    p_u2 = eda.add_component(h, library_uuid=d_u2.library_uuid, name=d_u2.name, x=720.0, y=560.0, designator="U2")
    up2 = _pins_by_num(eda, h, p_u2["primitiveId"])
    _wire_l_ground(eda, h, up2["8"], net="GND", dx=-25.0, down_to_y=up2["8"].y - 15.0)
    _wire_l_power(eda, h, up2["16"], net="5V", dx=25.0, up_to_y=up2["16"].y + 15.0)
    _wire_signal_stub(eda, h, up2["14"], net="CROSS_DOMAIN_SIG", side="right", length=120.0)

    # R1: 0.1% 25ppm precision resistor (protected by R5 precision gate)
    _place_vertical_resistor(eda, h, lcsc="C5123581", designator="R1", x=280.0, y=320.0, top_net="3V3", bot_net="VREF_SENSE")


def _build_case05(eda: EdaClient, h: SessionHandle) -> None:
    # U1: TPS54332DDAR at y=525 -> VSENSE (dy=-5) sits at exact 10-grid y=520!
    d_u1 = eda.get_device_by_lcsc(h, "C41312")
    p_u1 = eda.add_component(h, library_uuid=d_u1.library_uuid, name=d_u1.name, x=340.0, y=525.0, designator="U1")
    up = _pins_by_num(eda, h, p_u1["primitiveId"])
    _wire_shared_rail_trunk(eda, h, [up["2"], up["3"]], net="12V", side="left", offset=25.0, extend=15.0)
    _wire_signal_stub(eda, h, up["5"], net="BUCK_FB", side="left", length=65.0)
    _wire_l_power(eda, h, up["8"], net="3V3", dx=-100.0, up_to_y=up["5"].y + 15.0)
    _wire_shared_rail_trunk(eda, h, [up["7"], up["9"]], net="GND", side="left", offset=25.0, extend=15.0)

    _place_vertical_divider_ladder(
        eda,
        h,
        r_top_lcsc="C25819",
        r_top_des="R1",
        r_bot_lcsc="C25804",
        r_bot_des="R2",
        x=600.0,
        mid_y=520.0,
        top_rail="3V3",
        fb_net="BUCK_FB",
        gnd_net="GND",
    )
    _place_vertical_cap(eda, h, lcsc="C19702", designator="C1", x=760.0, y=520.0, top_rail="3V3", gnd_net="GND")


def _build_case06(eda: EdaClient, h: SessionHandle) -> None:
    # U1: LMR33630ADDA (TI 3.8V-36V 3A Buck, VFB=1.0V, NOT in curated table).
    # Placed at (345, 525) so all 8 side pins land on exact 10-mil grid coordinates.
    d_u1 = eda.get_device_by_lcsc(h, "C2866787")
    p_u1 = eda.add_component(h, library_uuid=d_u1.library_uuid, name=d_u1.name, x=345.0, y=525.0, designator="U1")
    up = _pins_by_num(eda, h, p_u1["primitiveId"])

    # Left side: PIN 1 (PGND) -> horizontal GND; PIN 2 (VIN) + PIN 3 (EN) -> shared 12V trunk
    _wire_side_ground(eda, h, up["1"], net="GND", side="left", offset=20.0)
    _wire_shared_rail_trunk(eda, h, [up["2"], up["3"]], net="12V", side="left", offset=40.0, extend=20.0)
    # Bottom EP (PIN 9) -> vertical GND
    attach_net_endpoint(eda, h, pin_x=up["9"].x, pin_y=up["9"].y, net_name="GND", direction="down")
    # Right side: PIN 8 (SW) -> 5V rail; PIN 5 (FB) -> direct horizontal wire into R1/R2 divider T-junction
    _wire_l_power(eda, h, up["8"], net="5V", dx=40.0, up_to_y=up["8"].y + 20.0)

    _place_vertical_divider_ladder(
        eda,
        h,
        r_top_lcsc="C25803",  # 100kΩ Basic Part -> 1.0 * (1 + 100/12) = 9.333V (+86.7%)
        r_top_des="R1",
        r_bot_lcsc="C22790",  # 12kΩ Basic Part (fix swaps R1 -> 47kΩ C25819 => 4.917V, -1.67%)
        r_bot_des="R2",
        x=600.0,
        mid_y=up["5"].y,
        top_rail="5V",
        fb_net="BUCK_FB",
        gnd_net="GND",
        direct_left_pin=up["5"],
    )
    _place_vertical_cap(eda, h, lcsc="C19702", designator="C1", x=760.0, y=up["5"].y, top_rail="5V", gnd_net="GND")


# Strict regression assertions per rebuilt example so a broken net can NEVER silently overwrite examples/
EXPECTED_RULES: dict[str, dict[str, int]] = {
    "case01_usbc_i2c_sensor": {
        "R1_USBC_CC_MISSING_PULLDOWN": 2,
        "R1_USBC_VBUS_NO_PROTECTION": 1,
        "R2_I2C_MISSING_PULLUP": 2,
        "R5_BOM_EXTENDED_TO_BASIC": 3,
    },
    "case02_dcdc_power_bug": {
        "R3_DCDC_FB_DIVIDER_ERROR": 1,
        "R3_LDO_DROPOUT_INSUFFICIENT": 1,
        "R3_POWER_MISSING_DECOUPLING": 2,
    },
    "case03_esp32_minsys_review": {
        "R2_UART_TX_TO_TX": 1,
        "R6_MCU_RESET_MISSING_PULLUP": 1,
        "R6_MCU_BOOT_FLOATING": 1,
        "R5_BOM_EXTENDED_TO_BASIC": 2,
    },
    "case04_conflict_and_rollback": {
        "R4_CROSS_VOLTAGE_DOMAIN_DIRECT": 1,
        "R5_BOM_PRECISION_PROTECTED": 1,
    },
    "case05_unknown_ic_datasheet": {
        "R3_DCDC_VREF_UNKNOWN": 1,
    },
    "case06_lmr33630_datasheet": {
        "R3_DCDC_VREF_UNKNOWN": 1,
    },
}

BUILDERS = [
    ("case01_usbc_i2c_sensor", _build_case01),
    ("case02_dcdc_power_bug", _build_case02),
    ("case03_esp32_minsys_review", _build_case03),
    ("case04_conflict_and_rollback", _build_case04),
    ("case05_unknown_ic_datasheet", _build_case05),
    ("case06_lmr33630_datasheet", _build_case06),
]


def main() -> None:
    import sys

    only = set(sys.argv[1:])
    eda = EdaClient()
    scratch = Path(tempfile.mkdtemp(prefix="schguard_rebuild_"))
    try:
        for case_name, builder in BUILDERS:
            if only and case_name not in only:
                continue
            idx = _prepare_fresh_project(case_name, scratch)
            proj_dir = idx.parent
            with eda.session(idx, headless=True) as h:
                builder(eda, h)
                eda.wait_dual_barriers(h)
                nl, drc, ov = eda.collect_baseline(h)
                elems = eda.get_elements_in_region(h)
                n_flags = sum(1 for e in elems if e.type == "NetFlag")
                rail_labels = [
                    e.net or e.text
                    for e in elems
                    if e.type == "NetLabel" and classify_net_flag(e.net or e.text) is not None
                ]
                n_offgrid = sum(1 for v in drc.violations if v.rule.upper() == "NETOBJECTONGRID")
                ir = build_ir_from_netlist(
                    nl,
                    project_name=case_name,
                    schematic_name=h.identity.schematic_name,
                    page_name=h.identity.page_name,
                    esch2_overlays=load_esch2_overlays(proj_dir),
                )
                rep = run_audit(
                    ir,
                    knowledge_store=ChipKnowledgeStore(),
                    drc_errors=drc.error_count,
                    drc_warnings=drc.warn_count,
                    overlap_count=ov.overlap_count,
                )
                esch2 = next((proj_dir / "sch").rglob("*.esch2"))
                fv = eda.format_validate(esch2)
                counts = Counter(f.rule_id for f in rep.findings)
                print(
                    f"[REBUILT] {case_name}: comps={len(ir.components)}, netflags={n_flags}, "
                    f"rail_labels={rail_labels}, drc_err={drc.error_count}, offgrid={n_offgrid}, "
                    f"ov={ov.overlap_count}, format_ok={fv.ok} ({fv.record_count} recs)"
                )
                print(f"          findings={dict(counts)}")
                for c in sorted(ir.components, key=lambda x: x.designator):
                    pstr = ", ".join(f"{k}={v.net}" for k, v in sorted(c.pins.items()) if v.net)
                    print(f"          {c.designator} ({c.lcsc_id}): {pstr}")

                assert drc.error_count == 0, f"{case_name} has DRC errors: {drc.violations}"
                assert n_offgrid == 0, f"{case_name} has NETOBJECTONGRID warnings: {drc.violations}"
                assert ov.overlap_count == 0, f"{case_name} has overlaps: {ov.overlaps}"
                assert fv.ok and fv.error_count == 0, f"{case_name} format validate failed: {fv.problems}"
                assert n_flags >= 4, f"{case_name} missing native Power/Ground NetFlags ({n_flags})"
                assert not rail_labels, f"{case_name} still has Power/Ground text NetLabels: {rail_labels}"

                for rule_id, exp_cnt in EXPECTED_RULES[case_name].items():
                    got = counts.get(rule_id, 0)
                    assert got >= exp_cnt, (
                        f"{case_name} missing expected finding {rule_id}: expected >={exp_cnt}, got {got} "
                        f"(all={dict(counts)})"
                    )

            target = EXAMPLES_ROOT / case_name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(proj_dir, target)
            print(f"  -> Installed cleanly to {target}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    main()
