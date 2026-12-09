"""Dual-source schematic parser fusing .esch2 source records (attrs + symbol BBOX) and JLCEDA netlists."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .ir import ComponentIR, NetIR, NetPinRef, PinConnection, SchematicIR

_NON_ELECTRICAL_TAGS = {"特殊器件", "图框", "Drawing-Symbol"}


def _safe_json_loads(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


def _compute_world_bbox(
    local_bbox: list[float] | tuple[float, float, float, float] | None,
    x: float | None,
    y: float | None,
    rotation_deg: float = 0.0,
) -> tuple[float, float, float, float] | None:
    """Transform a symbol-local BBOX [minx, miny, maxx, maxy] into world-space AABB."""
    if not local_bbox or len(local_bbox) != 4 or x is None or y is None:
        return None
    x0, y0, x1, y1 = [float(v) for v in local_bbox]
    rad = math.radians(rotation_deg % 360.0)
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    corners = [(x0, y0), (x0, y1), (x1, y0), (x1, y1)]
    wx = [x + cx * cos_a - cy * sin_a for cx, cy in corners]
    wy = [y + cx * sin_a + cy * cos_a for cx, cy in corners]
    return (round(min(wx), 2), round(min(wy), 2), round(max(wx), 2), round(max(wy), 2))


def parse_esch2_components(esch2_path: Path) -> list[dict[str, Any]]:
    """Parse live electrical COMPONENT records from a local .esch2 file.

    Handles:
    - Multi-document stream (`DOCHEAD` for `DEVICE`, `SYMBOL`, `FOOTPRINT`, `SCH_PAGE`)
    - Extracting symbol `PART` `BBOX` geometry for exact world-space AABB collision checks
    - Inheriting default device attributes from embedded `DEVICE` documents when `SCH_PAGE`
      `ATTR` records have `value: null`
    - Applying tombstone deletions (records with empty body after `||`)
    - Filtering non-electrical drawing frames (e.g. `Drawing-Symbol_A4`)
    """
    device_metas: dict[str, dict[str, Any]] = {}
    part_bboxes: dict[str, list[float]] = {}
    components: dict[str, dict[str, Any]] = {}
    attrs: dict[str, dict[str, Any]] = {}

    cur_doc_type = ""
    cur_doc_uuid = ""
    page_title = esch2_path.stem

    for raw_line in esch2_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or "||" not in line:
            continue
        head_str, body_str = line.split("||", 1)
        body_str = body_str.rstrip("|").strip()

        try:
            head = json.loads(head_str)
        except json.JSONDecodeError:
            continue

        rec_type = head.get("type")
        rec_id = head.get("id")

        if rec_type == "DOCHEAD":
            if not body_str:
                continue
            try:
                body = json.loads(body_str)
            except json.JSONDecodeError:
                continue
            cur_doc_type = str(body.get("docType") or "")
            cur_doc_uuid = str(body.get("uuid") or "")
            continue

        # Handle tombstone deletions (empty body after `||`)
        if not body_str:
            if cur_doc_type == "SCH_PAGE" and rec_id:
                if rec_type == "COMPONENT":
                    components.pop(rec_id, None)
                elif rec_type == "ATTR":
                    attrs.pop(rec_id, None)
            continue

        try:
            body = json.loads(body_str)
        except json.JSONDecodeError:
            continue

        if cur_doc_type == "SYMBOL" and rec_type == "PART" and rec_id:
            bbox_raw = body.get("BBOX")
            if isinstance(bbox_raw, list) and len(bbox_raw) == 4:
                part_bboxes[str(rec_id)] = [float(v) for v in bbox_raw]
        elif cur_doc_type == "DEVICE" and rec_type == "META" and cur_doc_uuid:
            device_metas[cur_doc_uuid] = body
        elif cur_doc_type == "SCH_PAGE":
            if rec_type == "META":
                page_title = str(body.get("title") or page_title)
            elif rec_type == "COMPONENT" and rec_id:
                components[rec_id] = body
            elif rec_type == "ATTR" and rec_id:
                attrs[rec_id] = body

    # Group non-null ATTR overrides by parentId
    attrs_by_parent: dict[str, dict[str, Any]] = {}
    for attr_body in attrs.values():
        pid = attr_body.get("parentId")
        key = attr_body.get("key")
        val = attr_body.get("value")
        if pid and key and val is not None:
            attrs_by_parent.setdefault(str(pid), {})[str(key)] = val

    results: list[dict[str, Any]] = []
    for comp_id, cbody in components.items():
        c_attrs = cbody.get("attrs") or {}
        dev_name_obj = _safe_json_loads(c_attrs.get("DeviceName"))
        dev_uuid = ""
        dev_name = ""
        if isinstance(dev_name_obj, dict):
            dev_uuid = str(dev_name_obj.get("uuid") or "")
            dev_name = str(dev_name_obj.get("name") or "")

        overrides = attrs_by_parent.get(comp_id, {})
        if not dev_uuid:
            dev_uuid = str(overrides.get("Device") or "")

        meta = device_metas.get(dev_uuid) or {}
        tags = set(meta.get("tags") or [])
        meta_title = str(meta.get("title") or dev_name)
        if tags & _NON_ELECTRICAL_TAGS or meta_title.startswith("Drawing-Symbol"):
            continue

        merged_props: dict[str, Any] = {}
        if isinstance(meta.get("attributes"), dict):
            merged_props.update(meta["attributes"])
        merged_props.update(overrides)
        if meta_title:
            merged_props.setdefault("DeviceName", meta_title)

        designator = str(merged_props.get("Designator") or "").strip()
        if not designator and str(merged_props.get("Add into BOM", "")).lower() == "no":
            continue

        cx = cbody.get("x")
        cy = cbody.get("y")
        rot = float(cbody.get("rotation") or 0.0)
        part_id = str(cbody.get("partId") or "")
        world_bbox = _compute_world_bbox(part_bboxes.get(part_id), cx, cy, rot)

        results.append(
            {
                "primitive_id": comp_id,
                "unique_id": str(merged_props.get("Unique ID") or ""),
                "designator": designator,
                "x": cx,
                "y": cy,
                "rotation": rot,
                "bbox": world_bbox,
                "page_name": page_title,
                "props": merged_props,
            }
        )
    return results


def _build_component_from_props(
    unique_id: str,
    props: dict[str, Any],
    pins: dict[str, PinConnection],
    overlay: dict[str, Any] | None = None,
) -> ComponentIR:
    # Merge overlay .esch2 DEVICE props beneath netlist props so rich LCSC attributes
    # (e.g. Voltage - Supply, Voltage Dropout, Output Voltage) are never lost
    merged_props: dict[str, Any] = {}
    if overlay and isinstance(overlay.get("props"), dict):
        merged_props.update(overlay["props"])
    merged_props.update(props)

    des = str(merged_props.get("Designator") or (overlay or {}).get("designator") or unique_id).strip()
    name = str(
        merged_props.get("DeviceName")
        or merged_props.get("Manufacturer Part")
        or merged_props.get("LCSC Part Name")
        or merged_props.get("Name")
        or ""
    ).strip()
    val = str(merged_props.get("Value") or "").strip()
    if not val and merged_props.get("Name") and not str(merged_props.get("Name")).startswith("="):
        val = str(merged_props.get("Name")).strip()

    add_bom_raw = str(merged_props.get("Add into BOM", "yes")).strip().lower()
    return ComponentIR(
        unique_id=unique_id,
        primitive_id=str((overlay or {}).get("primitive_id") or ""),
        designator=des,
        name=name,
        value=val,
        lcsc_id=str(merged_props.get("Supplier Part") or merged_props.get("supplierId") or "").strip(),
        mpn=str(merged_props.get("Manufacturer Part") or merged_props.get("DeviceName") or "").strip(),
        manufacturer=str(merged_props.get("Manufacturer") or "").strip(),
        footprint=str(merged_props.get("Supplier Footprint") or merged_props.get("FootprintName") or "").strip(),
        jlc_part_class=str(merged_props.get("JLCPCB Part Class") or "Unknown").strip(),
        tolerance=str(merged_props.get("Tolerance") or "").strip(),
        tempco=str(merged_props.get("Temperature Coefficient") or "").strip(),
        power=str(merged_props.get("Power(Watts)") or "").strip(),
        max_voltage=str(
            merged_props.get("Voltage Rated")
            or merged_props.get("Voltage-Supply(Max)")
            or merged_props.get("Overload Voltage (Max)")
            or ""
        ).strip(),
        description=str(merged_props.get("Description") or "").strip(),
        datasheet_url=str(merged_props.get("Datasheet") or "").strip(),
        add_into_bom=add_bom_raw not in {"no", "false", "0"},
        x=(overlay or {}).get("x"),
        y=(overlay or {}).get("y"),
        rotation=float((overlay or {}).get("rotation") or 0.0),
        bbox=(overlay or {}).get("bbox"),
        page_name=str((overlay or {}).get("page_name") or "P1"),
        pins=pins,
        raw_props=merged_props,
    )


def build_ir_from_netlist(
    netlist: dict[str, Any],
    *,
    project_name: str = "",
    schematic_name: str = "Schematic1",
    page_name: str = "P1",
    esch2_overlays: list[dict[str, Any]] | None = None,
) -> SchematicIR:
    """Build a complete bidirectional SchematicIR from JLCEDA JSON netlist + optional .esch2 geometry."""
    overlay_by_uid: dict[str, dict[str, Any]] = {}
    overlay_by_des: dict[str, dict[str, Any]] = {}
    for ov in esch2_overlays or []:
        if ov.get("unique_id"):
            overlay_by_uid[str(ov["unique_id"])] = ov
        if ov.get("designator"):
            overlay_by_des[str(ov["designator"]).upper()] = ov

    raw_components = netlist.get("components") or {}
    components: list[ComponentIR] = []
    net_pins_acc: dict[str, list[NetPinRef]] = {}

    for uid_key, cdata in raw_components.items():
        if not isinstance(cdata, dict):
            continue
        props = dict(cdata.get("props") or {})
        uid = str(props.get("Unique ID") or uid_key)
        des = str(props.get("Designator") or uid).strip()
        overlay = overlay_by_uid.get(uid) or overlay_by_des.get(des.upper())

        pin_map_raw = cdata.get("pinInfoMap") or cdata.get("pins") or {}
        pins: dict[str, PinConnection] = {}
        if isinstance(pin_map_raw, dict):
            for pkey, pdata in pin_map_raw.items():
                if not isinstance(pdata, dict):
                    continue
                pnum = str(pdata.get("number") or pkey)
                pname = str(pdata.get("name") or pnum)
                pnet = str(pdata.get("net") or "").strip()
                pins[pnum] = PinConnection(number=pnum, name=pname, net=pnet)
                if pnet:
                    net_pins_acc.setdefault(pnet, []).append(
                        NetPinRef(
                            designator=des,
                            unique_id=uid,
                            pin_number=pnum,
                            pin_name=pname,
                        )
                    )

        comp = _build_component_from_props(uid, props, pins, overlay=overlay)
        if not overlay:
            comp.page_name = page_name
        components.append(comp)

    nets = {nname: NetIR.from_name(nname, pins=pref_list) for nname, pref_list in net_pins_acc.items()}
    return SchematicIR(
        project_id=str(netlist.get("projectId") or ""),
        project_name=project_name,
        schematic_name=schematic_name,
        page_name=page_name,
        components=components,
        nets=nets,
    )


def load_esch2_overlays(project_dir: Path) -> list[dict[str, Any]]:
    """Scan all .esch2 files inside a local .eprj3 project folder for geometry, BBOX & attrs overlays."""
    overlays: list[dict[str, Any]] = []
    sch_root = project_dir / "sch"
    if not sch_root.is_dir():
        return overlays
    for esch2 in sorted(sch_root.rglob("*.esch2")):
        overlays.extend(parse_esch2_components(esch2))
    return overlays


def build_ir_from_eprj3_offline(project_dir: Path) -> SchematicIR:
    """Offline fallback IR builder directly from .esch2 source files (component/BOM level)."""
    root = project_dir.resolve()
    if root.is_file() and root.suffix.lower() == ".eprj3":
        root = root.parent
    overlays = load_esch2_overlays(root)
    components: list[ComponentIR] = []
    for ov in overlays:
        uid = ov.get("unique_id") or ov["primitive_id"]
        components.append(_build_component_from_props(uid, ov["props"], pins={}, overlay=ov))
    return SchematicIR(
        project_name=root.name,
        components=components,
        nets={},
    )
