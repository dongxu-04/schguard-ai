"""Compact schematic topology context packer for Mode A host-LLM deep hardware review."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..eda.models import DrcReport, OverlapReport
from .datasheet_fetch import (
    DatasheetTarget,
    collect_datasheet_targets,
    fetch_datasheets_batch,
    find_cached_datasheet,
    match_local_datasheet,
)
from .ir import ComponentIR, NetIR, SchematicIR
from .units import is_ground_net

_SKIP_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".idea",
    ".vscode",
    "backup",
})

_BAT_OR_SUPPLY_NET_RE = re.compile(
    r"^(?:\+|-)?(?:BAT\d*|VBAT\d*|V_BAT\d*|VCC\d*|VDD\d*|VBUS\d*|VIN\d*|VOUT\d*|VSYS\d*|\d+V\d*(?:_IN|_OUT|_\d+)?)$",
    re.IGNORECASE,
)

_DATASHEET_NAME_HINT_RE = re.compile(r"(?:datasheet|手册|规格书|spec|manual)", re.IGNORECASE)


def discover_nearby_datasheets(
    search_root: Path | None,
    *,
    max_depth: int = 3,
    limit: int = 30,
) -> list[str]:
    """Scan project directory and nearby subdirectories for local PDF/datasheet files."""
    if search_root is None:
        return []
    try:
        root = search_root.parent if search_root.is_file() else search_root
        if not root.exists() or not root.is_dir():
            return []
        root = root.resolve()
    except OSError:
        return []

    found: list[tuple[int, str]] = []
    root_parts = len(root.parts)

    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        depth = len(cur.parts) - root_parts
        # Prune ignored directories and cap recursion depth
        dirnames[:] = sorted(
            d for d in dirnames if d.lower() not in _SKIP_DIRS and not d.startswith(".")
        )
        if depth >= max_depth:
            dirnames[:] = []

        for fname in sorted(filenames):
            ext = Path(fname).suffix.lower()
            if ext == ".pdf" or (ext in {".txt", ".md"} and _DATASHEET_NAME_HINT_RE.search(fname)):
                full_path = str(cur / fname)
                found.append((depth, full_path))

    found.sort(key=lambda item: (item[0], item[1].lower()))
    return [path for _, path in found[:limit]]


def _is_power_like_rail(net: NetIR) -> bool:
    if net.is_power or net.is_ground:
        return True
    name = net.name.strip()
    if not name or name.startswith("$"):
        return False
    return bool(_BAT_OR_SUPPLY_NET_RE.match(name))


def _is_series_power_candidate(comp: ComponentIR, ir: SchematicIR, power_rail_names: set[str]) -> bool:
    des = comp.designator.strip().upper()
    desc_low = f"{comp.name} {comp.mpn} {comp.description}".lower()
    nets = [n for n in comp.pin_nets() if n and not is_ground_net(n)]
    if not nets:
        return False

    # Switches, fuses, inductors, diodes, power MOSFETs, solid-state relays/optocouplers, low-ohm sense resistors
    is_fuse = (des.startswith("F") and not des.startswith("FB")) or any(
        k in desc_low for k in ("保险丝", "fuse", "pptc", "自恢复")
    )
    is_switch = des.startswith(("SW", "KEY")) or any(
        k in desc_low for k in ("开关", "switch", "双刀", "单刀")
    )
    is_relay_opto = any(
        k in desc_low for k in ("继电器", "光耦", "photomos", "relay", "optocoupler", "常开")
    )
    is_low_ohm_sense = (
        comp.category == "resistor"
        and comp.resistance_ohms is not None
        and comp.resistance_ohms <= 2.0
    )

    if is_fuse or is_relay_opto or is_low_ohm_sense:
        return True

    if is_switch:
        # Exclude simple reset/button-to-GND tactile switches with only 1 non-ground signal net
        return len(nets) >= 2

    if comp.category in {"diode", "inductor", "transistor"}:
        # Keep if connected to any power rail or power IC/fuse/switch/connector
        if any(n in power_rail_names for n in nets):
            return True
        for n in nets:
            for peer in ir.components_on_net(n):
                if peer.designator == comp.designator:
                    continue
                p_des = peer.designator.strip().upper()
                if p_des.startswith(("F", "SW", "USB", "U", "LDO")):
                    p_desc = f"{peer.name} {peer.description}".lower()
                    if (
                        p_des.startswith(("F", "SW", "USB", "LDO"))
                        or any(k in p_desc for k in ("升压", "降压", "充电", "稳压", "boost", "buck", "ldo", "charger", "power", "wafer", "连接器"))
                    ):
                        return True
    return False


class SchematicContextPack(BaseModel):
    """Compact, high-signal schematic topology pack designed for Mode A host-LLM deep review."""

    project_meta: dict[str, Any] = Field(default_factory=dict)
    power_rails: list[dict[str, Any]] = Field(default_factory=list)
    power_path_series_elements: list[dict[str, Any]] = Field(default_factory=list)
    active_components: list[dict[str, Any]] = Field(default_factory=list)
    passive_connections: list[dict[str, Any]] = Field(default_factory=list)
    single_pin_nets: list[dict[str, Any]] = Field(default_factory=list)
    drc_summary: dict[str, Any] = Field(default_factory=dict)
    overlaps: list[dict[str, Any]] = Field(default_factory=list)
    page_annotations: dict[str, list[str]] = Field(default_factory=dict)
    local_datasheets: list[str] = Field(default_factory=list)
    cached_datasheets: dict[str, str] = Field(default_factory=dict)
    missing_ic_datasheets: list[dict[str, Any]] = Field(default_factory=list)


def build_schematic_context(
    ir: SchematicIR,
    *,
    board_name: str = "",
    drc_report: DrcReport | None = None,
    overlaps: OverlapReport | None = None,
    page_annotations: dict[str, list[str]] | None = None,
    component_pages: dict[str, str] | None = None,
    pages_scanned: list[str] | None = None,
    other_schematics: list[str] | None = None,
    all_boards: list[str] | None = None,
    is_local_eprj3: bool = False,
    source_path: Path | None = None,
    l1_metadata_loaded: bool = False,
    coverage_notes: list[str] | None = None,
    page_uuid_to_name: dict[str, str] | None = None,
    datasheet_cache_dir: Path | None = None,
    fetch_datasheets: bool = False,
    datasheet_url_hints: dict[str, str] | None = None,
    http_client: Any = None,
) -> SchematicContextPack:
    """Build a compact SchematicContextPack from a parsed SchematicIR and live session metadata."""
    comp_page_map = component_pages or {}

    def _comp_page(c: ComponentIR) -> str:
        return comp_page_map.get(c.designator, c.page_name)

    # 1. Power & supply rails
    power_rail_objs = [n for n in ir.nets.values() if _is_power_like_rail(n)]
    power_rail_objs.sort(key=lambda n: (n.is_ground, n.name.upper()))
    power_rail_names = {n.name for n in power_rail_objs if not n.is_ground}

    power_rails: list[dict[str, Any]] = []
    for net in power_rail_objs:
        comps = ir.components_on_net(net.name)
        caps_desc: list[str] = []
        cap_values_f: list[float] = []
        devices: list[str] = []
        for c in comps:
            if c.category == "capacitor":
                other_net = ir.other_net_of_two_pin(c, net.name)
                if not net.is_ground and other_net and is_ground_net(other_net):
                    caps_desc.append(f"{c.designator}:{c.value or '?'}")
                    if c.capacitance_farads is not None:
                        cap_values_f.append(c.capacitance_farads)
            elif c.category != "resistor":
                devices.append(c.designator)

        rail_entry: dict[str, Any] = {
            "net": net.name,
            "is_ground": net.is_ground,
            "inferred_voltage_v": net.inferred_voltage,
            "pin_count": len(net.pins),
        }
        if not net.is_ground:
            rail_entry["ground_caps"] = sorted(caps_desc)
            rail_entry["max_cap_uf"] = round(max(cap_values_f) * 1e6, 4) if cap_values_f else 0.0
            rail_entry["total_cap_uf"] = round(sum(cap_values_f) * 1e6, 4) if cap_values_f else 0.0
        rail_entry["devices"] = sorted(devices)
        power_rails.append(rail_entry)

    # 2. Power-path series elements
    power_path_series_elements: list[dict[str, Any]] = []
    for c in sorted(ir.components, key=lambda x: x.designator):
        if not _is_series_power_candidate(c, ir, power_rail_names):
            continue
        entry: dict[str, Any] = {
            "designator": c.designator,
            "page": _comp_page(c),
            "category": c.category,
            "mpn": c.mpn or c.name,
            "lcsc_id": c.lcsc_id,
            "nets": sorted(c.pin_nets()),
        }
        if c.value:
            entry["value"] = c.value
        if c.current_rating_a is not None:
            entry["current_rating_a"] = round(c.current_rating_a, 4)
        if c.voltage_rating_v is not None:
            entry["voltage_rating_v"] = round(c.voltage_rating_v, 3)
        if c.power_rating_w is not None:
            entry["power_rating_w"] = round(c.power_rating_w, 4)
        if c.description:
            entry["description"] = c.description[:160]
        power_path_series_elements.append(entry)

    # 3. Active & non-R/C components + 4. Compact passive connections
    active_components: list[dict[str, Any]] = []
    passive_connections: list[dict[str, Any]] = []

    for c in sorted(ir.components, key=lambda x: x.designator):
        pg = _comp_page(c)
        if c.category in {"resistor", "capacitor"}:
            p_entry: dict[str, Any] = {
                "des": c.designator,
                "page": pg,
                "cat": "R" if c.category == "resistor" else "C",
                "val": c.value,
                "fp": c.normalized_footprint or c.footprint,
                "nets": [p.net for p in sorted(c.pins.values(), key=lambda x: x.number) if p.net],
            }
            if c.lcsc_id:
                p_entry["lcsc"] = c.lcsc_id
            if c.jlc_part_class and c.jlc_part_class != "Unknown":
                p_entry["cls"] = c.jlc_part_class
            if c.tolerance:
                p_entry["tol"] = c.tolerance
            if c.power:
                p_entry["pwr"] = c.power
            if c.max_voltage:
                p_entry["v"] = c.max_voltage
            if c.tempco:
                p_entry["tc"] = c.tempco
            passive_connections.append(p_entry)
        else:
            pins_compact = [
                f"{p.number}:{p.name or p.number}={p.net or 'NC'}"
                for p in sorted(c.pins.values(), key=lambda x: (len(x.number), x.number))
            ]
            a_entry: dict[str, Any] = {
                "designator": c.designator,
                "page": pg,
                "category": c.category,
                "mpn": c.mpn or c.name,
                "lcsc_id": c.lcsc_id,
                "footprint": c.footprint,
                "pins": pins_compact,
            }
            if c.value:
                a_entry["value"] = c.value
            if c.jlc_part_class and c.jlc_part_class != "Unknown":
                a_entry["jlc_part_class"] = c.jlc_part_class
            if c.current_rating_a is not None:
                a_entry["current_rating_a"] = round(c.current_rating_a, 4)
            if c.voltage_rating_v is not None:
                a_entry["voltage_rating_v"] = round(c.voltage_rating_v, 3)
            if c.description:
                a_entry["description"] = c.description[:200]
            active_components.append(a_entry)

    # 5. Single-pin nets (floating/dangling indicators)
    single_pin_nets: list[dict[str, Any]] = []
    for net in ir.nets.values():
        if len(net.pins) == 1:
            pref = net.pins[0]
            comp = ir.component_by_designator(pref.designator)
            is_ic_pin = bool(comp and comp.category in {"ic", "mcu"})
            power_like = _is_power_like_rail(net) or any(
                k in pref.pin_name.upper() for k in ("VDD", "VCC", "VBAT", "VSS", "VREF", "AVDD", "AVCC", "GND")
            )
            single_pin_nets.append(
                {
                    "net": net.name,
                    "designator": pref.designator,
                    "pin": f"{pref.pin_number}:{pref.pin_name}" if pref.pin_name else pref.pin_number,
                    "is_power_like": power_like,
                    "_is_ic": is_ic_pin,
                }
            )
    single_pin_nets.sort(
        key=lambda x: (
            not x["is_power_like"],
            not x["_is_ic"],
            str(x["net"]).startswith("$"),
            str(x["net"]),
        )
    )
    for item in single_pin_nets:
        item.pop("_is_ic", None)

    drc_summary = (
        drc_report.summary_by_rule(page_uuid_to_name=page_uuid_to_name)
        if drc_report is not None
        else {}
    )
    overlap_list = list(overlaps.overlaps) if overlaps is not None else []
    local_datasheets = discover_nearby_datasheets(source_path)

    # 6. 3-tier key IC datasheet resolution (Local project -> Global cache -> optional Remote fetch)
    cached_datasheets: dict[str, str] = {}
    missing_ic_datasheets: list[dict[str, Any]] = []
    hint_map = {str(k).strip().upper(): str(v).strip() for k, v in (datasheet_url_hints or {}).items() if v}
    key_targets = collect_datasheet_targets(ir, ic_only=True, component_pages=comp_page_map)
    pending_remote: list[DatasheetTarget] = []
    for tgt in key_targets:
        if not tgt.direct_url_hint and tgt.lcsc_id in hint_map:
            tgt.direct_url_hint = hint_map[tgt.lcsc_id]
        if match_local_datasheet(lcsc_id=tgt.lcsc_id, mpn=tgt.mpn, local_paths=local_datasheets) is not None:
            continue
        cached_fp = find_cached_datasheet(tgt.lcsc_id, cache_dir=datasheet_cache_dir)
        if cached_fp is not None:
            cached_datasheets[tgt.lcsc_id] = str(cached_fp)
            continue
        pending_remote.append(tgt)

    if pending_remote and fetch_datasheets:
        fetch_results = fetch_datasheets_batch(
            pending_remote,
            local_paths=local_datasheets,
            cache_dir=datasheet_cache_dir,
            offline=False,
            client=http_client,
        )
        res_by_id = {r.lcsc_id: r for r in fetch_results}
        for tgt in pending_remote:
            res = res_by_id.get(tgt.lcsc_id)
            if res is not None and res.status in {"downloaded", "cache_hit"} and res.path:
                cached_datasheets[tgt.lcsc_id] = res.path
            else:
                entry = {
                    "lcsc_id": tgt.lcsc_id,
                    "mpn": (res.mpn if res and res.mpn else tgt.mpn),
                    "designators": tgt.designators,
                    "page": tgt.page,
                }
                if res and res.error:
                    entry["fetch_error"] = res.error
                missing_ic_datasheets.append(entry)
    else:
        for tgt in pending_remote:
            missing_ic_datasheets.append(
                {
                    "lcsc_id": tgt.lcsc_id,
                    "mpn": tgt.mpn,
                    "designators": tgt.designators,
                    "page": tgt.page,
                }
            )

    project_meta: dict[str, Any] = {
        "project_id": ir.project_id,
        "project_name": ir.project_name,
        "board_name": board_name,
        "schematic_name": ir.schematic_name,
        "pages_scanned": list(pages_scanned) if pages_scanned is not None else [ir.page_name],
        "other_schematics_in_project": list(other_schematics or []),
        "all_boards": list(all_boards or []),
        "is_local_eprj3": is_local_eprj3,
        "source_path": str(source_path) if source_path is not None else None,
        "l1_metadata_loaded": l1_metadata_loaded,
        "coverage_notes": list(coverage_notes or []),
        "component_count": len(ir.components),
        "net_count": len(ir.nets),
    }

    return SchematicContextPack(
        project_meta=project_meta,
        power_rails=power_rails,
        power_path_series_elements=power_path_series_elements,
        active_components=active_components,
        passive_connections=passive_connections,
        single_pin_nets=single_pin_nets,
        drc_summary=drc_summary,
        overlaps=overlap_list,
        page_annotations=dict(page_annotations or {}),
        local_datasheets=local_datasheets,
        cached_datasheets=cached_datasheets,
        missing_ic_datasheets=missing_ic_datasheets,
    )
