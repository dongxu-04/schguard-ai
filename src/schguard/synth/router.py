"""Zero-crossing universal IC pin-escape router and reusable local circuit motif synthesizers."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from schguard.eco.layout import (
    FINE_GRID,
    MAJOR_GRID,
    Rect,
    attach_net_endpoint,
    classify_net_flag,
    signal_stub_length,
    snap_grid,
    wire_vertical_reset_rc_totem,
)
from schguard.eda import DeviceRecord, EdaClient, EdaCliError, PinGeometry, SessionHandle

from .placer import place_component_grid_aligned
from .spec import IntendedCircuitGraph, PlacedComponentRecord


def _record_wire_geometry(sink: list[Rect] | None, points: list[list[float]]) -> None:
    if sink is None or len(points) < 2:
        return
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    sink.append((min(xs), min(ys), max(xs), max(ys)))


def _record_flag_geometry(sink: list[Rect] | None, x: float, y: float) -> None:
    if sink is None:
        return
    sink.append((float(x) - 20.0, float(y) - 20.0, float(x) + 20.0, float(y) + 20.0))


def _record_label_geometry(
    sink: list[Rect] | None,
    x: float,
    y: float,
    net: str,
    *,
    width: float | None = None,
) -> None:
    if sink is None:
        return
    w = float(width) if width is not None else max(20.0, signal_stub_length(net))
    sink.append((float(x), float(y) - 10.0, float(x) + w, float(y) + 14.0))


def _record_vertical_endpoint_geometry(
    sink: list[Rect] | None,
    x: float,
    y: float,
    *,
    direction: str,
    stub: float = 10.0,
) -> None:
    if sink is None:
        return
    sign = 1.0 if direction == "up" else -1.0
    ey = snap_grid(float(y) + sign * stub, FINE_GRID)
    _record_wire_geometry(sink, [[float(x), float(y)], [float(x), ey]])
    _record_flag_geometry(sink, float(x), ey)


class _SourceDrawBatch:
    """Queues Source API wire/net_flag/net_label operations and flushes in 1 CLI invoke when supported."""

    def __init__(
        self,
        eda: EdaClient,
        handle: SessionHandle,
        page_name: str | None = None,
        geometry_sink: list[Rect] | None = None,
    ) -> None:
        self.eda = eda
        self.handle = handle
        self.page_name = page_name
        self.geometry_sink = geometry_sink
        self._ops: list[dict[str, Any]] = []

    def add_wire(self, *, points: list[list[float]], net: str | None = None) -> None:
        item: dict[str, Any] = {"op": "wire", "points": points}
        if net:
            item["net"] = net
        self._ops.append(item)
        _record_wire_geometry(self.geometry_sink, points)

    def add_net_flag(
        self,
        *,
        flag_type: str,
        net: str,
        x: float,
        y: float,
        rotation: int = 0,
        mirror: bool = False,
    ) -> None:
        self._ops.append(
            {
                "op": "net_flag",
                "flag_type": flag_type,
                "net": net,
                "x": float(x),
                "y": float(y),
                "rotation": int(rotation),
                "mirror": bool(mirror),
            }
        )
        _record_flag_geometry(self.geometry_sink, x, y)

    def add_net_label(self, *, x: float, y: float, net: str, rotation: int = 0) -> None:
        self._ops.append(
            {
                "op": "net_label",
                "x": float(x),
                "y": float(y),
                "net": net,
                "rotation": int(rotation),
            }
        )
        _record_label_geometry(self.geometry_sink, x, y, net)

    def flush(self) -> None:
        if not self._ops:
            return
        ops = self._ops
        self._ops = []
        if hasattr(self.eda, "batch_source_draw"):
            self.eda.batch_source_draw(self.handle, ops, page_name=self.page_name)
            return
        for op in ops:
            kind = op["op"]
            if kind == "wire":
                self.eda.add_wire(self.handle, points=op["points"], net=op.get("net"), page_name=self.page_name)
            elif kind == "net_flag":
                self.eda.add_net_flag(
                    self.handle,
                    flag_type=op["flag_type"],
                    net=op["net"],
                    x=op["x"],
                    y=op["y"],
                    rotation=op["rotation"],
                    mirror=op["mirror"],
                    page_name=self.page_name,
                )
            elif kind == "net_label":
                self.eda.add_net_label(
                    self.handle,
                    x=op["x"],
                    y=op["y"],
                    net=op["net"],
                    rotation=op["rotation"],
                    page_name=self.page_name,
                )


@dataclass(frozen=True)
class PinRouteTask:
    """Single pin-to-net routing assignment on an active component."""

    pin: PinGeometry
    net_name: str


def _norm_side(pin: PinGeometry, cx: float, cy: float) -> str:
    s = (pin.side or "").strip().lower()
    if s in {"left", "right", "top", "bottom"}:
        return s
    dx = pin.x - cx
    dy = pin.y - cy
    if abs(dx) >= abs(dy):
        return "right" if dx >= 0 else "left"
    return "top" if dy >= 0 else "bottom"


def wire_shared_rail_trunk(
    eda: EdaClient,
    handle: SessionHandle,
    pins: list[PinGeometry],
    *,
    net: str,
    side: str,
    offset: float = 20.0,
    extend: float = 20.0,
    page_name: str | None = None,
    batch: _SourceDrawBatch | None = None,
    geometry_sink: list[Rect] | None = None,
) -> float:
    """Connect multiple same-side pins to a single Power or Ground NetFlag via a vertical trunk.

    Returns the horizontal reach consumed outside the pins (`offset + 25.0`).
    """
    ordered = sorted(pins, key=lambda p: p.y, reverse=True)
    flag = classify_net_flag(net) or "Ground"
    ref_x = ordered[0].x
    trunk_x = snap_grid(ref_x - offset if side == "left" else ref_x + offset, MAJOR_GRID)
    if abs(trunk_x - ref_x) < 10.0:
        trunk_x = snap_grid(ref_x - offset if side == "left" else ref_x + offset, FINE_GRID)
    top_y = ordered[0].y
    bot_y = ordered[-1].y
    sink = geometry_sink or (batch.geometry_sink if batch is not None else None)

    segments: list[list[list[float]]] = [[[p.x, p.y], [trunk_x, p.y]] for p in ordered]
    if flag == "Power":
        flag_y = snap_grid(top_y + extend, MAJOR_GRID)
        if flag_y <= top_y:
            flag_y = snap_grid(top_y + extend, FINE_GRID)
        segments.append([[trunk_x, flag_y], [trunk_x, bot_y]])
        if len(ordered) > 1 and hasattr(eda, "add_canvas_wires"):
            if batch is not None:
                batch.flush()
            eda.add_canvas_wires(handle, segments=segments, page_name=page_name)
            for seg in segments:
                _record_wire_geometry(sink, seg)
        elif batch is not None:
            batch.add_wire(points=[[ordered[0].x, top_y], [trunk_x, top_y], [trunk_x, flag_y]])
        else:
            eda.add_wire(handle, points=[[ordered[0].x, top_y], [trunk_x, top_y], [trunk_x, flag_y]], page_name=page_name)
            _record_wire_geometry(sink, [[ordered[0].x, top_y], [trunk_x, top_y], [trunk_x, flag_y]])
        if batch is not None:
            batch.add_net_flag(flag_type="Power", net=net, x=trunk_x, y=flag_y, rotation=0)
        else:
            eda.add_net_flag(handle, flag_type="Power", net=net, x=trunk_x, y=flag_y, rotation=0, page_name=page_name)
            _record_flag_geometry(sink, trunk_x, flag_y)
    else:
        flag_y = snap_grid(bot_y - extend, MAJOR_GRID)
        if flag_y >= bot_y:
            flag_y = snap_grid(bot_y - extend, FINE_GRID)
        segments.append([[trunk_x, top_y], [trunk_x, flag_y]])
        if len(ordered) > 1 and hasattr(eda, "add_canvas_wires"):
            if batch is not None:
                batch.flush()
            eda.add_canvas_wires(handle, segments=segments, page_name=page_name)
            for seg in segments:
                _record_wire_geometry(sink, seg)
        elif batch is not None:
            batch.add_wire(points=[[ordered[0].x, bot_y], [trunk_x, bot_y], [trunk_x, flag_y]])
        else:
            eda.add_wire(handle, points=[[ordered[0].x, bot_y], [trunk_x, bot_y], [trunk_x, flag_y]], page_name=page_name)
            _record_wire_geometry(sink, [[ordered[0].x, bot_y], [trunk_x, bot_y], [trunk_x, flag_y]])
        if batch is not None:
            batch.add_net_flag(flag_type=flag, net=net, x=trunk_x, y=flag_y, rotation=0)
        else:
            eda.add_net_flag(handle, flag_type=flag, net=net, x=trunk_x, y=flag_y, rotation=0, page_name=page_name)
            _record_flag_geometry(sink, trunk_x, flag_y)
    return offset + 25.0


def wire_sideways_ground(
    eda: EdaClient,
    handle: SessionHandle,
    pin: PinGeometry,
    *,
    net: str = "GND",
    side: str,
    offset: float = 20.0,
    page_name: str | None = None,
    batch: _SourceDrawBatch | None = None,
    geometry_sink: list[Rect] | None = None,
) -> float:
    """Attach a horizontal sideways Ground NetFlag (`rotation=270` left / `90` right) staying inside its own lane."""
    flag = classify_net_flag(net) or "Ground"
    mx = snap_grid(pin.x - offset if side == "left" else pin.x + offset, MAJOR_GRID)
    if abs(mx - pin.x) < 10.0:
        mx = snap_grid(pin.x - offset if side == "left" else pin.x + offset, FINE_GRID)
    rot = 270 if side == "left" else 90
    sink = geometry_sink or (batch.geometry_sink if batch is not None else None)
    if batch is not None:
        batch.add_wire(points=[[pin.x, pin.y], [mx, pin.y]])
        batch.add_net_flag(flag_type=flag, net=net, x=mx, y=pin.y, rotation=rot)
    else:
        eda.add_wire(handle, points=[[pin.x, pin.y], [mx, pin.y]], page_name=page_name)
        eda.add_net_flag(handle, flag_type=flag, net=net, x=mx, y=pin.y, rotation=rot, page_name=page_name)
        _record_wire_geometry(sink, [[pin.x, pin.y], [mx, pin.y]])
        _record_flag_geometry(sink, mx, pin.y)
    return offset + 20.0


def wire_l_power(
    eda: EdaClient,
    handle: SessionHandle,
    pin: PinGeometry,
    *,
    net: str,
    side: str,
    offset: float,
    up_to_y: float,
    page_name: str | None = None,
    batch: _SourceDrawBatch | None = None,
    geometry_sink: list[Rect] | None = None,
) -> float:
    """Route a left/right pin outward by `offset` and UP to `up_to_y`, terminating in an upright Power NetFlag."""
    mx = snap_grid(pin.x - offset if side == "left" else pin.x + offset, MAJOR_GRID)
    if abs(mx - pin.x) < 10.0:
        mx = snap_grid(pin.x - offset if side == "left" else pin.x + offset, FINE_GRID)
    ey = snap_grid(up_to_y, MAJOR_GRID)
    if ey <= pin.y:
        ey = snap_grid(pin.y + 20.0, MAJOR_GRID)
    sink = geometry_sink or (batch.geometry_sink if batch is not None else None)
    if batch is not None:
        batch.add_wire(points=[[pin.x, pin.y], [mx, pin.y], [mx, ey]])
        batch.add_net_flag(flag_type="Power", net=net, x=mx, y=ey, rotation=0)
    else:
        eda.add_wire(handle, points=[[pin.x, pin.y], [mx, pin.y], [mx, ey]], page_name=page_name)
        eda.add_net_flag(handle, flag_type="Power", net=net, x=mx, y=ey, rotation=0, page_name=page_name)
        _record_wire_geometry(sink, [[pin.x, pin.y], [mx, pin.y], [mx, ey]])
        _record_flag_geometry(sink, mx, ey)
    return offset + 25.0


def _ceil_grid(value: float, step: float = MAJOR_GRID) -> float:
    return float(math.ceil((value - 1e-9) / step) * step)


def _signal_stub_length_for_side(
    net: str,
    side: str,
    *,
    label_offset: float = 20.0,
    min_length: float | None = None,
) -> float:
    base_stub = signal_stub_length(net)
    if side == "left":
        # Left-side labels sit to the right of the left wire tip; leave >= 20 units between
        # the label text end and the pin so it never intrudes into the component BBOX pad.
        needed = max(base_stub, len((net or "").strip()) * 6.8 + 20.0, min_length or 0.0, 40.0)
        return _ceil_grid(needed, MAJOR_GRID)
    needed = max(label_offset + base_stub, min_length or 0.0)
    return snap_grid(min(170.0, needed), MAJOR_GRID)


def _signal_stub_metrics(
    net: str,
    side: str,
    *,
    label_offset: float = 20.0,
    min_length: float | None = None,
) -> tuple[float, float]:
    """Return `(stub_length, outward_reach)` using the exact `wire_signal_stub` formulas."""
    stub = _signal_stub_length_for_side(net, side, label_offset=label_offset, min_length=min_length)
    return stub, stub + 10.0


def wire_signal_stub(
    eda: EdaClient,
    handle: SessionHandle,
    pin: PinGeometry,
    *,
    net: str,
    side: str,
    min_length: float | None = None,
    label_offset: float = 20.0,
    page_name: str | None = None,
    batch: _SourceDrawBatch | None = None,
    geometry_sink: list[Rect] | None = None,
) -> float:
    """Draw a straight horizontal signal stub from exact `(pin.x, pin.y)` with underlined NetLabel."""
    stub = _signal_stub_length_for_side(
        net, side, label_offset=label_offset, min_length=min_length
    )
    sink = geometry_sink or (batch.geometry_sink if batch is not None else None)
    if side == "left":
        ex = snap_grid(pin.x - stub, MAJOR_GRID)
        if batch is not None:
            batch.add_wire(points=[[pin.x, pin.y], [ex, pin.y]])
            batch.add_net_label(x=ex, y=pin.y, net=net, rotation=0)
        else:
            eda.add_wire(handle, points=[[pin.x, pin.y], [ex, pin.y]], page_name=page_name)
            eda.add_net_label(handle, x=ex, y=pin.y, net=net, rotation=0, page_name=page_name)
            _record_wire_geometry(sink, [[pin.x, pin.y], [ex, pin.y]])
            _record_label_geometry(sink, ex, pin.y, net)
    else:
        ex = snap_grid(pin.x + stub, MAJOR_GRID)
        lx = snap_grid(pin.x + label_offset, MAJOR_GRID)
        if batch is not None:
            batch.add_wire(points=[[pin.x, pin.y], [ex, pin.y]])
            batch.add_net_label(x=lx, y=pin.y, net=net, rotation=0)
        else:
            eda.add_wire(handle, points=[[pin.x, pin.y], [ex, pin.y]], page_name=page_name)
            eda.add_net_label(handle, x=lx, y=pin.y, net=net, rotation=0, page_name=page_name)
            _record_wire_geometry(sink, [[pin.x, pin.y], [ex, pin.y]])
            _record_label_geometry(sink, lx, pin.y, net)
    return stub + 10.0


def _group_contiguous_pins(tasks: list[PinRouteTask]) -> list[list[PinRouteTask]]:
    """Group adjacent same-side pins that share the exact same power/ground rail net."""
    if not tasks:
        return []
    groups: list[list[PinRouteTask]] = []
    cur: list[PinRouteTask] = [tasks[0]]
    cur_flag = classify_net_flag(tasks[0].net_name)
    for item in tasks[1:]:
        item_flag = classify_net_flag(item.net_name)
        if (
            cur_flag is not None
            and item_flag == cur_flag
            and item.net_name == cur[-1].net_name
            and abs(cur[-1].pin.y - item.pin.y) <= 35.0
        ):
            cur.append(item)
        else:
            groups.append(cur)
            cur = [item]
            cur_flag = item_flag
    groups.append(cur)
    return groups


_GROUND_FLAGS = {"Ground", "AnalogGround", "ProtectGround"}


@dataclass(frozen=True)
class SideReach:
    """Planned outward routing reach of one IC side (relative to its pin line)."""

    side: str
    max_reach: float = 0.0
    inner_reach: float = 0.0
    outer_power_nets: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoutingEnvelope:
    """Axis-aligned envelope of all wiring/labels/flags emitted for one routed component."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float
    left_reach: float = 0.0
    right_reach: float = 0.0
    top_reach: float = 0.0
    bottom_reach: float = 0.0


# Compatibility alias used by block synthesizers when querying right-side trunk coordinates.
RoutingBounds = RoutingEnvelope


@dataclass
class _SidePlan:
    side: str
    tasks: list[PinRouteTask]
    groups: list[list[PinRouteTask]]
    outer_power_nets: list[str]
    outer_power_pins: dict[str, list[PinRouteTask]]
    power_offsets: dict[str, float]
    lateral_flag_ys: list[float]
    max_inner_reach: float
    max_reach: float
    reach: SideReach = field(init=False)

    def __post_init__(self) -> None:
        self.reach = SideReach(
            side=self.side,
            max_reach=self.max_reach,
            inner_reach=self.max_inner_reach,
            outer_power_nets=tuple(self.outer_power_nets),
        )


def _plan_side(side: str, side_tasks: list[PinRouteTask]) -> _SidePlan:
    """Compute the deterministic inner/outer channel layout shared by routing and estimation."""
    groups = _group_contiguous_pins(side_tasks)
    group_flags = [classify_net_flag(grp[0].net_name) for grp in groups]

    power_group_counts: dict[str, int] = {}
    for grp, flag in zip(groups, group_flags, strict=True):
        if flag == "Power":
            net = grp[0].net_name
            power_group_counts[net] = power_group_counts.get(net, 0) + 1

    outer_power_nets: list[str] = []
    for idx, (grp, flag) in enumerate(zip(groups, group_flags, strict=True)):
        if flag != "Power":
            continue
        net = grp[0].net_name
        if power_group_counts.get(net, 0) >= 2 or idx > 0:
            if net not in outer_power_nets:
                outer_power_nets.append(net)

    outer_power_pins: dict[str, list[PinRouteTask]] = {}
    for net in outer_power_nets:
        outer_power_pins[net] = sorted(
            [t for t in side_tasks if t.net_name == net],
            key=lambda t: t.pin.y,
            reverse=True,
        )

    lateral_flag_ys: list[float] = []
    for idx, (grp, flag) in enumerate(zip(groups, group_flags, strict=True)):
        is_last = idx == len(groups) - 1
        if flag in _GROUND_FLAGS and not is_last:
            lateral_flag_ys.append(grp[-1].pin.y)

    max_inner_reach = 0.0
    for idx, (grp, flag) in enumerate(zip(groups, group_flags, strict=True)):
        net = grp[0].net_name
        is_last = idx == len(groups) - 1
        if flag == "Power":
            if net in outer_power_nets:
                continue
            # Single Power group at the topmost position stays in the compact inner lane.
            max_inner_reach = max(max_inner_reach, 45.0)
        elif flag in _GROUND_FLAGS:
            if is_last:
                max_inner_reach = max(max_inner_reach, 45.0)
            else:
                max_inner_reach = max(max_inner_reach, 55.0 if len(grp) > 1 else 40.0)
        else:
            for task in grp:
                lbl_off = 40.0 if (
                    side == "right"
                    and any(abs(task.pin.y - fy) <= 18.0 for fy in lateral_flag_ys)
                ) else 20.0
                _stub, reach = _signal_stub_metrics(
                    task.net_name, side, label_offset=lbl_off
                )
                max_inner_reach = max(max_inner_reach, reach)

    base_chan = max(30.0, max_inner_reach + 20.0)
    power_offsets: dict[str, float] = {}
    max_reach = max_inner_reach
    for k, net in enumerate(outer_power_nets):
        offset = snap_grid(base_chan + k * 30.0, MAJOR_GRID)
        power_offsets[net] = offset
        max_reach = max(max_reach, offset + 25.0)

    return _SidePlan(
        side=side,
        tasks=side_tasks,
        groups=groups,
        outer_power_nets=outer_power_nets,
        outer_power_pins=outer_power_pins,
        power_offsets=power_offsets,
        lateral_flag_ys=lateral_flag_ys,
        max_inner_reach=max_inner_reach,
        max_reach=max_reach,
    )


def _collect_pin_tasks(
    pins: list[PinGeometry],
    pin_to_net: dict[str, str],
    cx: float,
    cy: float,
    *,
    skip_pin_numbers: set[str] | None = None,
) -> dict[str, list[PinRouteTask]]:
    skipped = {s.strip().upper() for s in (skip_pin_numbers or set())}
    by_side: dict[str, list[PinRouteTask]] = {"left": [], "right": [], "top": [], "bottom": []}
    for p in pins:
        pnum_up = p.pin_number.strip().upper()
        if pnum_up in skipped:
            continue
        net = pin_to_net.get(p.pin_number) or pin_to_net.get(pnum_up) or ""
        net = net.strip()
        if not net:
            continue
        side = _norm_side(p, cx, cy)
        by_side[side].append(PinRouteTask(pin=p, net_name=net))
    return by_side


def estimate_ic_side_reaches(
    pins: list[PinGeometry],
    pin_to_net: dict[str, str],
    cx: float,
    cy: float,
    *,
    skip_pin_numbers: set[str] | None = None,
) -> dict[str, float]:
    """Return exact planned outward routing reach `{"left","right","top","bottom"}` per side."""
    by_side = _collect_pin_tasks(pins, pin_to_net, cx, cy, skip_pin_numbers=skip_pin_numbers)
    reaches: dict[str, float] = {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0}
    for side in ("left", "right"):
        side_tasks = sorted(by_side[side], key=lambda t: t.pin.y, reverse=True)
        if not side_tasks:
            continue
        reaches[side] = _plan_side(side, side_tasks).max_reach
    for side in ("top", "bottom"):
        vertical_reach = 0.0
        for task in by_side[side]:
            flag = classify_net_flag(task.net_name)
            # Power/Ground flag: 20-unit stub + symbol extent; signal label: 10-unit vertical leg.
            vertical_reach = max(vertical_reach, 45.0 if flag is not None else 24.0)
        reaches[side] = vertical_reach
    return reaches


def route_ic_pins_zero_crossing(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    comp_record: PlacedComponentRecord,
    pins: list[PinGeometry],
    pin_to_net: dict[str, str],
    graph: IntendedCircuitGraph,
    skip_pin_numbers: set[str] | None = None,
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> RoutingEnvelope:
    """Universal zero-crossing four-side pin-escape router for any JLCEDA IC or connector.

    Guarantees zero wire crossings by:
    - Merging contiguous same-rail Power/Ground pins into shared vertical trunks;
    - Merging every same-side occurrence of a repeated Power rail into ONE outer vertical trunk;
    - Terminating middle Ground pins as compact sideways Ground flags inside their own pin lane;
    - Placing right-side signal NetLabels at >= +20 (strictly outside the 15-unit bbox pad);
    - Returning an exact `RoutingEnvelope` for downstream placement/frame planning.
    """
    by_side = _collect_pin_tasks(pins, pin_to_net, comp_record.x, comp_record.y, skip_pin_numbers=skip_pin_numbers)

    for side in ("left", "right", "top", "bottom"):
        for task in by_side[side]:
            graph.expect_pin(
                designator=comp_record.designator,
                pin_number=task.pin.pin_number,
                pin_name=task.pin.pin_name,
                expected_net=task.net_name,
                block_id=comp_record.block_id,
            )

    if pins:
        env_min_x = min(p.x for p in pins)
        env_max_x = max(p.x for p in pins)
        env_min_y = min(p.y for p in pins)
        env_max_y = max(p.y for p in pins)
    else:
        env_min_x = env_max_x = comp_record.x
        env_min_y = env_max_y = comp_record.y

    def _include_point(x: float, y: float) -> None:
        nonlocal env_min_x, env_min_y, env_max_x, env_max_y
        env_min_x = min(env_min_x, float(x))
        env_max_x = max(env_max_x, float(x))
        env_min_y = min(env_min_y, float(y))
        env_max_y = max(env_max_y, float(y))

    def _include_label(x: float, y: float, net: str, width: float | None = None) -> None:
        w = float(width if width is not None else signal_stub_length(net))
        _include_point(x, y - 10.0)
        _include_point(x + w, y + 14.0)

    batch = _SourceDrawBatch(
        eda,
        handle,
        page_name=page_name,
        geometry_sink=geometry_sink,
    )

    # Top and bottom pins: direct vertical stubs
    for side, direction, sign in (("top", "up", 1.0), ("bottom", "down", -1.0)):
        for task in by_side[side]:
            batch.flush()
            px, py = float(task.pin.x), float(task.pin.y)
            flag = classify_net_flag(task.net_name)
            attach_net_endpoint(
                eda,
                handle,
                pin_x=task.pin.x,
                pin_y=task.pin.y,
                net_name=task.net_name,
                direction=direction,  # type: ignore[arg-type]
                page_name=page_name,
                power_stub=20.0,
            )
            if flag is not None:
                ey = snap_grid(py + sign * 20.0, FINE_GRID)
                _include_point(px, ey)
                _record_vertical_endpoint_geometry(
                    geometry_sink,
                    px,
                    py,
                    direction=direction,
                    stub=20.0,
                )
            else:
                stub = signal_stub_length(task.net_name)
                my = snap_grid(py + sign * 10.0, FINE_GRID)
                ex = snap_grid(px - stub, MAJOR_GRID)
                _include_point(px, my)
                _include_point(ex, my)
                _include_label(ex, my, task.net_name, width=stub)
                _record_wire_geometry(
                    geometry_sink, [[px, py], [px, my], [ex, my]]
                )
                _record_label_geometry(
                    geometry_sink, ex, my, task.net_name, width=stub
                )

    left_reach = 0.0
    right_reach = 0.0

    # Left and right sides: monotonic top-to-bottom zero-crossing channel allocation
    for side in ("left", "right"):
        side_tasks = sorted(by_side[side], key=lambda t: t.pin.y, reverse=True)
        if not side_tasks:
            continue
        plan = _plan_side(side, side_tasks)
        if side == "left":
            left_reach = plan.max_reach
        else:
            right_reach = plan.max_reach
        groups = plan.groups

        for idx, grp in enumerate(groups):
            net = grp[0].net_name
            flag = classify_net_flag(net)
            is_last = idx == len(groups) - 1
            grp_pins = [t.pin for t in grp]

            if flag == "Power":
                if net in plan.outer_power_nets:
                    continue
                wire_shared_rail_trunk(
                    eda,
                    handle,
                    grp_pins,
                    net=net,
                    side=side,
                    offset=20.0,
                    extend=20.0,
                    page_name=page_name,
                    batch=batch,
                )
                ordered = sorted(grp_pins, key=lambda p: p.y, reverse=True)
                tx = snap_grid(
                    ordered[0].x - 20.0 if side == "left" else ordered[0].x + 20.0,
                    MAJOR_GRID,
                )
                if abs(tx - ordered[0].x) < 10.0:
                    tx = snap_grid(
                        ordered[0].x - 20.0 if side == "left" else ordered[0].x + 20.0,
                        FINE_GRID,
                    )
                fy = snap_grid(ordered[0].y + 20.0, MAJOR_GRID)
                if fy <= ordered[0].y:
                    fy = snap_grid(ordered[0].y + 20.0, FINE_GRID)
                for p in ordered:
                    _include_point(p.x, p.y)
                    _include_point(tx, p.y)
                _include_point(tx, fy)
            elif flag in _GROUND_FLAGS:
                if is_last:
                    wire_shared_rail_trunk(
                        eda,
                        handle,
                        grp_pins,
                        net=net,
                        side=side,
                        offset=20.0,
                        extend=20.0,
                        page_name=page_name,
                        batch=batch,
                    )
                    ordered = sorted(grp_pins, key=lambda p: p.y, reverse=True)
                    tx = snap_grid(
                        ordered[0].x - 20.0 if side == "left" else ordered[0].x + 20.0,
                        MAJOR_GRID,
                    )
                    if abs(tx - ordered[0].x) < 10.0:
                        tx = snap_grid(
                            ordered[0].x - 20.0 if side == "left" else ordered[0].x + 20.0,
                            FINE_GRID,
                        )
                    fy = snap_grid(ordered[-1].y - 20.0, MAJOR_GRID)
                    if fy >= ordered[-1].y:
                        fy = snap_grid(ordered[-1].y - 20.0, FINE_GRID)
                    for p in ordered:
                        _include_point(p.x, p.y)
                        _include_point(tx, p.y)
                    _include_point(tx, fy)
                elif len(grp_pins) == 1:
                    wire_sideways_ground(
                        eda,
                        handle,
                        grp_pins[0],
                        net=net,
                        side=side,
                        offset=20.0,
                        page_name=page_name,
                        batch=batch,
                    )
                    mx = snap_grid(
                        grp_pins[0].x - 20.0 if side == "left" else grp_pins[0].x + 20.0,
                        MAJOR_GRID,
                    )
                    if abs(mx - grp_pins[0].x) < 10.0:
                        mx = snap_grid(
                            grp_pins[0].x - 20.0 if side == "left" else grp_pins[0].x + 20.0,
                            FINE_GRID,
                        )
                    _include_point(grp_pins[0].x, grp_pins[0].y)
                    _include_point(mx, grp_pins[0].y)
                else:
                    # Contiguous multi-pin middle GND block -> short vertical trunk + sideways flag
                    tx = snap_grid(
                        grp_pins[0].x - 20.0 if side == "left" else grp_pins[0].x + 20.0,
                        MAJOR_GRID,
                    )
                    exit_x = snap_grid(tx - 20.0 if side == "left" else tx + 20.0, MAJOR_GRID)
                    rot = 270 if side == "left" else 90
                    segs: list[list[list[float]]] = [[[p.x, p.y], [tx, p.y]] for p in grp_pins[:-1]]
                    segs.append([[grp_pins[-1].x, grp_pins[-1].y], [exit_x, grp_pins[-1].y]])
                    segs.append([[tx, grp_pins[0].y], [tx, grp_pins[-1].y]])
                    if hasattr(eda, "add_canvas_wires"):
                        batch.flush()
                        eda.add_canvas_wires(handle, segments=segs, page_name=page_name)
                        for seg in segs:
                            _record_wire_geometry(geometry_sink, seg)
                    else:
                        for seg in segs:
                            batch.add_wire(points=seg)
                    batch.add_net_flag(
                        flag_type=flag,
                        net=net,
                        x=exit_x,
                        y=grp_pins[-1].y,
                        rotation=rot,
                    )
                    for seg in segs:
                        for pt in seg:
                            _include_point(pt[0], pt[1])
                    _include_point(exit_x, grp_pins[-1].y)
            else:
                # Signal pin(s)
                for t in grp:
                    lbl_off = 20.0
                    if side == "right" and any(abs(t.pin.y - fy) <= 18.0 for fy in plan.lateral_flag_ys):
                        lbl_off = 40.0
                    wire_signal_stub(
                        eda,
                        handle,
                        t.pin,
                        net=t.net_name,
                        side=side,
                        label_offset=lbl_off,
                        page_name=page_name,
                        batch=batch,
                    )
                    stub, _reach = _signal_stub_metrics(t.net_name, side, label_offset=lbl_off)
                    base_w = signal_stub_length(t.net_name)
                    if side == "left":
                        ex = snap_grid(t.pin.x - stub, MAJOR_GRID)
                        _include_point(t.pin.x, t.pin.y)
                        _include_point(ex, t.pin.y)
                        _include_label(ex, t.pin.y, t.net_name, width=base_w)
                    else:
                        ex = snap_grid(t.pin.x + stub, MAJOR_GRID)
                        lx = snap_grid(t.pin.x + lbl_off, MAJOR_GRID)
                        _include_point(t.pin.x, t.pin.y)
                        _include_point(ex, t.pin.y)
                        _include_label(lx, t.pin.y, t.net_name, width=base_w)

        # Outer vertical trunks: one per unique repeated/non-first Power rail on this side.
        if plan.outer_power_nets:
            batch.flush()
            for net in plan.outer_power_nets:
                tasks_for_net = plan.outer_power_pins[net]
                pins_for_net = sorted(
                    [t.pin for t in tasks_for_net], key=lambda p: p.y, reverse=True
                )
                if not pins_for_net:
                    continue
                offset = plan.power_offsets[net]
                ref_x = (
                    min(p.x for p in pins_for_net)
                    if side == "left"
                    else max(p.x for p in pins_for_net)
                )
                trunk_x = snap_grid(
                    ref_x - offset if side == "left" else ref_x + offset,
                    MAJOR_GRID,
                )
                if abs(trunk_x - ref_x) < 10.0:
                    trunk_x = snap_grid(
                        ref_x - offset if side == "left" else ref_x + offset,
                        FINE_GRID,
                    )
                top_y = max(side_tasks[0].pin.y, pins_for_net[0].y)
                bot_y = pins_for_net[-1].y
                flag_y = snap_grid(top_y + 20.0, MAJOR_GRID)
                if flag_y <= top_y:
                    flag_y = snap_grid(top_y + 20.0, FINE_GRID)
                segments = [
                    [[float(p.x), float(p.y)], [trunk_x, float(p.y)]] for p in pins_for_net
                ]
                segments.append([[trunk_x, flag_y], [trunk_x, float(bot_y)]])
                if hasattr(eda, "add_canvas_wires"):
                    eda.add_canvas_wires(handle, segments=segments, page_name=page_name)
                    for seg in segments:
                        _record_wire_geometry(geometry_sink, seg)
                else:
                    for seg in segments:
                        batch.add_wire(points=seg)
                    batch.flush()
                batch.add_net_flag(
                    flag_type="Power",
                    net=net,
                    x=trunk_x,
                    y=flag_y,
                    rotation=0,
                )
                batch.flush()
                for seg in segments:
                    for pt in seg:
                        _include_point(pt[0], pt[1])
                _include_point(trunk_x, flag_y)
    batch.flush()

    return RoutingEnvelope(
        min_x=env_min_x,
        min_y=env_min_y,
        max_x=env_max_x,
        max_y=env_max_y,
        left_reach=left_reach,
        right_reach=right_reach,
    )


# ----------------------------------------------------------------------
# Local Tightly-Coupled Sub-Circuit Motif Synthesizers
# ----------------------------------------------------------------------


def _queue_net_endpoint(
    batch: _SourceDrawBatch,
    *,
    pin_x: float,
    pin_y: float,
    net_name: str,
    direction: str,
    power_stub: float = 10.0,
) -> None:
    """Queue a grid-aligned Power/Ground NetFlag or underlined signal NetLabel into `_SourceDrawBatch`."""
    flag_type = classify_net_flag(net_name)
    px, py = float(pin_x), float(pin_y)
    if flag_type == "Power":
        if direction == "up":
            ex, ey = px, snap_grid(py + power_stub, MAJOR_GRID)
            if ey <= py:
                ey = snap_grid(py + power_stub, FINE_GRID)
            batch.add_wire(points=[[px, py], [ex, ey]])
            batch.add_net_flag(flag_type="Power", net=net_name, x=ex, y=ey, rotation=0)
        elif direction == "down":
            ex, ey = px, snap_grid(py - power_stub, MAJOR_GRID)
            if ey >= py:
                ey = snap_grid(py - power_stub, FINE_GRID)
            batch.add_wire(points=[[px, py], [ex, ey]])
            batch.add_net_flag(flag_type="Power", net=net_name, x=ex, y=ey, rotation=180)
        else:
            dx = -20.0 if direction == "left" else 20.0
            mx = snap_grid(px + dx, MAJOR_GRID)
            ey = snap_grid(py + 20.0, MAJOR_GRID)
            batch.add_wire(points=[[px, py], [mx, py], [mx, ey]])
            batch.add_net_flag(flag_type="Power", net=net_name, x=mx, y=ey, rotation=0)
        return

    if flag_type in {"Ground", "AnalogGround", "ProtectGround"}:
        if direction == "down":
            ex, ey = px, snap_grid(py - power_stub, MAJOR_GRID)
            if ey >= py:
                ey = snap_grid(py - power_stub, FINE_GRID)
            batch.add_wire(points=[[px, py], [ex, ey]])
            batch.add_net_flag(flag_type=flag_type, net=net_name, x=ex, y=ey, rotation=0)
        elif direction == "up":
            ex, ey = px, snap_grid(py + power_stub, MAJOR_GRID)
            if ey <= py:
                ey = snap_grid(py + power_stub, FINE_GRID)
            batch.add_wire(points=[[px, py], [ex, ey]])
            batch.add_net_flag(flag_type=flag_type, net=net_name, x=ex, y=ey, rotation=180)
        else:
            dx = -20.0 if direction == "left" else 20.0
            mx = snap_grid(px + dx, MAJOR_GRID)
            rot = 270 if direction == "left" else 90
            batch.add_wire(points=[[px, py], [mx, py]])
            batch.add_net_flag(flag_type=flag_type, net=net_name, x=mx, y=py, rotation=rot)
        return

    stub = signal_stub_length(net_name)
    if direction == "up":
        my = snap_grid(py + 10.0, MAJOR_GRID)
        ex = snap_grid(px - stub, MAJOR_GRID)
        batch.add_wire(points=[[px, py], [px, my], [ex, my]])
        batch.add_net_label(x=ex, y=my, net=net_name, rotation=0)
    elif direction == "down":
        my = snap_grid(py - 10.0, MAJOR_GRID)
        ex = snap_grid(px - stub, MAJOR_GRID)
        batch.add_wire(points=[[px, py], [px, my], [ex, my]])
        batch.add_net_label(x=ex, y=my, net=net_name, rotation=0)
    elif direction == "left":
        stub = _signal_stub_length_for_side(net_name, "left")
        ex = snap_grid(px - stub, MAJOR_GRID)
        batch.add_wire(points=[[px, py], [ex, py]])
        batch.add_net_label(x=ex, y=py, net=net_name, rotation=0)
    else:
        stub = signal_stub_length(net_name)
        lx = snap_grid(px + 20.0, MAJOR_GRID)
        ex = snap_grid(px + 20.0 + stub, MAJOR_GRID)
        batch.add_wire(points=[[px, py], [ex, py]])
        batch.add_net_label(x=lx, y=py, net=net_name, rotation=0)


def place_and_wire_vertical_resistor(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    device: DeviceRecord,
    designator: str,
    x: float,
    y: float,
    top_net: str,
    bot_net: str,
    graph: IntendedCircuitGraph,
    role: str = "resistor",
    block_id: str = "",
    page_name: str | None = None,
    shift_cache: dict[tuple[str, int, bool], tuple[float, float]] | None = None,
    geometry_sink: list[Rect] | None = None,
) -> PlacedComponentRecord:
    """Place a grid-aligned vertical resistor (`rotation=90`) and connect top/bottom nets cleanly."""
    rec, pins = place_component_grid_aligned(
        eda,
        handle,
        device=device,
        designator=designator,
        x=x,
        y=y,
        rotation=90,
        page_name=page_name,
        role=role,
        block_id=block_id,
        category="resistor",
        shift_cache=shift_cache,
    )
    ordered = sorted(pins[:2], key=lambda p: p.y, reverse=True)
    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    _queue_net_endpoint(batch, pin_x=ordered[0].x, pin_y=ordered[0].y, net_name=top_net, direction="up", power_stub=10.0)
    _queue_net_endpoint(batch, pin_x=ordered[1].x, pin_y=ordered[1].y, net_name=bot_net, direction="down", power_stub=10.0)
    batch.flush()
    graph.register_component(rec)
    graph.expect_pin(designator=designator, pin_number=ordered[0].pin_number, pin_name=ordered[0].pin_name, expected_net=top_net, block_id=block_id)
    graph.expect_pin(designator=designator, pin_number=ordered[1].pin_number, pin_name=ordered[1].pin_name, expected_net=bot_net, block_id=block_id)
    return rec


def place_and_wire_cap_bank(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    devices: list[DeviceRecord],
    designators: list[str],
    x: float,
    y: float,
    rail_net: str,
    ground_net: str,
    graph: IntendedCircuitGraph,
    direct_left_pin: PinGeometry | None = None,
    direct_left_designator: str = "",
    pitch: float = 70.0,
    roles: list[str] | None = None,
    block_id: str = "",
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> list[PlacedComponentRecord]:
    """Place parallel vertical capacitors sharing ONE top rail bus + ONE Power flag.

    When `direct_left_pin` (e.g. an LDO right-side VOUT pin) is supplied, the bank is shifted
    vertically if needed so its top pin line aligns with that pin and a direct horizontal bus
    (drawn through `add_canvas_wires` for real junction dots) joins the IC pin and all cap tops.
    """
    if not devices:
        return []
    if len(devices) != len(designators):
        raise ValueError("place_and_wire_cap_bank: devices and designators must have the same length")

    def _place_all(center_y: float) -> tuple[list[PlacedComponentRecord], list[PinGeometry], list[PinGeometry]]:
        recs_out: list[PlacedComponentRecord] = []
        tops: list[PinGeometry] = []
        bots: list[PinGeometry] = []
        for idx, (dev, des) in enumerate(zip(devices, designators, strict=True)):
            role = roles[idx] if roles and idx < len(roles) else "cap_bank"
            rec, pins = place_component_grid_aligned(
                eda,
                handle,
                device=dev,
                designator=des,
                x=snap_grid(x + idx * pitch, MAJOR_GRID),
                y=snap_grid(center_y, MAJOR_GRID),
                rotation=90,
                page_name=page_name,
                role=role,
                block_id=block_id,
                category="capacitor",
            )
            ordered = sorted(pins[:2], key=lambda p: p.y, reverse=True)
            recs_out.append(rec)
            tops.append(ordered[0])
            bots.append(ordered[1])
        return recs_out, tops, bots

    recs, top_pins, bottom_pins = _place_all(y)
    if direct_left_pin is not None and top_pins and hasattr(eda, "remove_component"):
        dy = float(direct_left_pin.y) - float(top_pins[0].y)
        if abs(dy) > 1e-3:
            try:
                for rec in recs:
                    eda.remove_component(handle, primitive_id=rec.primitive_id, page_name=page_name)
            except EdaCliError:
                # A partial remove may already have left initial caps on canvas; never re-place.
                raise
            recs, top_pins, bottom_pins = _place_all(y + dy)

    aligned = (
        direct_left_pin is not None
        and bool(top_pins)
        and abs(float(top_pins[0].y) - float(direct_left_pin.y)) <= 1e-3
        and float(top_pins[0].x) > float(direct_left_pin.x) + 1e-3
    )
    direct_l_connect = (
        direct_left_pin is not None
        and bool(top_pins)
        and not aligned
        and float(top_pins[0].x) > float(direct_left_pin.x) + 10.0
    )
    direct_flag_fallback = (
        direct_left_pin is not None
        and bool(top_pins)
        and not aligned
        and not direct_l_connect
    )
    bus_y = float(top_pins[0].y)
    left_x = min(float(p.x) for p in top_pins)
    right_x = max(float(p.x) for p in top_pins)
    if aligned and direct_left_pin is not None:
        left_x = min(left_x, float(direct_left_pin.x))
    l_bend_x: float | None = None
    if direct_l_connect and direct_left_pin is not None:
        px = float(direct_left_pin.x)
        py = float(direct_left_pin.y)
        if abs(py - bus_y) <= 1e-6:
            left_x = min(left_x, px)
        else:
            l_bend_x = snap_grid((px + float(top_pins[0].x)) / 2.0, MAJOR_GRID)
            left_x = min(left_x, l_bend_x)
    flag_x = float(top_pins[0].x)
    flag_y = snap_grid(bus_y + 20.0, MAJOR_GRID)
    if flag_y <= bus_y:
        flag_y = snap_grid(bus_y + 20.0, FINE_GRID)

    segments: list[list[list[float]]] = []
    if right_x > left_x + 1e-6:
        segments.append([[left_x, bus_y], [right_x, bus_y]])
    if abs(flag_y - bus_y) > 1e-6:
        segments.append([[flag_x, bus_y], [flag_x, flag_y]])
    if direct_l_connect and direct_left_pin is not None and l_bend_x is not None:
        px = float(direct_left_pin.x)
        py = float(direct_left_pin.y)
        segments.append([[px, py], [l_bend_x, py]])
        segments.append([[l_bend_x, py], [l_bend_x, bus_y]])
    if segments:
        if hasattr(eda, "add_canvas_wires"):
            eda.add_canvas_wires(handle, segments=segments, page_name=page_name)
            for seg in segments:
                _record_wire_geometry(geometry_sink, seg)
        else:
            for seg in segments:
                eda.add_wire(handle, points=seg, page_name=page_name)
                _record_wire_geometry(geometry_sink, seg)

    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    flag_type = classify_net_flag(rail_net) or "Power"
    batch.add_net_flag(flag_type=flag_type, net=rail_net, x=flag_x, y=flag_y, rotation=0)
    if direct_flag_fallback and direct_left_pin is not None:
        _queue_net_endpoint(
            batch,
            pin_x=float(direct_left_pin.x),
            pin_y=float(direct_left_pin.y),
            net_name=rail_net,
            direction="right",
        )
    for bot in bottom_pins:
        _queue_net_endpoint(
            batch,
            pin_x=bot.x,
            pin_y=bot.y,
            net_name=ground_net,
            direction="down",
            power_stub=10.0,
        )
    batch.flush()

    for rec, top, bot in zip(recs, top_pins, bottom_pins, strict=True):
        graph.register_component(rec)
        graph.expect_pin(
            designator=rec.designator,
            pin_number=top.pin_number,
            pin_name=top.pin_name,
            expected_net=rail_net,
            block_id=block_id,
        )
        graph.expect_pin(
            designator=rec.designator,
            pin_number=bot.pin_number,
            pin_name=bot.pin_name,
            expected_net=ground_net,
            block_id=block_id,
        )
        graph.mark_direct_wire(rec.designator, top.pin_number)
    if direct_left_pin is not None and direct_left_designator:
        if not graph.has_binding(direct_left_designator, direct_left_pin.pin_number):
            graph.expect_pin(
                designator=direct_left_designator,
                pin_number=direct_left_pin.pin_number,
                pin_name=direct_left_pin.pin_name,
                expected_net=rail_net,
                block_id=block_id,
            )
        if aligned or direct_l_connect:
            graph.mark_direct_wire(direct_left_designator, direct_left_pin.pin_number)
    return recs


def place_and_wire_vertical_cap(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    device: DeviceRecord,
    designator: str,
    x: float,
    y: float,
    rail_net: str,
    ground_net: str,
    graph: IntendedCircuitGraph,
    role: str = "decoupling_cap",
    block_id: str = "",
    page_name: str | None = None,
    shift_cache: dict[tuple[str, int, bool], tuple[float, float]] | None = None,
    geometry_sink: list[Rect] | None = None,
) -> PlacedComponentRecord:
    """Place a grid-aligned vertical decoupling capacitor (`rotation=90`) with Power/Ground flags."""
    rec, pins = place_component_grid_aligned(
        eda,
        handle,
        device=device,
        designator=designator,
        x=x,
        y=y,
        rotation=90,
        page_name=page_name,
        role=role,
        block_id=block_id,
        category="capacitor",
        shift_cache=shift_cache,
    )
    ordered = sorted(pins[:2], key=lambda p: p.y, reverse=True)
    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    _queue_net_endpoint(batch, pin_x=ordered[0].x, pin_y=ordered[0].y, net_name=rail_net, direction="up", power_stub=10.0)
    _queue_net_endpoint(batch, pin_x=ordered[1].x, pin_y=ordered[1].y, net_name=ground_net, direction="down", power_stub=10.0)
    batch.flush()
    graph.register_component(rec)
    graph.expect_pin(designator=designator, pin_number=ordered[0].pin_number, pin_name=ordered[0].pin_name, expected_net=rail_net, block_id=block_id)
    graph.expect_pin(designator=designator, pin_number=ordered[1].pin_number, pin_name=ordered[1].pin_name, expected_net=ground_net, block_id=block_id)
    return rec


def place_and_wire_divider_ladder(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    r_top_dev: DeviceRecord,
    r_top_des: str,
    r_bot_dev: DeviceRecord,
    r_bot_des: str,
    x: float,
    mid_y: float,
    top_rail: str,
    fb_net: str,
    gnd_net: str,
    graph: IntendedCircuitGraph,
    direct_left_pin: PinGeometry | None = None,
    direct_left_designator: str = "",
    block_id: str = "",
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> tuple[PlacedComponentRecord, PlacedComponentRecord, bool]:
    """Place a textbook vertical voltage divider ladder with a real JLCEDA T-junction red dot.

    Returns `(r_top_record, r_bot_record, direct_connected_to_left_pin)`.
    """
    rec_top, tpins_raw = place_component_grid_aligned(
        eda,
        handle,
        device=r_top_dev,
        designator=r_top_des,
        x=x,
        y=mid_y + 40.0,
        rotation=90,
        page_name=page_name,
        role="fb_divider_top",
        block_id=block_id,
        category="resistor",
    )
    rec_bot, bpins_raw = place_component_grid_aligned(
        eda,
        handle,
        device=r_bot_dev,
        designator=r_bot_des,
        x=x,
        y=mid_y - 40.0,
        rotation=90,
        page_name=page_name,
        role="fb_divider_bot",
        block_id=block_id,
        category="resistor",
    )
    tpins = sorted(tpins_raw[:2], key=lambda p: p.y, reverse=True)
    bpins = sorted(bpins_raw[:2], key=lambda p: p.y, reverse=True)

    attach_net_endpoint(eda, handle, pin_x=tpins[0].x, pin_y=tpins[0].y, net_name=top_rail, direction="up", page_name=page_name)
    attach_net_endpoint(eda, handle, pin_x=bpins[1].x, pin_y=bpins[1].y, net_name=gnd_net, direction="down", page_name=page_name)
    _record_vertical_endpoint_geometry(
        geometry_sink, tpins[0].x, tpins[0].y, direction="up", stub=10.0
    )
    _record_vertical_endpoint_geometry(
        geometry_sink, bpins[1].x, bpins[1].y, direction="down", stub=10.0
    )

    cx = float(tpins[1].x)
    tby = float(tpins[1].y)
    bty = float(bpins[0].y)
    tap_y = snap_grid((tby + bty) / 2.0, MAJOR_GRID)
    if tap_y >= tby or tap_y <= bty:
        tap_y = snap_grid((tby + bty) / 2.0, FINE_GRID)

    direct_connected = False
    if (
        direct_left_pin is not None
        and direct_left_pin.x < cx - 20.0
        and abs(direct_left_pin.y - tap_y) < 1e-3
    ):
        segs = [
            [[cx, tby], [cx, bty]],
            [[direct_left_pin.x, direct_left_pin.y], [cx, tap_y]],
        ]
        if hasattr(eda, "add_canvas_wires"):
            eda.add_canvas_wires(handle, segments=segs, page_name=page_name)
        else:
            for s in segs:
                eda.add_wire(handle, points=s, page_name=page_name)
        for s in segs:
            _record_wire_geometry(geometry_sink, s)
        lx = snap_grid(max(direct_left_pin.x + 10.0, (direct_left_pin.x + cx) / 2.0 - 25.0), MAJOR_GRID)
        eda.add_net_label(handle, x=lx, y=tap_y, net=fb_net, rotation=0, page_name=page_name)
        _record_label_geometry(geometry_sink, lx, tap_y, fb_net)
        direct_connected = True
    else:
        stub = signal_stub_length(fb_net)
        ex = snap_grid(cx - stub, MAJOR_GRID)
        segs = [
            [[cx, tby], [cx, bty]],
            [[cx, tap_y], [ex, tap_y]],
        ]
        if hasattr(eda, "add_canvas_wires"):
            eda.add_canvas_wires(handle, segments=segs, page_name=page_name)
        else:
            for s in segs:
                eda.add_wire(handle, points=s, page_name=page_name)
        for s in segs:
            _record_wire_geometry(geometry_sink, s)
        eda.add_net_label(handle, x=ex, y=tap_y, net=fb_net, rotation=0, page_name=page_name)
        _record_label_geometry(geometry_sink, ex, tap_y, fb_net)

    graph.register_component(rec_top)
    graph.register_component(rec_bot)
    graph.expect_pin(designator=r_top_des, pin_number=tpins[0].pin_number, pin_name=tpins[0].pin_name, expected_net=top_rail, block_id=block_id)
    graph.expect_pin(designator=r_top_des, pin_number=tpins[1].pin_number, pin_name=tpins[1].pin_name, expected_net=fb_net, block_id=block_id)
    graph.expect_pin(designator=r_bot_des, pin_number=bpins[0].pin_number, pin_name=bpins[0].pin_name, expected_net=fb_net, block_id=block_id)
    graph.expect_pin(designator=r_bot_des, pin_number=bpins[1].pin_number, pin_name=bpins[1].pin_name, expected_net=gnd_net, block_id=block_id)
    graph.mark_direct_wire(r_top_des, tpins[1].pin_number)
    graph.mark_direct_wire(r_bot_des, bpins[0].pin_number)
    if direct_connected and direct_left_pin is not None and direct_left_designator:
        graph.mark_direct_wire(direct_left_designator, direct_left_pin.pin_number)
    return rec_top, rec_bot, direct_connected


def place_and_wire_reset_rc(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    res_dev: DeviceRecord,
    res_des: str,
    cap_dev: DeviceRecord,
    cap_des: str,
    x: float,
    mid_y: float,
    signal_net: str,
    rail_net: str,
    gnd_net: str,
    graph: IntendedCircuitGraph,
    block_id: str = "",
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> tuple[PlacedComponentRecord, PlacedComponentRecord]:
    """Place a cohesive vertical Reset RC totem-pole (Power -> R -> tap(signal) -> C -> GND)."""
    rec_r, rpins_raw = place_component_grid_aligned(
        eda,
        handle,
        device=res_dev,
        designator=res_des,
        x=x,
        y=mid_y + 40.0,
        rotation=90,
        page_name=page_name,
        role="reset_pullup",
        block_id=block_id,
        category="resistor",
    )
    rec_c, cpins_raw = place_component_grid_aligned(
        eda,
        handle,
        device=cap_dev,
        designator=cap_des,
        x=x,
        y=mid_y - 40.0,
        rotation=90,
        page_name=page_name,
        role="reset_cap",
        block_id=block_id,
        category="capacitor",
    )
    rpins = sorted(rpins_raw[:2], key=lambda p: p.y, reverse=True)
    cpins = sorted(cpins_raw[:2], key=lambda p: p.y, reverse=True)
    wire_vertical_reset_rc_totem(
        eda,
        handle,
        res_primitive_id=rec_r.primitive_id,
        cap_primitive_id=rec_c.primitive_id,
        signal_net=signal_net,
        rail_net=rail_net,
        ground_net=gnd_net,
        page_name=page_name,
    )
    _record_vertical_endpoint_geometry(
        geometry_sink, rpins[0].x, rpins[0].y, direction="up", stub=10.0
    )
    _record_vertical_endpoint_geometry(
        geometry_sink, cpins[1].x, cpins[1].y, direction="down", stub=10.0
    )
    totem_cx = float(rpins[1].x)
    totem_tby = float(rpins[1].y)
    totem_cty = float(cpins[0].y)
    totem_mid_y = snap_grid((totem_tby + totem_cty) / 2.0, MAJOR_GRID)
    if totem_mid_y >= totem_tby or totem_mid_y <= totem_cty:
        totem_mid_y = snap_grid((totem_tby + totem_cty) / 2.0, FINE_GRID)
    totem_stub = signal_stub_length(signal_net)
    totem_ex = snap_grid(totem_cx - totem_stub, MAJOR_GRID)
    _record_wire_geometry(
        geometry_sink, [[totem_cx, totem_tby], [totem_cx, totem_cty]]
    )
    _record_wire_geometry(
        geometry_sink, [[totem_cx, totem_mid_y], [totem_ex, totem_mid_y]]
    )
    _record_label_geometry(geometry_sink, totem_ex, totem_mid_y, signal_net)
    graph.register_component(rec_r)
    graph.register_component(rec_c)
    graph.expect_pin(designator=res_des, pin_number=rpins[0].pin_number, pin_name=rpins[0].pin_name, expected_net=rail_net, block_id=block_id)
    graph.expect_pin(designator=res_des, pin_number=rpins[1].pin_number, pin_name=rpins[1].pin_name, expected_net=signal_net, block_id=block_id)
    graph.expect_pin(designator=cap_des, pin_number=cpins[0].pin_number, pin_name=cpins[0].pin_name, expected_net=signal_net, block_id=block_id)
    graph.expect_pin(designator=cap_des, pin_number=cpins[1].pin_number, pin_name=cpins[1].pin_name, expected_net=gnd_net, block_id=block_id)
    graph.mark_direct_wire(res_des, rpins[1].pin_number)
    graph.mark_direct_wire(cap_des, cpins[0].pin_number)
    return rec_r, rec_c


def place_and_wire_horizontal_series(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    device: DeviceRecord,
    designator: str,
    x: float,
    y: float,
    left_net: str,
    right_net: str,
    graph: IntendedCircuitGraph,
    role: str = "series_element",
    category: str = "inductor",
    block_id: str = "",
    page_name: str | None = None,
    shift_cache: dict[tuple[str, int, bool], tuple[float, float]] | None = None,
    geometry_sink: list[Rect] | None = None,
) -> PlacedComponentRecord:
    """Place a horizontal 2-pin series element (`rotation=0`, e.g. Buck inductor) and wire left/right nets."""
    rec, pins = place_component_grid_aligned(
        eda,
        handle,
        device=device,
        designator=designator,
        x=x,
        y=y,
        rotation=0,
        page_name=page_name,
        role=role,
        block_id=block_id,
        category=category,
        shift_cache=shift_cache,
    )
    ordered = sorted(pins[:2], key=lambda p: p.x)
    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    for pin_end, net_end, side_end in ((ordered[0], left_net, "left"), (ordered[1], right_net, "right")):
        flag = classify_net_flag(net_end)
        if flag == "Power":
            wire_l_power(
                eda,
                handle,
                pin_end,
                net=net_end,
                side=side_end,
                offset=20.0,
                up_to_y=pin_end.y + 20.0,
                page_name=page_name,
                batch=batch,
            )
        elif flag in {"Ground", "AnalogGround", "ProtectGround"}:
            wire_sideways_ground(
                eda,
                handle,
                pin_end,
                net=net_end,
                side=side_end,
                offset=20.0,
                page_name=page_name,
                batch=batch,
            )
        else:
            wire_signal_stub(
                eda,
                handle,
                pin_end,
                net=net_end,
                side=side_end,
                page_name=page_name,
                batch=batch,
            )
    batch.flush()
    graph.register_component(rec)
    graph.expect_pin(designator=designator, pin_number=ordered[0].pin_number, pin_name=ordered[0].pin_name, expected_net=left_net, block_id=block_id)
    graph.expect_pin(designator=designator, pin_number=ordered[1].pin_number, pin_name=ordered[1].pin_name, expected_net=right_net, block_id=block_id)
    return rec


# ----------------------------------------------------------------------
# Direct-wire high-frequency motifs (LED chain / button / crystal / buck output)
# ----------------------------------------------------------------------


def _norm_pin_text(text: str) -> str:
    import re

    return re.sub(r"[^A-Z0-9+\-]+", "", (text or "").strip().upper())


def _pin_matches(pin: PinGeometry, tokens: set[str], *, contains: tuple[str, ...] = ()) -> bool:
    name = _norm_pin_text(pin.pin_name)
    raw = (pin.pin_name or "").strip().upper()
    if name in tokens or raw in tokens:
        return True
    return any(tok and tok in raw for tok in contains)


def pick_led_pins(pins: list[PinGeometry]) -> tuple[PinGeometry, PinGeometry]:
    """Return `(anode, cathode)` from real LED symbol pin names; never guesses pin 1."""
    anode = next(
        (p for p in pins if _pin_matches(p, {"A", "ANODE", "+", "POS", "ANODE1"}, contains=("ANODE", "A+"))),
        None,
    )
    cathode = next(
        (p for p in pins if _pin_matches(p, {"K", "C", "CATHODE", "-", "NEG", "K1"}, contains=("CATHODE", "K-"))),
        None,
    )
    if anode is None or cathode is None or anode.pin_number == cathode.pin_number:
        from schguard.eda import EdaCliError

        available = ", ".join(f"{p.pin_number}:{p.pin_name}" for p in pins)
        raise EdaCliError(
            f"LED 符号引脚极性无法识别（绝不盲猜 1 脚为正极）。真实引脚: {available}",
            code="SYNTH_LED_POLARITY_UNKNOWN",
        )
    return anode, cathode


def pick_diode_pins(pins: list[PinGeometry]) -> tuple[PinGeometry, PinGeometry]:
    """Return `(anode, cathode)` for a 2-pin diode using explicit A/K pin names only."""
    return pick_led_pins(pins)


def pick_crystal_signal_pins(pins: list[PinGeometry]) -> tuple[list[PinGeometry], list[PinGeometry]]:
    """Split a 2-pin or 4-pin crystal into `(signal_pins, shell_pins)`.

    4-pin crystals conventionally use pins 1/3 as electrodes and 2/4 as the grounded shell.
    Symbols using X1/X2/XI/XO names are matched by name first.
    """
    if len(pins) <= 2:
        return sorted(pins, key=lambda p: p.x), []
    named = [p for p in pins if _pin_matches(p, {"X1", "X2", "XI", "XO", "XIN", "XOUT"}, contains=("XIN", "XOUT"))]
    if len(named) >= 2:
        shell = [p for p in pins if p.pin_number not in {n.pin_number for n in named}]
        return sorted(named[:2], key=lambda p: p.x), shell
    numeric = [p for p in pins if p.pin_number.strip().isdigit()]
    if len(numeric) == 4:
        signal = [p for p in numeric if int(p.pin_number) % 2 == 1]
        shell = [p for p in numeric if int(p.pin_number) % 2 == 0]
        return sorted(signal, key=lambda p: p.x), shell
    return sorted(pins[:2], key=lambda p: p.x), pins[2:]


def _wire_pin_to_pin(
    eda: EdaClient,
    handle: SessionHandle,
    p0: PinGeometry,
    p1: PinGeometry,
    *,
    page_name: str | None = None,
) -> list[list[float]]:
    """Draw an orthogonal 10-grid wire between two pin endpoints; returns drawn polyline."""
    from schguard.eco.layout import snap_grid

    x0, y0 = float(p0.x), float(p0.y)
    x1, y1 = float(p1.x), float(p1.y)
    if abs(y0 - y1) < 1e-3:
        pts = [[x0, y0], [x1, y1]]
    elif abs(x0 - x1) < 1e-3:
        pts = [[x0, y0], [x1, y1]]
    else:
        mx = snap_grid((x0 + x1) / 2.0, 10.0)
        if abs(mx - x0) < 1.0:
            mx = snap_grid(x0 + 20.0, 10.0)
        pts = [[x0, y0], [mx, y0], [mx, y1], [x1, y1]]
    if hasattr(eda, "add_canvas_wires"):
        eda.add_canvas_wires(handle, segments=[pts], page_name=page_name)
    else:
        eda.add_wire(handle, points=pts, page_name=page_name)
    return pts


def _label_direct_wire(
    eda: EdaClient,
    handle: SessionHandle,
    pts: list[list[float]],
    net: str,
    *,
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> None:
    """Attach a NetLabel onto an already drawn direct wire segment (names the implicit net)."""
    from schguard.eco.layout import snap_grid

    # Prefer the longest horizontal segment so the label sits neatly above an underline.
    best: tuple[float, list[list[float]]] | None = None
    for a, b in zip(pts, pts[1:], strict=False):
        if abs(a[1] - b[1]) < 1e-3:
            length = abs(a[0] - b[0])
            if best is None or length > best[0]:
                best = (length, [a, b])
    if best is not None and best[0] >= 20.0:
        a, b = best[1]
        x = snap_grid((a[0] + b[0]) / 2.0, 10.0)
        y = a[1]
    else:
        a, b = (pts[0], pts[-1]) if len(pts) >= 2 else (pts[0], pts[0])
        x = snap_grid((a[0] + b[0]) / 2.0, 10.0)
        y = snap_grid((a[1] + b[1]) / 2.0, 10.0)
    eda.add_net_label(handle, x=x, y=y, net=net, rotation=0, page_name=page_name)
    _record_label_geometry(geometry_sink, x, y, net)


def place_and_wire_led_chain(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    resistor: DeviceRecord,
    resistor_designator: str,
    led_device: DeviceRecord,
    led_designator: str,
    x: float,
    y: float,
    source_net: str,
    ground_net: str,
    graph: IntendedCircuitGraph,
    link_net: str = "",
    block_id: str = "",
    page_name: str | None = None,
    led_forward_v: float = 2.0,
    led_current_ma: float = 5.0,
    normalize_anode_left: bool = False,
    geometry_sink: list[Rect] | None = None,
) -> tuple[PlacedComponentRecord, PlacedComponentRecord]:
    """Place a true series LED indicator: Source -> R -> LED(A->K) -> GND using direct wires.

    The LED anode/cathode are read from the real symbol (A/ANODE/+ vs K/CATHODE/-). The resistor
    is positioned on the source side of the LED regardless of the symbol's drawn polarity.
    """
    from schguard.eco.layout import snap_grid

    led_rec, led_pins = place_component_grid_aligned(
        eda,
        handle,
        device=led_device,
        designator=led_designator,
        x=snap_grid(x, 10.0),
        y=snap_grid(y, 10.0),
        page_name=page_name,
        role="led_indicator",
        block_id=block_id,
        category="led",
    )
    anode, cathode = pick_led_pins(led_pins)
    # The resistor always sits on the anode side (source side), never on the cathode side,
    # so the electrical path is always Source -> R -> A -> K -> GND.
    anode_is_left = anode.x < cathode.x
    if normalize_anode_left and not anode_is_left and hasattr(eda, "remove_component"):
        # Mirror the LED so its anode always faces left; guarantees a deterministic compact
        # R->LED footprint for zone packing while preserving real-pin polarity checks.
        eda.remove_component(handle, primitive_id=led_rec.primitive_id, page_name=page_name)
        led_rec, led_pins = place_component_grid_aligned(
            eda,
            handle,
            device=led_device,
            designator=led_designator,
            x=snap_grid(x, 10.0),
            y=snap_grid(y, 10.0),
            mirror=True,
            page_name=page_name,
            role="led_indicator",
            block_id=block_id,
            category="led",
        )
        anode, cathode = pick_led_pins(led_pins)
        anode_is_left = anode.x < cathode.x
    if anode_is_left:
        res_x = snap_grid(anode.x - 130.0, 10.0)
        source_side, gnd_side = "left", "right"
    else:
        res_x = snap_grid(anode.x + 130.0, 10.0)
        source_side, gnd_side = "right", "left"

    res_rec, res_pins = place_component_grid_aligned(
        eda,
        handle,
        device=resistor,
        designator=resistor_designator,
        x=res_x,
        y=float(anode.y),
        rotation=0,
        page_name=page_name,
        role="led_series_resistor",
        block_id=block_id,
        category="resistor",
    )
    res_ordered = sorted(res_pins[:2], key=lambda p: p.x)
    res_left, res_right = res_ordered[0], res_ordered[1]

    # Decide the resistor/LED adjacency based on where the LED anode faces.
    if anode_is_left:
        link_p0, link_p1 = res_right, anode
        src_pin = res_left
        inner_res = res_right
    else:
        link_p0, link_p1 = anode, res_left
        src_pin = res_right
        inner_res = res_left
    gnd_pin = cathode

    link = (link_net or f"{block_id or 'LED'}_ANODE").strip()
    pts = _wire_pin_to_pin(eda, handle, link_p0, link_p1, page_name=page_name)
    _record_wire_geometry(geometry_sink, pts)
    _label_direct_wire(
        eda, handle, pts, link, page_name=page_name, geometry_sink=geometry_sink
    )

    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    _queue_net_endpoint(batch, pin_x=src_pin.x, pin_y=src_pin.y, net_name=source_net, direction=source_side, power_stub=10.0)
    _queue_net_endpoint(batch, pin_x=gnd_pin.x, pin_y=gnd_pin.y, net_name=ground_net, direction=gnd_side, power_stub=10.0)
    batch.flush()

    graph.register_component(led_rec)
    graph.register_component(res_rec)
    # Outer pins
    graph.expect_pin(designator=resistor_designator, pin_number=src_pin.pin_number, pin_name=src_pin.pin_name, expected_net=source_net, block_id=block_id)
    graph.expect_pin(designator=led_designator, pin_number=gnd_pin.pin_number, pin_name=gnd_pin.pin_name, expected_net=ground_net, block_id=block_id)
    # Inner direct-wire pins share the link net
    graph.expect_pin(designator=resistor_designator, pin_number=inner_res.pin_number, pin_name=inner_res.pin_name, expected_net=link, block_id=block_id)
    graph.expect_pin(designator=led_designator, pin_number=anode.pin_number, pin_name=anode.pin_name, expected_net=link, block_id=block_id)
    graph.mark_direct_wire(resistor_designator, inner_res.pin_number)
    graph.mark_direct_wire(led_designator, anode.pin_number)
    return res_rec, led_rec


def place_and_wire_tactile_button(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    device: DeviceRecord,
    designator: str,
    x: float,
    y: float,
    net_a: str,
    net_b: str,
    graph: IntendedCircuitGraph,
    block_id: str = "",
    page_name: str | None = None,
    debounce_cap_device: DeviceRecord | None = None,
    debounce_cap_designator: str = "",
    geometry_sink: list[Rect] | None = None,
) -> PlacedComponentRecord:
    """Place a 2-pin/4-pin tactile switch with same-pole pins tied to identical nets.

    For a 4-pin switch the two internally-shorted pin groups default to `[1,2]` and `[3,4]`
    (`params.same_pole_pairs` may override). Both pins of a pole are bound to the same net, so
    a same-pole short can never be created; Gate 3 also verifies no cross-pole net difference.
    """
    from schguard.eco.layout import snap_grid

    rec, pins = place_component_grid_aligned(
        eda,
        handle,
        device=device,
        designator=designator,
        x=snap_grid(x, 10.0),
        y=snap_grid(y, 10.0),
        page_name=page_name,
        role="tactile_button",
        block_id=block_id,
        category="switch",
    )
    numeric = [p for p in pins if p.pin_number.strip().isdigit()]
    if len(pins) >= 4:
        ordered = sorted(numeric or pins, key=lambda p: int(p.pin_number) if p.pin_number.isdigit() else 0)
        groups = [ordered[:2], ordered[2:4]]
    else:
        groups = [sorted(pins, key=lambda p: p.x)[:1], sorted(pins, key=lambda p: p.x)[1:2]]
    rec.pin_groups = [[p.pin_number for p in grp] for grp in groups]

    pin_to_net: dict[str, str] = {}
    for idx, grp in enumerate(groups):
        net = net_a if idx == 0 else net_b
        for p in grp:
            pin_to_net[p.pin_number] = net

    graph.register_component(rec)
    # For 4-pin tactile switches, route grounded left/right pins sideways instead of downward
    # so their Ground flags never overlap the component's bottom model/value text.
    sideways_gnd_pins: list[tuple[PinGeometry, str]] = []
    routed_pin_to_net = dict(pin_to_net)
    if len(pins) >= 4:
        gnd_flag = classify_net_flag(net_b)
        if gnd_flag in _GROUND_FLAGS:
            for p in pins:
                if pin_to_net.get(p.pin_number) != net_b:
                    continue
                side = _norm_side(p, rec.x, rec.y)
                if side in {"left", "right"}:
                    sideways_gnd_pins.append((p, side))
                    routed_pin_to_net.pop(p.pin_number, None)
    route_ic_pins_zero_crossing(
        eda,
        handle,
        comp_record=rec,
        pins=pins,
        pin_to_net=routed_pin_to_net,
        graph=graph,
        page_name=page_name,
        geometry_sink=geometry_sink,
    )
    if sideways_gnd_pins:
        batch = _SourceDrawBatch(
            eda, handle, page_name=page_name, geometry_sink=geometry_sink
        )
        for p, side in sideways_gnd_pins:
            wire_sideways_ground(
                eda,
                handle,
                p,
                net=net_b,
                side=side,
                offset=20.0,
                page_name=page_name,
                batch=batch,
            )
            graph.expect_pin(
                designator=designator,
                pin_number=p.pin_number,
                pin_name=p.pin_name,
                expected_net=net_b,
                block_id=block_id,
            )
        batch.flush()

    if debounce_cap_device is not None and debounce_cap_designator:
        place_and_wire_vertical_cap(
            eda,
            handle,
            device=debounce_cap_device,
            designator=debounce_cap_designator,
            x=snap_grid(rec.x + 80.0, 10.0),
            y=snap_grid(rec.y - 80.0, 10.0),
            rail_net=net_a,
            ground_net=net_b,
            graph=graph,
            role="button_debounce_cap",
            block_id=block_id,
            page_name=page_name,
            geometry_sink=geometry_sink,
        )
    return rec


def place_and_wire_crystal_sandwich(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    crystal_device: DeviceRecord,
    crystal_designator: str,
    x: float,
    y: float,
    net_a: str,
    net_b: str,
    ground_net: str,
    graph: IntendedCircuitGraph,
    load_cap_device: DeviceRecord,
    load_cap_designator_a: str,
    load_cap_designator_b: str,
    block_id: str = "",
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> PlacedComponentRecord:
    """Place a passive crystal with two directly-wired symmetric load caps to ground."""
    rec, pins = place_component_grid_aligned(
        eda,
        handle,
        device=crystal_device,
        designator=crystal_designator,
        x=snap_grid(x, 10.0),
        y=snap_grid(y, 10.0),
        page_name=page_name,
        role="crystal",
        block_id=block_id,
        category="crystal",
    )
    signal_pins, shell_pins = pick_crystal_signal_pins(pins)
    if len(signal_pins) < 2:
        from schguard.eda import EdaCliError

        raise EdaCliError(
            f"晶振 {crystal_designator} 未能识别两根电极引脚: "
            + ", ".join(f"{p.pin_number}:{p.pin_name}" for p in pins),
            code="SYNTH_CRYSTAL_PINS_UNKNOWN",
        )
    left, right = signal_pins[0], signal_pins[1]

    cap_y = snap_grid(rec.y - 100.0, MAJOR_GRID)
    rec_ca, ca_pins_raw = place_component_grid_aligned(
        eda,
        handle,
        device=load_cap_device,
        designator=load_cap_designator_a,
        x=snap_grid(left.x - 40.0, MAJOR_GRID),
        y=cap_y,
        rotation=90,
        page_name=page_name,
        role="crystal_load_cap_a",
        block_id=block_id,
        category="capacitor",
    )
    rec_cb, cb_pins_raw = place_component_grid_aligned(
        eda,
        handle,
        device=load_cap_device,
        designator=load_cap_designator_b,
        x=snap_grid(right.x + 40.0, MAJOR_GRID),
        y=cap_y,
        rotation=90,
        page_name=page_name,
        role="crystal_load_cap_b",
        block_id=block_id,
        category="capacitor",
    )
    ca_ordered = sorted(ca_pins_raw[:2], key=lambda p: p.y, reverse=True)
    cb_ordered = sorted(cb_pins_raw[:2], key=lambda p: p.y, reverse=True)
    ca_top, ca_bot = ca_ordered[0], ca_ordered[1]
    cb_top, cb_bot = cb_ordered[0], cb_ordered[1]

    # Direct L-shaped electrode -> load-cap-top wires, with the horizontal electrode lead
    # extended far enough to hold a full-width NetLabel strictly outside the crystal body and
    # clear of the load-cap top junction dots.
    stub_a = _signal_stub_length_for_side(net_a, "left")
    stub_b = _signal_stub_length_for_side(net_b, "right")
    node_clearance = 20.0
    lx_a = snap_grid(
        min(left.x - stub_a, float(ca_top.x) - node_clearance), MAJOR_GRID
    )
    lx_b = snap_grid(
        max(right.x + 20.0, float(cb_top.x) + node_clearance), MAJOR_GRID
    )
    ex_b = snap_grid(right.x + stub_b, MAJOR_GRID)
    wire_left_x = min(lx_a, float(ca_top.x))
    wire_right_x = max(ex_b, float(cb_top.x), lx_b)
    segs: list[list[list[float]]] = [
        [[left.x, left.y], [wire_left_x, left.y]],
        [[ca_top.x, left.y], [ca_top.x, ca_top.y]],
        [[right.x, right.y], [wire_right_x, right.y]],
        [[cb_top.x, right.y], [cb_top.x, cb_top.y]],
    ]
    if hasattr(eda, "add_canvas_wires"):
        eda.add_canvas_wires(handle, segments=segs, page_name=page_name)
    else:
        for seg in segs:
            eda.add_wire(handle, points=seg, page_name=page_name)
    for seg in segs:
        _record_wire_geometry(geometry_sink, seg)

    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    batch.add_net_label(x=lx_a, y=left.y, net=net_a, rotation=0)
    batch.add_net_label(x=lx_b, y=right.y, net=net_b, rotation=0)

    # Shell GND: never route downward from a shell pin sitting on/above an electrode side.
    electrode_ys = (float(left.y), float(right.y))
    shell_flag_type = classify_net_flag(ground_net) or "Ground"
    for sh in shell_pins:
        on_left = sh.x <= left.x + 1e-6
        on_right = sh.x >= right.x - 1e-6
        avoid_down = False
        if on_left and sh.y >= left.y - 1e-6:
            avoid_down = True
        elif on_right and sh.y >= right.y - 1e-6:
            avoid_down = True
        elif not on_left and not on_right and sh.y >= min(left.y, right.y) - 1e-6:
            avoid_down = True
        if not avoid_down:
            _queue_net_endpoint(
                batch,
                pin_x=sh.x,
                pin_y=sh.y,
                net_name=ground_net,
                direction="down",
                power_stub=10.0,
            )
        else:
            up_y = snap_grid(sh.y + 10.0, MAJOR_GRID)
            if up_y <= sh.y:
                up_y = snap_grid(sh.y + 10.0, FINE_GRID)
            while any(abs(up_y - ey) < 1e-3 for ey in electrode_ys):
                up_y += MAJOR_GRID
            if on_left or (not on_right and sh.x <= rec.x):
                side_dir = "left"
            else:
                side_dir = "right"
            mx = snap_grid(
                sh.x - 20.0 if side_dir == "left" else sh.x + 20.0, MAJOR_GRID
            )
            if abs(mx - sh.x) < 10.0:
                mx = snap_grid(
                    sh.x - 20.0 if side_dir == "left" else sh.x + 20.0, FINE_GRID
                )
            rot = 270 if side_dir == "left" else 90
            batch.add_wire(points=[[sh.x, sh.y], [sh.x, up_y], [mx, up_y]])
            batch.add_net_flag(
                flag_type=shell_flag_type,
                net=ground_net,
                x=mx,
                y=up_y,
                rotation=rot,
            )

    for bottom_pin in (ca_bot, cb_bot):
        _queue_net_endpoint(
            batch,
            pin_x=bottom_pin.x,
            pin_y=bottom_pin.y,
            net_name=ground_net,
            direction="down",
            power_stub=10.0,
        )
    batch.flush()

    graph.register_component(rec)
    graph.register_component(rec_ca)
    graph.register_component(rec_cb)
    graph.expect_pin(designator=crystal_designator, pin_number=left.pin_number, pin_name=left.pin_name, expected_net=net_a, block_id=block_id)
    graph.expect_pin(designator=crystal_designator, pin_number=right.pin_number, pin_name=right.pin_name, expected_net=net_b, block_id=block_id)
    for sh in shell_pins:
        graph.expect_pin(designator=crystal_designator, pin_number=sh.pin_number, pin_name=sh.pin_name, expected_net=ground_net, block_id=block_id)
    graph.expect_pin(designator=load_cap_designator_a, pin_number=ca_top.pin_number, pin_name=ca_top.pin_name, expected_net=net_a, block_id=block_id)
    graph.expect_pin(designator=load_cap_designator_a, pin_number=ca_bot.pin_number, pin_name=ca_bot.pin_name, expected_net=ground_net, block_id=block_id)
    graph.expect_pin(designator=load_cap_designator_b, pin_number=cb_top.pin_number, pin_name=cb_top.pin_name, expected_net=net_b, block_id=block_id)
    graph.expect_pin(designator=load_cap_designator_b, pin_number=cb_bot.pin_number, pin_name=cb_bot.pin_name, expected_net=ground_net, block_id=block_id)
    graph.mark_direct_wire(crystal_designator, left.pin_number)
    graph.mark_direct_wire(load_cap_designator_a, ca_top.pin_number)
    graph.mark_direct_wire(crystal_designator, right.pin_number)
    graph.mark_direct_wire(load_cap_designator_b, cb_top.pin_number)
    return rec


def place_and_wire_freewheel_diode(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    device: DeviceRecord,
    designator: str,
    x: float,
    y: float,
    anode_net: str,
    cathode_net: str,
    graph: IntendedCircuitGraph,
    block_id: str = "",
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> PlacedComponentRecord:
    """Place a flyback/freewheel diode and wire its real anode/cathode pins to named nets."""
    from schguard.eco.layout import snap_grid

    rec, pins = place_component_grid_aligned(
        eda,
        handle,
        device=device,
        designator=designator,
        x=snap_grid(x, 10.0),
        y=snap_grid(y, 10.0),
        rotation=0,
        page_name=page_name,
        role="freewheel_diode",
        block_id=block_id,
        category="diode",
    )
    anode, cathode = pick_diode_pins(pins)
    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    _queue_net_endpoint(batch, pin_x=anode.x, pin_y=anode.y, net_name=anode_net, direction="left", power_stub=10.0)
    _queue_net_endpoint(batch, pin_x=cathode.x, pin_y=cathode.y, net_name=cathode_net, direction="right", power_stub=10.0)
    batch.flush()
    graph.register_component(rec)
    graph.expect_pin(designator=designator, pin_number=anode.pin_number, pin_name=anode.pin_name, expected_net=anode_net, block_id=block_id)
    graph.expect_pin(designator=designator, pin_number=cathode.pin_number, pin_name=cathode.pin_name, expected_net=cathode_net, block_id=block_id)
    return rec


def place_and_wire_buck_output_stage(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    inductor_device: DeviceRecord,
    inductor_designator: str,
    sw_pin: PinGeometry,
    sw_net: str,
    vout_net: str,
    graph: IntendedCircuitGraph,
    ic_designator: str,
    block_id: str = "",
    page_name: str | None = None,
    geometry_sink: list[Rect] | None = None,
) -> tuple[PlacedComponentRecord, PinGeometry]:
    """Place a real power inductor directly in series from the SW pin to the VOUT rail.

    Returns `(inductor_record, inductor_right_pin)` for downstream divider placement.
    """
    from schguard.eco.layout import snap_grid

    x = snap_grid(sw_pin.x + 120.0, 10.0)
    rec, pins = place_component_grid_aligned(
        eda,
        handle,
        device=inductor_device,
        designator=inductor_designator,
        x=x,
        y=float(sw_pin.y),
        rotation=0,
        page_name=page_name,
        role="buck_inductor",
        block_id=block_id,
        category="inductor",
    )
    ordered = sorted(pins, key=lambda p: p.x)
    left, right = ordered[0], ordered[-1]
    pts = _wire_pin_to_pin(eda, handle, sw_pin, left, page_name=page_name)
    _record_wire_geometry(geometry_sink, pts)
    _label_direct_wire(
        eda, handle, pts, sw_net, page_name=page_name, geometry_sink=geometry_sink
    )
    batch = _SourceDrawBatch(
        eda, handle, page_name=page_name, geometry_sink=geometry_sink
    )
    _queue_net_endpoint(batch, pin_x=right.x, pin_y=right.y, net_name=vout_net, direction="right", power_stub=10.0)
    batch.flush()

    graph.register_component(rec)
    graph.expect_pin(designator=ic_designator, pin_number=sw_pin.pin_number, pin_name=sw_pin.pin_name, expected_net=sw_net, block_id=block_id)
    graph.expect_pin(designator=inductor_designator, pin_number=left.pin_number, pin_name=left.pin_name, expected_net=sw_net, block_id=block_id)
    graph.expect_pin(designator=inductor_designator, pin_number=right.pin_number, pin_name=right.pin_name, expected_net=vout_net, block_id=block_id)
    graph.mark_direct_wire(ic_designator, sw_pin.pin_number)
    graph.mark_direct_wire(inductor_designator, left.pin_number)
    return rec, right
