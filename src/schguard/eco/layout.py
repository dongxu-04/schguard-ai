"""Engineer-grade schematic layout planner, obstacle map, and native Power/Ground sub-circuit templates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from schguard.core.ir import ComponentIR, SchematicIR
from schguard.core.units import classify_rail, is_ground_net
from schguard.eda import CanvasElement, EdaClient, PinGeometry, SessionHandle
from schguard.log import get_logger

logger = get_logger(__name__)

Rect = tuple[float, float, float, float]
NetFlagType = Literal["Power", "Ground", "AnalogGround", "ProtectGround"]

# Default A4 drawing frame interior and title block exclusion (Y-up JLCEDA coordinates)
DEFAULT_SHEET_BOUNDS: Rect = (45.0, 40.0, 1125.0, 785.0)
DEFAULT_TITLE_BLOCK: Rect = (435.0, 0.0, 1170.0, 220.0)
MAJOR_GRID = 10.0
FINE_GRID = 5.0


def snap_grid(value: float, step: float = MAJOR_GRID) -> float:
    """Snap a coordinate to the JLCEDA schematic electrical grid (default 10 units, multiple of 5)."""
    return float(round(value / step) * step)


def rects_overlap(a: Rect, b: Rect) -> bool:
    """Return True if two axis-aligned rectangles overlap with positive area."""
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def inflate_rect(r: Rect, mx: float, my: float | None = None) -> Rect:
    dy = mx if my is None else my
    return (r[0] - mx, r[1] - dy, r[2] + mx, r[3] + dy)


def _segment_bbox(p0: tuple[float, float], p1: tuple[float, float], pad: float = 12.0) -> Rect:
    return (
        min(p0[0], p1[0]) - pad,
        min(p0[1], p1[1]) - pad,
        max(p0[0], p1[0]) + pad,
        max(p0[1], p1[1]) + pad,
    )


def classify_net_flag(net_name: str, ir: SchematicIR | None = None) -> NetFlagType | None:
    """Return native JLCEDA NetFlag type for Power/Ground nets, or None for signal nets.

    Rails are recognised by `classify_rail`, the same function the IR uses, so a net this returns
    `Power` for is a power net in the IR as well, and a net with a signal token in its name
    (`PWR_IND`, `VBUS_DET`) never gets a Power flag.
    """
    s = (net_name or "").strip()
    if not s or s.startswith("$"):
        return None
    up = s.upper()
    rail = classify_rail(s)
    if rail.is_ground:
        if up in {"AGND", "GNDA", "AVSS", "GND_A", "A_GND"}:
            return "AnalogGround"
        if up in {"PE", "EARTH", "CHASSIS", "FGND", "EGND", "EARTH_GND"}:
            return "ProtectGround"
        return "Ground"

    if ir is not None:
        net_obj = ir.nets.get(s)
        if net_obj is not None and (net_obj.is_ground or net_obj.is_power):
            return "Ground" if net_obj.is_ground else "Power"
    return "Power" if rail.is_power else None


def signal_stub_length(net_name: str, *, min_len: float = 40.0, max_len: float = 110.0) -> float:
    """Compute a 10-grid-aligned horizontal wire length that neatly underlines a signal NetLabel."""
    est = len((net_name or "").strip()) * 6.8 + 14.0
    clamped = max(min_len, min(max_len, est))
    return snap_grid(clamped, MAJOR_GRID)


def extract_sheet_bounds_from_esch2(esch2_path: Path) -> tuple[Rect, list[Rect]]:
    """Parse exact sheet safe area and title-block exclusion boxes from a page `.esch2` file."""
    sheet_bounds = DEFAULT_SHEET_BOUNDS
    title_blocks: list[Rect] = []
    if not esch2_path.is_file():
        return sheet_bounds, [DEFAULT_TITLE_BLOCK]

    is_a3 = False
    is_a2 = False
    attr_width: float | None = None
    attr_height: float | None = None
    try:
        for raw_line in esch2_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "||" not in raw_line:
                continue
            head_s, body_s = raw_line.split("||", 1)
            body_s = body_s.rstrip("|").strip()
            if not body_s.startswith("{"):
                continue
            head = json.loads(head_s)
            rec_type = head.get("type")
            if rec_type == "META":
                body = json.loads(body_s)
                title = str(body.get("title") or "")
                if "A3" in title.upper():
                    is_a3 = True
                    sheet_bounds = (45.0, 40.0, 1610.0, 1130.0)
                elif "A2" in title.upper():
                    is_a2 = True
                    sheet_bounds = (45.0, 40.0, 2280.0, 1620.0)
            elif rec_type == "ATTR":
                body = json.loads(body_s)
                akey = str(body.get("key") or "")
                aval = body.get("value")
                if akey in ("Width", "Height") and aval not in (None, ""):
                    try:
                        fval = float(aval)
                    except (TypeError, ValueError):
                        fval = -1.0
                    if 400.0 <= fval <= 6000.0:
                        if akey == "Width":
                            attr_width = fval
                        else:
                            attr_height = fval
            elif rec_type == "TABLE":
                body = json.loads(body_s)
                sx = body.get("startX")
                sy = body.get("startY")
                rows = body.get("rowSizes") or []
                cols = body.get("colSizes") or []
                # Only accept world-space lower-right title tables (ignore symbol-local negative startY)
                if sx is not None and sy is not None and rows and cols and float(sx) >= 300.0 and 40.0 <= float(sy) <= 350.0:
                    w = sum(float(c) for c in cols)
                    h = sum(float(r) for r in rows)
                    if 300.0 <= w <= 950.0 and 60.0 <= h <= 350.0:
                        tb_y0 = max(0.0, float(sy) - h - 25.0)
                        tb_y1 = float(sy) + 30.0
                        if tb_y1 > tb_y0:
                            title_blocks.append((float(sx) - 25.0, tb_y0, float(sx) + w + 20.0, tb_y1))
            elif rec_type == "PART" and not title_blocks:
                body = json.loads(body_s)
                bb = body.get("BBOX")
                if isinstance(bb, list) and len(bb) == 4:
                    x0, y0, x1, y1 = (float(v) for v in bb)
                    lx, rx = min(x0, x1), max(x0, x1)
                    by, ty = min(y0, y1), max(y0, y1)
                    bw, bh = rx - lx, ty - by
                    # Lower-right title block only (strictly exclude full-sheet outer drawing borders!)
                    if 420.0 <= bw <= 950.0 and 100.0 <= bh <= 350.0 and lx >= 350.0 and by <= 40.0:
                        title_blocks.append((lx - 25.0, 0.0, rx + 20.0, ty + 30.0))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("解析图框几何信息 %s 失败，将使用默认图框边界: %s", esch2_path, exc)

    # Parametric sheet frame ATTRs (`Width` / `Height`) are authoritative over template META titles
    # (e.g., JLCEDA Pro v4.1.128 newly created pages embed `Sheet-Symbol_A2` resized to 1170x825).
    if attr_width is not None and attr_height is not None:
        sheet_bounds = (45.0, 40.0, attr_width - 45.0, attr_height - 40.0)
        if not title_blocks:
            tb_w = min(735.0, attr_width * 0.65)
            title_blocks.append((attr_width - tb_w, 0.0, attr_width + 10.0, 220.0))
    elif not title_blocks:
        if is_a2:
            title_blocks.append((1550.0, 0.0, 2340.0, 220.0))
        elif is_a3:
            title_blocks.append((919.5, 0.0, 1665.5, 220.5))
        else:
            title_blocks.append(DEFAULT_TITLE_BLOCK)
    return sheet_bounds, title_blocks


class PageObstacleMap:
    """Full-canvas 2D collision map per schematic page (frame, title block, components, wires, flags, labels)."""

    def __init__(
        self,
        *,
        sheet_bounds: Rect = DEFAULT_SHEET_BOUNDS,
        title_blocks: list[Rect] | None = None,
    ) -> None:
        self.sheet_bounds = sheet_bounds
        self.obstacles: list[Rect] = list(title_blocks if title_blocks is not None else [DEFAULT_TITLE_BLOCK])
        self.component_boxes: list[Rect] = []
        self.wire_boxes: list[Rect] = []

    def add_component_box(self, box: Rect, *, margin_x: float = 28.0, margin_y: float = 24.0) -> None:
        inflated = inflate_rect(box, margin_x, margin_y)
        self.component_boxes.append(box)
        self.obstacles.append(inflated)

    def add_wire_polyline(self, points: list[list[float]], *, pad: float = 14.0) -> None:
        if len(points) == 1:
            x, y = float(points[0][0]), float(points[0][1])
            b = (x - pad, y - pad, x + pad, y + pad)
            self.wire_boxes.append(b)
            self.obstacles.append(b)
            return
        for i in range(len(points) - 1):
            p0 = (float(points[i][0]), float(points[i][1]))
            p1 = (float(points[i + 1][0]), float(points[i + 1][1]))
            b = _segment_bbox(p0, p1, pad=pad)
            self.wire_boxes.append(b)
            self.obstacles.append(b)

    def add_canvas_elements(self, elements: list[CanvasElement]) -> None:
        """Populate obstacles from live `eda.sch_Document.getElementsInRegion` primitives."""
        for el in elements:
            t = el.type
            if t == "Wire" and el.line:
                self.add_wire_polyline(el.line, pad=14.0)
            elif t == "NetFlag" and el.x is not None and el.y is not None:
                self.obstacles.append((el.x - 28.0, el.y - 28.0, el.x + 28.0, el.y + 30.0))
            elif t == "NetLabel" and el.x is not None and el.y is not None:
                w = max(45.0, len(el.net or el.text) * 6.5 + 10.0)
                self.obstacles.append((el.x - 8.0, el.y - 12.0, el.x + w, el.y + 18.0))
            elif t == "Text" and el.x is not None and el.y is not None:
                w = max(40.0, len(el.text) * 8.0)
                self.obstacles.append((el.x - 10.0, el.y - 15.0, el.x + w, el.y + 20.0))
            elif t == "Component" and el.designator and el.x is not None and el.y is not None:
                # Fallback footprint guard in case .esch2 bbox wasn't available
                self.obstacles.append((el.x - 36.0, el.y - 30.0, el.x + 36.0, el.y + 30.0))

    def reserve(self, rect: Rect) -> None:
        """Reserve a newly placed sub-circuit envelope so subsequent placements never collide."""
        self.obstacles.append(rect)

    def is_rect_free(self, rect: Rect) -> bool:
        sx0, sy0, sx1, sy1 = self.sheet_bounds
        if rect[0] < sx0 or rect[1] < sy0 or rect[2] > sx1 or rect[3] > sy1:
            return False
        return not any(rects_overlap(rect, obs) for obs in self.obstacles)

    def is_wire_clear(
        self,
        points: list[tuple[float, float]],
        *,
        exclude_points: list[tuple[float, float]] | None = None,
        clearance: float = 6.0,
    ) -> bool:
        """Check whether an orthogonal wire polyline stays clear of unrelated component bodies."""
        excl = exclude_points or []
        for i in range(len(points) - 1):
            p0, p1 = points[i], points[i + 1]
            seg_box = _segment_bbox(p0, p1, pad=clearance)
            for cbox in self.component_boxes:
                if not rects_overlap(seg_box, cbox):
                    continue
                # Allow touching only if one of the endpoints is intentionally a pin on this component
                if any(
                    (cbox[0] - 25.0 <= ep[0] <= cbox[2] + 25.0 and cbox[1] - 25.0 <= ep[1] <= cbox[3] + 25.0)
                    for ep in excl
                ):
                    continue
                return False
        return True

    def find_local_block_origin(
        self,
        *,
        block_width: float,
        block_height: float,
        anchor: tuple[float, float] | None = None,
        prefer_side: str = "",
        step: float = 20.0,
    ) -> tuple[float, float]:
        """Find the nearest collision-free 10-grid bottom-left origin `(x0, y0)` for a sub-circuit block.

        Searches near `anchor` first (respecting `prefer_side`), strictly staying inside sheet bounds
        and outside the title block and all existing components/wires/labels.
        """
        sx0, sy0, sx1, sy1 = self.sheet_bounds
        min_x = int(snap_grid(sx0, MAJOR_GRID))
        max_x = int(snap_grid(sx1 - block_width, MAJOR_GRID))
        min_y = int(snap_grid(sy0, MAJOR_GRID))
        max_y = int(snap_grid(sy1 - block_height, MAJOR_GRID))

        best_pt: tuple[float, float] | None = None
        best_score = float("inf")

        if anchor is not None:
            ax, ay = anchor
            side = prefer_side.strip().lower()
            # Scan a generous local neighborhood first, then whole sheet if needed
            for radius in (260, 520, 1200):
                rx0 = max(min_x, int(snap_grid(ax - radius - block_width / 2, step)))
                rx1 = min(max_x, int(snap_grid(ax + radius, step)))
                ry0 = max(min_y, int(snap_grid(ay - radius - block_height / 2, step)))
                ry1 = min(max_y, int(snap_grid(ay + radius, step)))
                for y in range(ry0, ry1 + 1, int(step)):
                    for x in range(rx0, rx1 + 1, int(step)):
                        cand: Rect = (float(x), float(y), float(x) + block_width, float(y) + block_height)
                        if not self.is_rect_free(cand):
                            continue
                        cx = x + block_width / 2.0
                        cy = y + block_height / 2.0
                        dist = abs(cx - ax) + abs(cy - ay)
                        # Directional preference: keep pull-downs/pull-ups on the natural pin side
                        dir_pen = 0.0
                        if side == "left" and cx > ax:
                            dir_pen += 120.0
                        elif side == "right" and cx < ax:
                            dir_pen += 120.0
                        elif side == "top" and cy < ay:
                            dir_pen += 90.0
                        elif side == "bottom" and cy > ay:
                            dir_pen += 90.0
                        # Mild preference for tidy mid/upper region over very bottom strip
                        if y < 240:
                            dir_pen += 60.0
                        score = dist + dir_pen
                        if score < best_score:
                            best_score = score
                            best_pt = (float(x), float(y))
                if best_pt is not None:
                    return best_pt

        # Clean structured top-down scan across upper/mid sheet (always avoids title block)
        for y in range(max_y, min_y - 1, -int(step)):
            for x in range(min_x, max_x + 1, int(step)):
                cand = (float(x), float(y), float(x) + block_width, float(y) + block_height)
                if self.is_rect_free(cand):
                    return float(x), float(y)

        # Last-resort fallback inside safe upper band
        return snap_grid(sx0 + 40.0, MAJOR_GRID), snap_grid(max(sy0 + 220.0, sy1 - block_height - 20.0), MAJOR_GRID)


class SchematicLayoutPlanner:
    """Multi-page schematic layout coordinator backed by `.esch2` bounds and live canvas obstacles."""

    def __init__(
        self,
        ir: SchematicIR,
        *,
        proj_dir: Path | None = None,
        canvas_elements_by_page: dict[str, list[CanvasElement]] | None = None,
    ) -> None:
        self.ir = ir
        self.proj_dir = proj_dir
        self.default_page = ir.page_name or "P1"
        self.used_designators: set[str] = {c.designator.upper() for c in ir.components}
        self.pages: dict[str, PageObstacleMap] = {}
        self._canvas_elements = canvas_elements_by_page or {}

        # Pre-seed pages present in IR
        page_names = {c.page_name or self.default_page for c in ir.components} | {self.default_page}
        for pname in page_names:
            self._init_page(pname)

    def _find_esch2_for_page(self, page_name: str) -> Path | None:
        if self.proj_dir is None:
            return None
        matches = list((self.proj_dir / "sch").rglob(f"{page_name}.esch2"))
        return matches[0] if matches else None

    def _init_page(self, page_name: str) -> PageObstacleMap:
        if page_name in self.pages:
            return self.pages[page_name]
        esch2 = self._find_esch2_for_page(page_name)
        sheet_bounds, title_blocks = (
            extract_sheet_bounds_from_esch2(esch2)
            if esch2 is not None
            else (DEFAULT_SHEET_BOUNDS, [DEFAULT_TITLE_BLOCK])
        )
        omap = PageObstacleMap(sheet_bounds=sheet_bounds, title_blocks=title_blocks)

        for c in self.ir.components:
            if (c.page_name or self.default_page) != page_name:
                continue
            if c.bbox is not None:
                omap.add_component_box(c.bbox, margin_x=32.0, margin_y=26.0)
            elif c.x is not None and c.y is not None:
                omap.add_component_box((c.x - 45.0, c.y - 30.0, c.x + 45.0, c.y + 30.0), margin_x=25.0, margin_y=20.0)

        if page_name in self._canvas_elements:
            omap.add_canvas_elements(self._canvas_elements[page_name])

        self.pages[page_name] = omap
        return omap

    def page_map(self, page_name: str | None = None) -> PageObstacleMap:
        return self._init_page(page_name or self.default_page)

    def next_designator(self, prefix: str) -> str:
        """Allocate the next unused component designator starting at <prefix>901."""
        idx = 901
        while f"{prefix.upper()}{idx}" in self.used_designators:
            idx += 1
        des = f"{prefix.upper()}{idx}"
        self.used_designators.add(des)
        return des

    def component_anchor(
        self,
        comp: ComponentIR | None,
        *,
        pin_geom: PinGeometry | None = None,
    ) -> tuple[tuple[float, float] | None, str]:
        """Return `(anchor_xy, preferred_side)` from an exact pin geometry or parent component bbox."""
        if pin_geom is not None:
            return (pin_geom.x, pin_geom.y), (pin_geom.side or "")
        if comp is None:
            return None, ""
        if comp.bbox is not None:
            x0, y0, x1, y1 = comp.bbox
            return ((x0 + x1) / 2.0, (y0 + y1) / 2.0), ""
        if comp.x is not None and comp.y is not None:
            return (comp.x, comp.y), ""
        return None, ""

    def allocate_group_columns(
        self,
        *,
        count: int,
        col_pitch: float = 130.0,
        block_height: float = 130.0,
        left_pad: float = 70.0,
        right_pad: float = 60.0,
        page_name: str | None = None,
        anchor: tuple[float, float] | None = None,
        prefer_side: str = "",
    ) -> list[tuple[float, float]]:
        """Allocate `count` horizontally aligned vertical-subcircuit center coordinates `(cx, cy)`."""
        omap = self.page_map(page_name)
        n = max(1, count)
        total_w = left_pad + right_pad + (n - 1) * col_pitch
        x0, y0 = omap.find_local_block_origin(
            block_width=total_w,
            block_height=block_height,
            anchor=anchor,
            prefer_side=prefer_side,
        )
        omap.reserve((x0, y0, x0 + total_w, y0 + block_height))
        cy = snap_grid(y0 + block_height / 2.0, MAJOR_GRID)
        centers = [
            (snap_grid(x0 + left_pad + i * col_pitch, MAJOR_GRID), cy)
            for i in range(n)
        ]
        return centers

    def allocate_reset_totem_center(
        self,
        *,
        page_name: str | None = None,
        anchor: tuple[float, float] | None = None,
        prefer_side: str = "",
    ) -> tuple[float, float]:
        """Allocate center `(cx, cy)` for a unified vertical Reset RC totem-pole (R @ cy+40, C @ cy-40)."""
        omap = self.page_map(page_name)
        block_w, block_h = 150.0, 230.0
        x0, y0 = omap.find_local_block_origin(
            block_width=block_w,
            block_height=block_h,
            anchor=anchor,
            prefer_side=prefer_side,
        )
        omap.reserve((x0, y0, x0 + block_w, y0 + block_h))
        return snap_grid(x0 + 80.0, MAJOR_GRID), snap_grid(y0 + 115.0, MAJOR_GRID)


# ----------------------------------------------------------------------
# Native Power / Ground Symbol & Vertical Sub-Circuit Synthesis Helpers
# ----------------------------------------------------------------------


def attach_net_endpoint(
    client: EdaClient,
    handle: SessionHandle,
    *,
    pin_x: float,
    pin_y: float,
    net_name: str,
    direction: Literal["up", "down", "left", "right"],
    ir: SchematicIR | None = None,
    page_name: str | None = None,
    power_stub: float = 10.0,
    ground_side_style: Literal["down", "sideways"] = "down",
) -> None:
    """Connect a component pin cleanly using a native Power/Ground NetFlag (never text labels for rails)
    or a neatly underlined horizontal signal NetLabel.

    Always starts wires at the exact un-snapped `(pin_x, pin_y)` returned by `get_pin_geometry` so
    half-grid IC pins never lose connectivity.
    """
    flag_type = classify_net_flag(net_name, ir)
    px, py = float(pin_x), float(pin_y)

    if flag_type == "Power":
        if direction == "up":
            ex, ey = px, snap_grid(py + power_stub, FINE_GRID)
            client.add_wire(handle, points=[[px, py], [ex, ey]], page_name=page_name)
            client.add_net_flag(handle, flag_type="Power", net=net_name, x=ex, y=ey, rotation=0, page_name=page_name)
        elif direction == "down":
            ex, ey = px, snap_grid(py - power_stub, FINE_GRID)
            client.add_wire(handle, points=[[px, py], [ex, ey]], page_name=page_name)
            client.add_net_flag(handle, flag_type="Power", net=net_name, x=ex, y=ey, rotation=180, page_name=page_name)
        else:
            dx = -20.0 if direction == "left" else 20.0
            mx = snap_grid(px + dx, FINE_GRID)
            ey = snap_grid(py + 15.0, FINE_GRID)
            client.add_wire(handle, points=[[px, py], [mx, py], [mx, ey]], page_name=page_name)
            client.add_net_flag(handle, flag_type="Power", net=net_name, x=mx, y=ey, rotation=0, page_name=page_name)
        return

    if flag_type in {"Ground", "AnalogGround", "ProtectGround"}:
        if direction == "down":
            ex, ey = px, snap_grid(py - power_stub, FINE_GRID)
            client.add_wire(handle, points=[[px, py], [ex, ey]], page_name=page_name)
            client.add_net_flag(handle, flag_type=flag_type, net=net_name, x=ex, y=ey, rotation=0, page_name=page_name)
        elif direction == "up":
            ex, ey = px, snap_grid(py + power_stub, FINE_GRID)
            client.add_wire(handle, points=[[px, py], [ex, ey]], page_name=page_name)
            client.add_net_flag(handle, flag_type=flag_type, net=net_name, x=ex, y=ey, rotation=180, page_name=page_name)
        elif ground_side_style == "sideways":
            dx = -20.0 if direction == "left" else 20.0
            mx = snap_grid(px + dx, FINE_GRID)
            rot = 270 if direction == "left" else 90
            client.add_wire(handle, points=[[px, py], [mx, py]], page_name=page_name)
            client.add_net_flag(handle, flag_type=flag_type, net=net_name, x=mx, y=py, rotation=rot, page_name=page_name)
        else:
            dx = -20.0 if direction == "left" else 20.0
            mx = snap_grid(px + dx, FINE_GRID)
            ey = snap_grid(py - 15.0, FINE_GRID)
            client.add_wire(handle, points=[[px, py], [mx, py], [mx, ey]], page_name=page_name)
            client.add_net_flag(handle, flag_type=flag_type, net=net_name, x=mx, y=ey, rotation=0, page_name=page_name)
        return

    # Signal net: horizontal underlined stub (LEFT by default to avoid right-side component designator text)
    stub = signal_stub_length(net_name)
    if direction == "up":
        my = snap_grid(py + 10.0, FINE_GRID)
        ex = snap_grid(px - stub, MAJOR_GRID)
        client.add_wire(handle, points=[[px, py], [px, my], [ex, my]], page_name=page_name)
        client.add_net_label(handle, x=ex, y=my, net=net_name, rotation=0, page_name=page_name)
    elif direction == "down":
        my = snap_grid(py - 10.0, FINE_GRID)
        ex = snap_grid(px - stub, MAJOR_GRID)
        client.add_wire(handle, points=[[px, py], [px, my], [ex, my]], page_name=page_name)
        client.add_net_label(handle, x=ex, y=my, net=net_name, rotation=0, page_name=page_name)
    elif direction == "left":
        ex = snap_grid(px - stub, MAJOR_GRID)
        client.add_wire(handle, points=[[px, py], [ex, py]], page_name=page_name)
        client.add_net_label(handle, x=ex, y=py, net=net_name, rotation=0, page_name=page_name)
    else:  # right
        ex = snap_grid(px + stub, MAJOR_GRID)
        client.add_wire(handle, points=[[px, py], [ex, py]], page_name=page_name)
        client.add_net_label(handle, x=snap_grid(px + 10.0, FINE_GRID), y=py, net=net_name, rotation=0, page_name=page_name)


def _split_top_bottom_pins(pins: list[PinGeometry]) -> tuple[PinGeometry, PinGeometry]:
    if len(pins) < 2:
        raise RuntimeError(f"Expected >=2 pins for vertical passive, got {len(pins)}")
    ordered = sorted(pins[:2], key=lambda p: p.y, reverse=True)
    return ordered[0], ordered[1]


def _try_direct_l_route(
    client: EdaClient,
    handle: SessionHandle,
    *,
    omap: PageObstacleMap,
    src_pin: PinGeometry,
    dst_xy: tuple[float, float],
    net_name: str,
    label_if_floating: bool,
    page_name: str | None = None,
    max_dist: float = 170.0,
) -> bool:
    """Attempt a clean 1-bend orthogonal wire directly from `src_pin` to `dst_xy` without crossing obstacles."""
    sx, sy = float(src_pin.x), float(src_pin.y)
    dx, dy = float(dst_xy[0]), float(dst_xy[1])
    if abs(sx - dx) + abs(sy - dy) > max_dist:
        return False

    side = (src_pin.side or "").strip().lower()
    # Ensure wire exits `src_pin` strictly outward along its side (never backs across the IC body)
    if side == "left" and dx > sx - 10.0:
        return False
    if side == "right" and dx < sx + 10.0:
        return False

    # Horizontal-first L-corner: exits IC pin horizontally, turns vertically into passive top/bottom pin
    corner = (dx, sy)
    pts: list[tuple[float, float]] = [(sx, sy), corner, (dx, dy)]
    if not omap.is_wire_clear(pts, exclude_points=[(sx, sy), (dx, dy)]):
        return False

    client.add_wire(handle, points=[[p[0], p[1]] for p in pts], page_name=page_name)
    omap.add_wire_polyline([[p[0], p[1]] for p in pts], pad=10.0)
    if label_if_floating and net_name:
        lx = snap_grid(min(sx, dx) + 10.0, FINE_GRID)
        if abs(dx - sx) >= 30.0:
            client.add_net_label(handle, x=lx, y=sy, net=net_name, rotation=0, page_name=page_name)
    return True


def wire_vertical_pull_resistor(
    client: EdaClient,
    handle: SessionHandle,
    *,
    primitive_id: str,
    signal_net: str,
    rail_net: str,
    ir: SchematicIR | None = None,
    omap: PageObstacleMap | None = None,
    direct_pin: PinGeometry | None = None,
    pin_was_floating: bool = False,
    page_name: str | None = None,
) -> bool:
    """Wire a vertically oriented (`rotation=90`) pull-up or pull-down resistor with native Power/Ground flags.

    Returns True if `direct_pin` was connected via a direct L-wire (caller can skip separate floating-pin stub).
    """
    pins = client.get_pin_geometry(handle, primitive_id, page_name=page_name)
    top_pin, bot_pin = _split_top_bottom_pins(pins)
    rail_flag = classify_net_flag(rail_net, ir)
    is_pulldown = rail_flag in {"Ground", "AnalogGround", "ProtectGround"} or is_ground_net(rail_net)

    direct_connected = False
    if is_pulldown:
        # Top = signal, Bottom = Ground symbol pointing DOWN
        if direct_pin is not None and omap is not None:
            direct_connected = _try_direct_l_route(
                client,
                handle,
                omap=omap,
                src_pin=direct_pin,
                dst_xy=(top_pin.x, top_pin.y),
                net_name=signal_net,
                label_if_floating=pin_was_floating,
                page_name=page_name,
            )
        if not direct_connected:
            attach_net_endpoint(
                client,
                handle,
                pin_x=top_pin.x,
                pin_y=top_pin.y,
                net_name=signal_net,
                direction="up",
                ir=ir,
                page_name=page_name,
            )
        attach_net_endpoint(
            client,
            handle,
            pin_x=bot_pin.x,
            pin_y=bot_pin.y,
            net_name=rail_net,
            direction="down",
            ir=ir,
            page_name=page_name,
        )
    else:
        # Pull-up: Top = Power symbol pointing UP, Bottom = signal
        attach_net_endpoint(
            client,
            handle,
            pin_x=top_pin.x,
            pin_y=top_pin.y,
            net_name=rail_net,
            direction="up",
            ir=ir,
            page_name=page_name,
        )
        if direct_pin is not None and omap is not None:
            direct_connected = _try_direct_l_route(
                client,
                handle,
                omap=omap,
                src_pin=direct_pin,
                dst_xy=(bot_pin.x, bot_pin.y),
                net_name=signal_net,
                label_if_floating=pin_was_floating,
                page_name=page_name,
            )
        if not direct_connected:
            attach_net_endpoint(
                client,
                handle,
                pin_x=bot_pin.x,
                pin_y=bot_pin.y,
                net_name=signal_net,
                direction="down",
                ir=ir,
                page_name=page_name,
            )
    return direct_connected


def wire_vertical_decoupling_cap(
    client: EdaClient,
    handle: SessionHandle,
    *,
    primitive_id: str,
    rail_net: str,
    ground_net: str,
    ir: SchematicIR | None = None,
    page_name: str | None = None,
) -> None:
    """Wire a vertically oriented (`rotation=90`) decoupling cap: Power flag on top, Ground flag on bottom."""
    pins = client.get_pin_geometry(handle, primitive_id, page_name=page_name)
    top_pin, bot_pin = _split_top_bottom_pins(pins)
    attach_net_endpoint(
        client,
        handle,
        pin_x=top_pin.x,
        pin_y=top_pin.y,
        net_name=rail_net,
        direction="up",
        ir=ir,
        page_name=page_name,
    )
    attach_net_endpoint(
        client,
        handle,
        pin_x=bot_pin.x,
        pin_y=bot_pin.y,
        net_name=ground_net,
        direction="down",
        ir=ir,
        page_name=page_name,
    )


def wire_vertical_reset_rc_totem(
    client: EdaClient,
    handle: SessionHandle,
    *,
    res_primitive_id: str,
    cap_primitive_id: str,
    signal_net: str,
    rail_net: str,
    ground_net: str,
    ir: SchematicIR | None = None,
    omap: PageObstacleMap | None = None,
    direct_pin: PinGeometry | None = None,
    pin_was_floating: bool = False,
    page_name: str | None = None,
) -> bool:
    """Wire a cohesive vertical Reset RC totem-pole: Power -> R -> midpoint tap (signal) -> C -> Ground."""
    r_top, r_bot = _split_top_bottom_pins(client.get_pin_geometry(handle, res_primitive_id, page_name=page_name))
    c_top, c_bot = _split_top_bottom_pins(client.get_pin_geometry(handle, cap_primitive_id, page_name=page_name))

    # 1. Power flag above R
    attach_net_endpoint(
        client,
        handle,
        pin_x=r_top.x,
        pin_y=r_top.y,
        net_name=rail_net,
        direction="up",
        ir=ir,
        page_name=page_name,
    )

    # 2. Create real JLCEDA T-junction connecting R_bot <-> C_top <-> signal branch
    cx = float(r_bot.x)
    r_by = float(r_bot.y)
    c_ty = float(c_top.y)
    mid_y = snap_grid((r_by + c_ty) / 2.0, MAJOR_GRID)
    if mid_y >= r_by or mid_y <= c_ty:
        mid_y = snap_grid((r_by + c_ty) / 2.0, FINE_GRID)

    # 3. Check if direct L-route to floating MCU reset pin is clear; else clean left-underlined stub
    direct_pts: list[list[float]] | None = None
    if direct_pin is not None and omap is not None:
        sx, sy = float(direct_pin.x), float(direct_pin.y)
        side = (direct_pin.side or "").strip().lower()
        side_ok = not ((side == "left" and cx > sx - 10.0) or (side == "right" and cx < sx + 10.0))
        if side_ok and abs(sx - cx) + abs(sy - mid_y) <= 170.0:
            # Horizontal exit from pin -> vertical turn at x=(sx+cx)/2 or directly to (cx, mid_y)
            cand_pts: list[tuple[float, float]] = (
                [(sx, sy), (cx, mid_y)]
                if abs(sy - mid_y) < 1e-3
                else [(sx, sy), (snap_grid((sx + cx) / 2.0, MAJOR_GRID), sy), (snap_grid((sx + cx) / 2.0, MAJOR_GRID), mid_y), (cx, mid_y)]
            )
            if omap.is_wire_clear(cand_pts, exclude_points=[(sx, sy), (cx, mid_y)]):
                direct_pts = [[p[0], p[1]] for p in cand_pts]

    direct_connected = False
    stub = signal_stub_length(signal_net)
    ex = snap_grid(cx - stub, MAJOR_GRID)
    if direct_pts is not None:
        branch_seg = direct_pts
        direct_connected = True
    else:
        branch_seg = [[cx, mid_y], [ex, mid_y]]

    if hasattr(client, "add_canvas_wires"):
        # Native canvas wires -> automatic real red JUNCTION dot, 0 wire warnings, 100% connected netlist!
        client.add_canvas_wires(
            handle,
            segments=[[[cx, r_by], [cx, c_ty]], branch_seg],
            page_name=page_name,
        )
    else:
        # Unit-test fallback (single continuous Source polyline with explicit midpoint junction)
        folded = [[cx, r_by], [cx, mid_y], *branch_seg, [cx, mid_y], [cx, c_ty]]
        client.add_wire(handle, points=folded, page_name=page_name)

    if direct_connected and direct_pts is not None:
        if omap is not None:
            omap.add_wire_polyline(direct_pts, pad=10.0)
        if pin_was_floating and signal_net:
            lx = snap_grid(min(direct_pts[0][0], direct_pts[1][0]) + 10.0, FINE_GRID)
            if abs(direct_pts[1][0] - direct_pts[0][0]) >= 30.0:
                client.add_net_label(handle, x=lx, y=direct_pts[0][1], net=signal_net, rotation=0, page_name=page_name)
    else:
        client.add_net_label(handle, x=ex, y=mid_y, net=signal_net, rotation=0, page_name=page_name)

    # 4. Ground flag below C
    attach_net_endpoint(
        client,
        handle,
        pin_x=c_bot.x,
        pin_y=c_bot.y,
        net_name=ground_net,
        direction="down",
        ir=ir,
        page_name=page_name,
    )
    return direct_connected
