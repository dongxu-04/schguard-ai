"""Deterministic Probe-and-Snap pin-grid alignment and multi-page 2D zone shelf placement."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from schguard.core.ir import SchematicIR
from schguard.eco.layout import (
    DEFAULT_SHEET_BOUNDS,
    DEFAULT_TITLE_BLOCK,
    MAJOR_GRID,
    PageObstacleMap,
    Rect,
    extract_sheet_bounds_from_esch2,
    snap_grid,
)
from schguard.eda import CanvasElement, DeviceRecord, EdaClient, EdaCliError, PinGeometry, SessionHandle

from .spec import PlacedComponentRecord


def _nearest_grid_delta(coord: float, grid: float = MAJOR_GRID) -> float:
    """Return signed offset in `(-grid/2, +grid/2]` that shifts `coord` onto an exact `grid` multiple.

    Half-grid ties (e.g. `295.0` for `grid=10.0`) deterministically shift `+grid/2` (`+5.0`) so
    repeated calculations are identical across platforms.
    """
    rem = coord % grid
    if abs(rem) < 1e-4 or abs(rem - grid) < 1e-4:
        return 0.0
    if abs(rem - grid / 2.0) < 1e-4:
        return round(grid / 2.0, 4)
    if rem < grid / 2.0:
        return round(-rem, 4)
    return round(grid - rem, 4)


def compute_pin_grid_shift(
    pins: list[PinGeometry],
    *,
    grid: float = MAJOR_GRID,
) -> tuple[float, float]:
    """Compute `(dx, dy)` shift that aligns the dominant pin lattice of a symbol onto exact `grid`.

    Uses majority vote across ALL pins so a single center thermal pad (e.g. bottom EP) never
    overrides the main left/right pin lattice of an IC symbol.
    """
    if not pins:
        return 0.0, 0.0

    dx_counts = Counter(_nearest_grid_delta(p.x, grid) for p in pins)
    dy_counts = Counter(_nearest_grid_delta(p.y, grid) for p in pins)

    # Pick most frequent shift; tie-break toward smaller |delta| then positive delta
    dx = min(dx_counts.items(), key=lambda kv: (-kv[1], abs(kv[0]), -kv[0]))[0]
    dy = min(dy_counts.items(), key=lambda kv: (-kv[1], abs(kv[0]), -kv[0]))[0]
    return float(dx), float(dy)


def are_pins_grid_aligned(
    pins: list[PinGeometry],
    *,
    grid: float = MAJOR_GRID,
    allow_mixed_symbol_parity: bool = True,
) -> bool:
    """Return True if pins are optimally aligned onto `grid`.

    For standard uniform-parity symbols, EVERY pin must sit on an exact multiple of `grid`.
    For official LCSC symbols whose internal pin definitions mix `0` and `grid/2` parity
    (e.g. `SY8113BADC`, `ESP32-S3-WROOM-1`), no rigid translation can place all pins on
    `grid` simultaneously; when `allow_mixed_symbol_parity=True`, those symbols pass iff
    their dominant pin lattice has zero residual shift `(0, 0)` and every pin sits on `grid/2`.
    """
    if not pins:
        return True
    exact_all = all(
        abs(_nearest_grid_delta(p.x, grid)) < 1e-3 and abs(_nearest_grid_delta(p.y, grid)) < 1e-3
        for p in pins
    )
    if exact_all or not allow_mixed_symbol_parity:
        return exact_all

    # Detect whether the symbol itself has heterogeneous internal pin parity modulo `grid`.
    x_rems = {round(p.x % grid, 3) for p in pins}
    y_rems = {round(p.y % grid, 3) for p in pins}
    if len(x_rems) <= 1 and len(y_rems) <= 1:
        return False

    dx, dy = compute_pin_grid_shift(pins, grid=grid)
    if abs(dx) >= 1e-3 or abs(dy) >= 1e-3:
        return False
    half = grid / 2.0
    return all(
        abs(_nearest_grid_delta(p.x, half)) < 1e-3 and abs(_nearest_grid_delta(p.y, half)) < 1e-3
        for p in pins
    )


_CRYSTAL_FREQUENCY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(MHz|kHz)", re.IGNORECASE)


def _normalize_crystal_frequency_text(text: str) -> str:
    """Collapse verbose catalog crystal descriptions (e.g. ``8Mhz/20PF/...``) to ``8MHz``."""
    match = _CRYSTAL_FREQUENCY_RE.search(text)
    if match is None:
        return text
    value = float(match.group(1))
    value_txt = f"{value:g}"
    unit = "MHz" if match.group(2).lower() == "mhz" else "kHz"
    return f"{value_txt}{unit}"


def resolve_device_display_value(device: DeviceRecord, *, category: str = "") -> str:
    """Choose the concrete label text displayed next to a placed component.

    Preference order: the library's human-readable electrical value (``100nF``, ``22pF``,
    ``10kΩ``), then the manufacturer part number, then the cleaned library device name.
    Formula strings (``={Value}``) are never returned verbatim. Verbose slash-delimited
    crystal descriptions are normalized to a concise frequency label such as ``8MHz``.
    """
    value = (device.value or "").strip()
    if value and not value.startswith("="):
        text = value
    else:
        mpn = (device.mpn or "").strip()
        if mpn and not mpn.startswith("="):
            text = mpn
        else:
            name = (device.name or "").strip()
            if name.startswith("="):
                return ""
            text = re.sub(r"_C\d+$", "", name)

    is_crystal_category = category.strip().lower() == "crystal"
    looks_like_verbose_crystal = (
        "/" in text and len(text) > 18 and _CRYSTAL_FREQUENCY_RE.search(text) is not None
    )
    if is_crystal_category or looks_like_verbose_crystal:
        if _CRYSTAL_FREQUENCY_RE.search(text) is not None:
            return _normalize_crystal_frequency_text(text)
    return text


def place_component_grid_aligned(
    eda: EdaClient,
    handle: SessionHandle,
    *,
    device: DeviceRecord,
    designator: str,
    x: float,
    y: float,
    rotation: int = 0,
    mirror: bool = False,
    page_name: str | None = None,
    role: str = "",
    block_id: str = "",
    category: str = "",
    grid: float = MAJOR_GRID,
    shift_cache: dict[tuple[str, int, bool], tuple[float, float]] | None = None,
) -> tuple[PlacedComponentRecord, list[PinGeometry]]:
    """Place a component and Probe-and-Snap align its pins onto the exact 10-unit electrical grid.

    Uses `remove_component` + clean `add_component` (rather than `update_component`, which strips
    Device/Footprint bindings in JLCEDA Pro v4.1.128) and caches `(dx, dy)` per part orientation.
    """
    cache_key = ((device.lcsc_id or device.name or "").upper(), int(rotation), bool(mirror))
    x0 = snap_grid(x, grid)
    y0 = snap_grid(y, grid)

    cached_shift = shift_cache.get(cache_key) if shift_cache is not None else None
    if cached_shift is not None:
        dx, dy = cached_shift
        final_x = round(x0 + dx, 4)
        final_y = round(y0 + dy, 4)
        added = eda.add_component(
            handle,
            library_uuid=device.library_uuid,
            name=device.name,
            x=final_x,
            y=final_y,
            designator=designator,
            rotation=rotation,
            mirror=mirror,
            page_name=page_name,
        )
        pid = str(added.get("primitiveId") or "")
        pins = eda.get_pin_geometry(handle, pid, page_name=page_name)
    else:
        added = eda.add_component(
            handle,
            library_uuid=device.library_uuid,
            name=device.name,
            x=x0,
            y=y0,
            designator=designator,
            rotation=rotation,
            mirror=mirror,
            page_name=page_name,
        )
        pid = str(added.get("primitiveId") or "")
        pins = eda.get_pin_geometry(handle, pid, page_name=page_name)

        dx, dy = compute_pin_grid_shift(pins, grid=grid)
        final_x, final_y = x0, y0
        if (abs(dx) > 1e-4 or abs(dy) > 1e-4) and pid:
            final_x = round(x0 + dx, 4)
            final_y = round(y0 + dy, 4)
            if hasattr(eda, "remove_component"):
                eda.remove_component(handle, primitive_id=pid, page_name=page_name)
                added2 = eda.add_component(
                    handle,
                    library_uuid=device.library_uuid,
                    name=device.name,
                    x=final_x,
                    y=final_y,
                    designator=designator,
                    rotation=rotation,
                    mirror=mirror,
                    page_name=page_name,
                )
                pid = str(added2.get("primitiveId") or "")
            else:
                eda.update_component(
                    handle,
                    primitive_id=pid,
                    x=final_x,
                    y=final_y,
                    page_name=page_name,
                )
            pins = eda.get_pin_geometry(handle, pid, page_name=page_name)
        if shift_cache is not None and cache_key[0]:
            shift_cache[cache_key] = (dx, dy)

    aligned = are_pins_grid_aligned(pins, grid=grid)
    rec = PlacedComponentRecord(
        designator=designator,
        primitive_id=pid,
        lcsc_id=device.lcsc_id,
        mpn=device.mpn or device.name,
        name=device.name,
        display_value=resolve_device_display_value(device, category=category),
        role=role,
        block_id=block_id,
        page_name=page_name or handle.identity.page_name,
        is_basic_part=device.is_basic_part,
        category=category,
        x=final_x,
        y=final_y,
        rotation=rotation,
        grid_shift_dx=dx,
        grid_shift_dy=dy,
        pins_aligned_to_grid=aligned,
        bbox=pins_bounding_box(pins),
        pins={p.pin_number: p.pin_name for p in pins},
    )
    return rec, pins


def pins_bounding_box(pins: list[PinGeometry], *, pad_x: float = 15.0, pad_y: float = 15.0) -> Rect:
    """Compute overall bounding box enclosing both component `body_bbox` and pin endpoints."""
    xs: list[float] = []
    ys: list[float] = []
    for p in pins:
        xs.append(p.x)
        ys.append(p.y)
        if p.body_bbox is not None:
            xs.extend([p.body_bbox[0], p.body_bbox[2]])
            ys.extend([p.body_bbox[1], p.body_bbox[3]])
    if not xs or not ys:
        return (0.0, 0.0, 60.0, 60.0)
    return (min(xs) - pad_x, min(ys) - pad_y, max(xs) + pad_x, max(ys) + pad_y)


@dataclass(frozen=True)
class AllocatedZone:
    """Collision-free rectangular region assigned to one functional block on a schematic page."""

    page_name: str
    rect: Rect  # (x0, y0, x1, y1) in Y-up JLCEDA coordinates

    @property
    def width(self) -> float:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> float:
        return self.rect[3] - self.rect[1]

    @property
    def center(self) -> tuple[float, float]:
        return (
            snap_grid((self.rect[0] + self.rect[2]) / 2.0, MAJOR_GRID),
            snap_grid((self.rect[1] + self.rect[3]) / 2.0, MAJOR_GRID),
        )


class DesignatorAllocator:
    """Collision-free sequential designator allocator honoring existing schematic designators."""

    def __init__(self, existing_designators: set[str] | None = None) -> None:
        self._used: set[str] = {d.strip().upper() for d in (existing_designators or set()) if d.strip()}
        self._counters: dict[str, int] = {}

    def claim(self, preferred: str = "", *, prefix: str = "U") -> str:
        pref = preferred.strip().upper()
        if pref and pref not in self._used:
            self._used.add(pref)
            return pref
        base = (prefix or "U").strip().upper()
        idx = self._counters.get(base, 1)
        while f"{base}{idx}" in self._used:
            idx += 1
        des = f"{base}{idx}"
        self._counters[base] = idx + 1
        self._used.add(des)
        return des


class ZoneShelfPacker:
    """Multi-page 2D top-down left-to-right functional zone allocator respecting sheet bounds & title block."""

    def __init__(
        self,
        *,
        sheet_size: str = "A4",
        proj_dir: Path | None = None,
        existing_ir: SchematicIR | None = None,
        canvas_elements_by_page: dict[str, list[CanvasElement]] | None = None,
        initial_page: str = "P1",
        zone_gap: float = 20.0,
    ) -> None:
        self.sheet_size = sheet_size.upper()
        self.proj_dir = proj_dir
        self.existing_ir = existing_ir
        self.canvas_elements_by_page = canvas_elements_by_page or {}
        self.zone_gap = zone_gap
        self.pages: dict[str, PageObstacleMap] = {}
        self.page_order: list[str] = []
        self.ensure_page(initial_page)

    def _default_bounds_for_size(self) -> tuple[Rect, list[Rect]]:
        if self.sheet_size == "A3":
            return (45.0, 40.0, 1610.0, 1130.0), [(919.5, 0.0, 1665.5, 220.5)]
        return DEFAULT_SHEET_BOUNDS, [DEFAULT_TITLE_BLOCK]

    def max_zone_size(self) -> tuple[float, float]:
        """Return the largest zone footprint that can fit inside the sheet safe area.

        Full-width zones must sit above lower-right title blocks, so the height limit is
        tightened when a title block occupies the lower-right region of the sheet.
        """
        bounds, title_blocks = self._default_bounds_for_size()
        sx0, sy0, sx1, sy1 = bounds
        max_w = sx1 - sx0 - 20.0
        max_h = sy1 - sy0 - 30.0
        for tb in title_blocks:
            if tb[2] > sx0 + max_w * 0.5 and tb[3] > sy0:
                max_h = min(
                    max_h,
                    sy1 - max(tb[3] + self.zone_gap, sy0 + 20.0) - 20.0,
                )
        return max_w, max_h

    def ensure_page(self, page_name: str) -> PageObstacleMap:
        if page_name in self.pages:
            return self.pages[page_name]
        bounds, title_blocks = self._default_bounds_for_size()
        if self.proj_dir is not None:
            sch_dir = self.proj_dir / "sch"
            matches = (
                sorted(p for p in sch_dir.rglob("*.esch2") if p.stem == page_name)
                if sch_dir.is_dir()
                else []
            )
            if matches:
                bounds, title_blocks = extract_sheet_bounds_from_esch2(matches[0])
        omap = PageObstacleMap(sheet_bounds=bounds, title_blocks=title_blocks)
        if self.existing_ir is not None:
            for c in self.existing_ir.components:
                if (c.page_name or "P1") != page_name:
                    continue
                if c.bbox is not None:
                    omap.add_component_box(c.bbox, margin_x=35.0, margin_y=30.0)
                elif c.x is not None and c.y is not None:
                    omap.add_component_box(
                        (c.x - 50.0, c.y - 35.0, c.x + 50.0, c.y + 35.0),
                        margin_x=25.0,
                        margin_y=20.0,
                    )
        if page_name in self.canvas_elements_by_page:
            omap.add_canvas_elements(self.canvas_elements_by_page[page_name])
        self.pages[page_name] = omap
        if page_name not in self.page_order:
            self.page_order.append(page_name)
        return omap

    def find_free_zone_on_page(
        self,
        page_name: str,
        *,
        width: float,
        height: float,
        step: float = 20.0,
    ) -> Rect | None:
        """Scan top-to-bottom, left-to-right for a collision-free rectangle strictly inside sheet bounds."""
        omap = self.ensure_page(page_name)
        sx0, sy0, sx1, sy1 = omap.sheet_bounds
        w = snap_grid(max(120.0, width), MAJOR_GRID)
        h = snap_grid(max(120.0, height), MAJOR_GRID)
        min_x = int(snap_grid(sx0 + 10.0, MAJOR_GRID))
        max_x = int(snap_grid(sx1 - w - 10.0, MAJOR_GRID))
        min_y = int(snap_grid(sy0 + 10.0, MAJOR_GRID))
        max_y = int(snap_grid(sy1 - h - 20.0, MAJOR_GRID))
        if max_x < min_x or max_y < min_y:
            return None

        for y in range(max_y, min_y - 1, -int(step)):
            for x in range(min_x, max_x + 1, int(step)):
                cand: Rect = (float(x), float(y), float(x) + w, float(y) + h)
                if omap.is_rect_free(cand):
                    return cand
        return None

    def allocate_zone(
        self,
        *,
        width: float,
        height: float,
        preferred_page: str | None = None,
        allow_auto_page: bool = True,
        create_page_fn=None,
    ) -> AllocatedZone:
        """Allocate and reserve a collision-free zone, creating a new schematic page if needed."""
        candidates: list[str] = []
        if preferred_page:
            if preferred_page in self.pages:
                candidates.append(preferred_page)
            elif allow_auto_page and create_page_fn is not None:
                actual_page = create_page_fn(preferred_page)
                self.ensure_page(actual_page)
                candidates.append(actual_page)
            else:
                self.ensure_page(preferred_page)
                candidates.append(preferred_page)
        for p in self.page_order:
            if p not in candidates:
                candidates.append(p)

        for pg in candidates:
            rect = self.find_free_zone_on_page(pg, width=width, height=height)
            if rect is not None:
                self._reserve_zone(pg, rect)
                return AllocatedZone(page_name=pg, rect=rect)

        if allow_auto_page:
            next_idx = len(self.page_order) + 1
            req_name = f"P{next_idx}"
            if create_page_fn is not None:
                actual_name = create_page_fn(req_name)
            else:
                actual_name = req_name
            self.ensure_page(actual_name)
            rect = self.find_free_zone_on_page(actual_name, width=width, height=height)
            if rect is not None:
                self._reserve_zone(actual_name, rect)
                return AllocatedZone(page_name=actual_name, rect=rect)

        # Fail closed: never clamp/truncate a footprint or silently reserve an overlapping zone.
        max_w, max_h = self.max_zone_size()
        raise EdaCliError(
            f"模块分区 {width:g}x{height:g} 无法放入 {self.sheet_size} 图纸安全区"
            f"（单页最大可用分区约 {max_w:g}x{max_h:g}，已尝试页面 {self.page_order}）。"
            "已按防静默截断/重叠策略拒绝合成，请减少 extra_passives 或拆分模块。",
            code="SYNTH_BLOCK_ZONE_OVERFLOW",
            details={
                "requested_width": width,
                "requested_height": height,
                "sheet_size": self.sheet_size,
                "pages_tried": list(self.page_order),
                "max_zone_width": max_w,
                "max_zone_height": max_h,
            },
        )

    def _reserve_zone(self, page_name: str, rect: Rect) -> None:
        omap = self.ensure_page(page_name)
        g = self.zone_gap
        omap.reserve((rect[0] - g, rect[1] - g, rect[2] + g, rect[3] + g))
