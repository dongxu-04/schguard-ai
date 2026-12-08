"""Transactional rollback-safe ECO execution engine with 4 verification gates."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from schguard.core import (
    AuditReport,
    SchematicIR,
    build_ir_from_netlist,
    load_esch2_overlays,
)
from schguard.core.rules import run_audit
from schguard.core.units import parse_capacitance_farads
from schguard.eda import EdaClient, PinGeometry, SessionHandle

from .bom_matcher import resolve_basic_part
from .snapshot import ProjectSnapshot


class EcoOperation(BaseModel):
    """Single atomic schematic revision operation."""

    op_id: str
    rule_id: str
    action_type: Literal[
        "replace_component",
        "update_resistor_value",
        "add_pull_resistor",
        "add_decoupling_cap",
        "add_reset_rc",
    ]
    target_designator: str = ""
    target_net: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class EcoOperationResult(BaseModel):
    """Outcome record of a single ECO operation."""

    op_id: str
    rule_id: str
    action_type: str
    target: str
    status: Literal["APPLIED", "SKIPPED", "BLOCKED", "FAILED"]
    detail: str = ""
    old_lcsc: str = ""
    new_lcsc: str = ""
    old_value: str = ""
    new_value: str = ""
    created_designators: list[str] = Field(default_factory=list)


class GateCheckResult(BaseModel):
    """Result of one of the four deterministic quality verification gates."""

    gate_id: str
    name: str
    passed: bool
    detail: str


class EcoExecutionReport(BaseModel):
    """Complete transactional ECO execution & before/after comparison record."""

    project_name: str
    project_dir: str
    status: Literal["COMMITTED", "ROLLED_BACK", "NO_OP"]
    baseline_digest: str
    final_digest: str
    locked_components: list[str] = Field(default_factory=list)
    locked_nets: list[str] = Field(default_factory=list)
    operations: list[EcoOperationResult] = Field(default_factory=list)
    gates: list[GateCheckResult] = Field(default_factory=list)
    audit_before: AuditReport
    audit_after: AuditReport | None = None
    drc_errors_before: int = 0
    drc_errors_after: int = 0
    overlaps_before: int = 0
    overlaps_after: int = 0
    extended_parts_before: int = 0
    extended_parts_after: int = 0
    estimated_smt_fee_saved_cny: int = 0
    before_png: str = ""
    after_png: str = ""
    rollback_reason: str = ""


class SlotAllocator:
    """Collision-avoiding placement grid inside the A4 schematic sheet bounds."""

    def __init__(self, ir: SchematicIR, *, min_clearance: float = 105.0) -> None:
        self.occupied: list[tuple[float, float]] = [
            (c.x, c.y) for c in ir.components if c.x is not None and c.y is not None
        ]
        self.min_clearance = min_clearance
        self.used_designators: set[str] = {c.designator.upper() for c in ir.components}

    def next_designator(self, prefix: str) -> str:
        """Allocate the next unused component designator starting at <prefix>901."""
        idx = 901
        while f"{prefix.upper()}{idx}" in self.used_designators:
            idx += 1
        des = f"{prefix.upper()}{idx}"
        self.used_designators.add(des)
        return des

    def allocate_position(self) -> tuple[float, float]:
        """Find a clean grid coordinate well inside A4 frame (180..1000, 120..700)."""
        for y in range(160, 710, 90):
            for x in range(200, 1000, 140):
                if all(math.hypot(x - ox, y - oy) >= self.min_clearance for ox, oy in self.occupied):
                    self.occupied.append((float(x), float(y)))
                    return float(x), float(y)
        # Fallback row if sheet is dense
        pt = (200.0 + 110.0 * (len(self.occupied) % 7), 730.0)
        self.occupied.append(pt)
        return pt


def _outward_stub_delta(pin: PinGeometry, cx: float, cy: float, stub: float = 30.0) -> tuple[float, float]:
    s = (pin.side or "").strip().lower()
    if s == "left":
        return -stub, 0.0
    if s == "right":
        return stub, 0.0
    if s == "top":
        return 0.0, stub
    if s == "bottom":
        return 0.0, -stub
    dx = pin.x - cx
    if abs(dx) > 1e-3:
        return (stub if dx > 0 else -stub), 0.0
    dy = pin.y - cy
    return 0.0, (stub if dy >= 0 else -stub)


def _wire_two_pin_passive(
    client: EdaClient,
    handle: SessionHandle,
    primitive_id: str,
    cx: float,
    cy: float,
    net1: str,
    net2: str,
    stub: float = 30.0,
) -> None:
    pins = client.get_pin_geometry(handle, primitive_id)
    if len(pins) < 2:
        raise RuntimeError(f"Expected >=2 pins for passive {primitive_id}, got {len(pins)}")
    for pin, net_name in ((pins[0], net1), (pins[1], net2)):
        ddx, ddy = _outward_stub_delta(pin, cx, cy, stub=stub)
        ex, ey = pin.x + ddx, pin.y + ddy
        client.add_wire(handle, points=[[pin.x, pin.y], [ex, ey]])
        client.add_net_label(handle, x=ex, y=ey, net=net_name)


def compile_eco_plan(audit: AuditReport) -> list[EcoOperation]:
    """Compile actionable, unlocked findings from an AuditReport into a deduplicated ECO plan."""
    ops: list[EcoOperation] = []
    seen_targets: set[tuple[str, str]] = set()

    # Priority order: electrical fixes first (value/pull/cap/reset), then BOM cost replacements
    supported = {
        "update_resistor_value",
        "add_pull_resistor",
        "add_decoupling_cap",
        "add_reset_rc",
        "replace_component",
    }
    ordered = sorted(
        audit.findings,
        key=lambda f: 0 if f.rule_group != "R5_BOM_JLC" else 1,
    )
    for finding in ordered:
        if not finding.auto_fixable or finding.locked:
            continue
        for hint in finding.suggested_actions:
            if hint.action_type not in supported:
                continue
            if hint.action_type in {"replace_component", "update_resistor_value"}:
                # Don't mutate the same component twice in one transaction
                key = ("COMPONENT_MUTATION", hint.target_designator.upper())
            else:
                # Net-scoped additions (pull-up/down, decoupling, reset RC) deduplicate by target net
                key = (hint.action_type, (hint.target_net or hint.target_designator).upper())
            if key in seen_targets:
                continue
            seen_targets.add(key)
            ops.append(
                EcoOperation(
                    op_id=f"ECO-{len(ops) + 1:02d}",
                    rule_id=finding.rule_id,
                    action_type=hint.action_type,  # type: ignore[arg-type]
                    target_designator=hint.target_designator,
                    target_net=hint.target_net,
                    params=dict(hint.params),
                    reason=hint.reason,
                )
            )
    return ops


def check_netlist_invariance(
    ir_before: SchematicIR,
    ir_after: SchematicIR,
    *,
    locked_components: set[str],
    locked_nets: set[str],
) -> tuple[bool, str]:
    """Gate 3: verify locked components, locked nets, and existing component integrity are intact."""
    issues: list[str] = []

    # 1. Verify every locked component kept identical LCSC, Value, and pin->net mapping
    for des in sorted(locked_components):
        c0 = ir_before.component_by_designator(des)
        c1 = ir_after.component_by_designator(des)
        if c0 is None:
            continue
        if c1 is None:
            issues.append(f"锁定器件 {des} 在改版后丢失")
            continue
        if c0.lcsc_id != c1.lcsc_id or c0.value != c1.value:
            issues.append(f"锁定器件 {des} 属性发生变化: ({c0.lcsc_id},{c0.value}) -> ({c1.lcsc_id},{c1.value})")
        pins0 = {k: v.net for k, v in c0.pins.items()}
        pins1 = {k: v.net for k, v in c1.pins.items()}
        if pins0 != pins1:
            issues.append(f"锁定器件 {des} 引脚连接变化: {pins0} -> {pins1}")

    # 2. Verify every locked net kept identical connected pin set
    for nname in sorted(locked_nets):
        n0 = next((v for k, v in ir_before.nets.items() if k.upper() == nname), None)
        n1 = next((v for k, v in ir_after.nets.items() if k.upper() == nname), None)
        if n0 is None:
            continue
        set0 = {(p.designator.upper(), p.pin_number) for p in n0.pins}
        set1 = {(p.designator.upper(), p.pin_number) for p in (n1.pins if n1 else [])}
        if set0 != set1:
            issues.append(f"锁定网络 {nname} 连接集合变化: {sorted(set0)} -> {sorted(set1)}")

    # 3. Verify no original component disappeared or lost existing non-empty pin connections
    for c0 in ir_before.components:
        c1 = ir_after.component_by_designator(c0.designator)
        if c1 is None:
            issues.append(f"原有器件 {c0.designator} 意外丢失")
            continue
        for pnum, pin0 in c0.pins.items():
            if not pin0.net:
                continue
            pin1 = c1.pins.get(pnum)
            if pin1 is None or pin1.net != pin0.net:
                issues.append(
                    f"原有连接破坏: {c0.designator}.{pnum} ({pin0.net}) -> {pin1.net if pin1 else 'MISSING'}"
                )

    if issues:
        return False, "; ".join(issues[:5])
    return True, (
        f"锁定器件({len(locked_components)})/锁定网络({len(locked_nets)}) 0 变更，"
        f"原有 {len(ir_before.components)} 颗器件全部引脚连接 100% 完整保留。"
    )


def _count_unique_extended_passives(ir: SchematicIR) -> int:
    return len({c.lcsc_id for c in ir.components if c.is_extended_part and c.category in {"resistor", "capacitor"} and c.lcsc_id})


def execute_eco_transaction(
    project_path: Path,
    *,
    operations: list[EcoOperation] | None = None,
    locked_components: list[str] | None = None,
    locked_nets: list[str] | None = None,
    headless: bool = True,
    export_screenshots: bool = True,
    report_dir: Path | None = None,
    simulate_fault: bool = False,
    client: EdaClient | None = None,
) -> EcoExecutionReport:
    """Execute transactional ECO revisions under snapshot protection and four deterministic gates."""
    eda = client or EdaClient()
    lock_comps = {c.strip().upper() for c in (locked_components or []) if c.strip()}
    lock_nets = {n.strip().upper() for n in (locked_nets or []) if n.strip()}

    # Resolve project directory before snapshotting
    from schguard.eda import resolve_project_index

    idx_path = resolve_project_index(project_path)
    proj_dir = idx_path.parent
    out_dir = report_dir or (proj_dir / ".schguard_reports")

    with ProjectSnapshot(proj_dir) as snap:
        baseline_digest = snap.baseline_digest
        before_png_str = ""
        after_png_str = ""
        op_results: list[EcoOperationResult] = []
        gates: list[GateCheckResult] = []

        with eda.session(idx_path, headless=headless) as handle:
            nl_before, drc_before, ov_before = eda.collect_baseline(handle)
            overlays_before = load_esch2_overlays(proj_dir)
            ir_before = build_ir_from_netlist(
                nl_before,
                project_name=proj_dir.name,
                schematic_name=handle.identity.schematic_name,
                page_name=handle.identity.page_name,
                esch2_overlays=overlays_before,
            )
            audit_before = run_audit(
                ir_before,
                locked_components=lock_comps,
                locked_nets=lock_nets,
                drc_errors=drc_before.error_count,
                drc_warnings=drc_before.warn_count,
                overlap_count=ov_before.overlap_count,
            )
            ext_before = _count_unique_extended_passives(ir_before)

            plan = operations if operations is not None else compile_eco_plan(audit_before)

            if not plan and not simulate_fault:
                return EcoExecutionReport(
                    project_name=proj_dir.name,
                    project_dir=str(proj_dir),
                    status="NO_OP",
                    baseline_digest=baseline_digest,
                    final_digest=baseline_digest,
                    locked_components=sorted(lock_comps),
                    locked_nets=sorted(lock_nets),
                    audit_before=audit_before,
                    audit_after=audit_before,
                    drc_errors_before=drc_before.error_count,
                    drc_errors_after=drc_before.error_count,
                    overlaps_before=ov_before.overlap_count,
                    overlaps_after=ov_before.overlap_count,
                    extended_parts_before=ext_before,
                    extended_parts_after=ext_before,
                )

            if export_screenshots:
                b_png = eda.export_png(handle, out_dir / "before.png")
                if b_png:
                    before_png_str = str(b_png)

            allocator = SlotAllocator(ir_before)
            any_applied = False

            for op in plan:
                # Re-check locked constraints inside transaction executor (defense in depth)
                if op.target_designator and op.target_designator.upper() in lock_comps:
                    op_results.append(
                        EcoOperationResult(
                            op_id=op.op_id,
                            rule_id=op.rule_id,
                            action_type=op.action_type,
                            target=op.target_designator,
                            status="BLOCKED",
                            detail="命中锁定器件约束，执行器拒绝修改。",
                        )
                    )
                    continue
                if op.target_net and op.target_net.upper() in lock_nets:
                    op_results.append(
                        EcoOperationResult(
                            op_id=op.op_id,
                            rule_id=op.rule_id,
                            action_type=op.action_type,
                            target=op.target_net,
                            status="BLOCKED",
                            detail="命中锁定网络约束，执行器拒绝修改。",
                        )
                    )
                    continue

                try:
                    if op.action_type in {"replace_component", "update_resistor_value"}:
                        comp = ir_before.component_by_designator(op.target_designator)
                        if comp is None or not comp.primitive_id:
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=op.target_designator,
                                    status="SKIPPED",
                                    detail=f"未定位到 {op.target_designator} 的 Source API primitive_id。",
                                )
                            )
                            continue

                        category = str(op.params.get("category") or comp.category)
                        fp = str(op.params.get("footprint") or comp.normalized_footprint or "0603")
                        target_ohms = (
                            float(op.params["target_ohms"])
                            if "target_ohms" in op.params
                            else (float(op.params["ohms"]) if op.params.get("ohms") else comp.resistance_ohms)
                        )
                        target_farads = (
                            float(op.params["farads"])
                            if op.params.get("farads")
                            else comp.capacitance_farads
                        )
                        max_tol = (
                            float(op.params["min_tolerance_pct"])
                            if op.params.get("min_tolerance_pct") is not None
                            else comp.tolerance_pct
                        )
                        pref = op.params.get("preferred_lcsc")

                        cand = resolve_basic_part(
                            eda,
                            handle,
                            category=category,
                            footprint=fp,
                            target_ohms=target_ohms,
                            target_farads=target_farads,
                            max_tolerance_pct=max_tol,
                            preferred_lcsc=str(pref) if pref else None,
                        )
                        if cand is None:
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=op.target_designator,
                                    status="SKIPPED",
                                    detail="未找到满足电气不降级约束的嘉立创基础库候选物料，已安全跳过。",
                                )
                            )
                            continue

                        eda.replace_component(
                            handle,
                            primitive_id=comp.primitive_id,
                            library_uuid=cand.library_uuid,
                            name=cand.name,
                        )
                        any_applied = True
                        op_results.append(
                            EcoOperationResult(
                                op_id=op.op_id,
                                rule_id=op.rule_id,
                                action_type=op.action_type,
                                target=comp.designator,
                                status="APPLIED",
                                detail=f"原地无损替换 {comp.designator} -> {cand.name} ({cand.lcsc_id}, Basic Part)",
                                old_lcsc=comp.lcsc_id,
                                new_lcsc=cand.lcsc_id,
                                old_value=comp.value,
                                new_value=cand.value,
                            )
                        )

                    elif op.action_type == "add_pull_resistor":
                        ohms = float(op.params.get("ohms") or 4700.0)
                        rail = str(op.params.get("rail") or "GND")
                        fp = str(op.params.get("footprint") or "0603")
                        pref = op.params.get("preferred_lcsc")
                        cand = resolve_basic_part(
                            eda,
                            handle,
                            category="resistor",
                            footprint=fp,
                            target_ohms=ohms,
                            preferred_lcsc=str(pref) if pref else None,
                        )
                        if cand is None:
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=op.target_net,
                                    status="SKIPPED",
                                    detail="未找到对应阻值的基础库电阻。",
                                )
                            )
                            continue
                        cx, cy = allocator.allocate_position()
                        des = allocator.next_designator("R")
                        placed = eda.add_component(
                            handle,
                            library_uuid=cand.library_uuid,
                            name=cand.name,
                            x=cx,
                            y=cy,
                            designator=des,
                        )
                        _wire_two_pin_passive(eda, handle, placed["primitiveId"], cx, cy, op.target_net, rail)
                        any_applied = True
                        op_results.append(
                            EcoOperationResult(
                                op_id=op.op_id,
                                rule_id=op.rule_id,
                                action_type=op.action_type,
                                target=op.target_net,
                                status="APPLIED",
                                detail=f"新增基础库电阻 {des} ({cand.value}, {cand.lcsc_id}) 连接 {op.target_net} <-> {rail} @ ({cx:g},{cy:g})",
                                new_lcsc=cand.lcsc_id,
                                new_value=cand.value,
                                created_designators=[des],
                            )
                        )

                    elif op.action_type == "add_decoupling_cap":
                        cap_text = str(op.params.get("capacitance") or "100nF")
                        farads = parse_capacitance_farads(cap_text) or 100e-9
                        rail = str(op.params.get("rail") or op.target_net or "3V3")
                        fp = str(op.params.get("footprint") or "0603")
                        pref = op.params.get("preferred_lcsc")
                        cand = resolve_basic_part(
                            eda,
                            handle,
                            category="capacitor",
                            footprint=fp,
                            target_farads=farads,
                            preferred_lcsc=str(pref) if pref else None,
                        )
                        if cand is None:
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=rail,
                                    status="SKIPPED",
                                    detail="未找到对应容值的基础库电容。",
                                )
                            )
                            continue
                        cx, cy = allocator.allocate_position()
                        des = allocator.next_designator("C")
                        placed = eda.add_component(
                            handle,
                            library_uuid=cand.library_uuid,
                            name=cand.name,
                            x=cx,
                            y=cy,
                            designator=des,
                        )
                        _wire_two_pin_passive(eda, handle, placed["primitiveId"], cx, cy, rail, "GND")
                        any_applied = True
                        op_results.append(
                            EcoOperationResult(
                                op_id=op.op_id,
                                rule_id=op.rule_id,
                                action_type=op.action_type,
                                target=rail,
                                status="APPLIED",
                                detail=f"新增基础库滤波/去耦电容 {des} ({cand.value}, {cand.lcsc_id}) 连接 {rail} <-> GND @ ({cx:g},{cy:g})",
                                new_lcsc=cand.lcsc_id,
                                new_value=cand.value,
                                created_designators=[des],
                            )
                        )

                    elif op.action_type == "add_reset_rc":
                        ohms = float(op.params.get("ohms") or 10000.0)
                        rail = str(op.params.get("rail") or "3V3")
                        r_cand = resolve_basic_part(
                            eda,
                            handle,
                            category="resistor",
                            footprint="0603",
                            target_ohms=ohms,
                            preferred_lcsc=str(op.params.get("preferred_res_lcsc") or "C25804"),
                        )
                        c_cand = resolve_basic_part(
                            eda,
                            handle,
                            category="capacitor",
                            footprint="0603",
                            target_farads=100e-9,
                            preferred_lcsc=str(op.params.get("preferred_cap_lcsc") or "C14663"),
                        )
                        created: list[str] = []
                        if r_cand:
                            rx, ry = allocator.allocate_position()
                            rdes = allocator.next_designator("R")
                            r_placed = eda.add_component(
                                handle,
                                library_uuid=r_cand.library_uuid,
                                name=r_cand.name,
                                x=rx,
                                y=ry,
                                designator=rdes,
                            )
                            _wire_two_pin_passive(eda, handle, r_placed["primitiveId"], rx, ry, op.target_net, rail)
                            created.append(rdes)
                        if c_cand:
                            cx, cy = allocator.allocate_position()
                            cdes = allocator.next_designator("C")
                            c_placed = eda.add_component(
                                handle,
                                library_uuid=c_cand.library_uuid,
                                name=c_cand.name,
                                x=cx,
                                y=cy,
                                designator=cdes,
                            )
                            _wire_two_pin_passive(eda, handle, c_placed["primitiveId"], cx, cy, op.target_net, "GND")
                            created.append(cdes)
                        any_applied = bool(created)
                        op_results.append(
                            EcoOperationResult(
                                op_id=op.op_id,
                                rule_id=op.rule_id,
                                action_type=op.action_type,
                                target=op.target_net,
                                status="APPLIED" if created else "SKIPPED",
                                detail=f"为复位网络 {op.target_net} 补全 RC 上拉与滤波 ({', '.join(created)})",
                                created_designators=created,
                            )
                        )
                except Exception as exc:
                    op_results.append(
                        EcoOperationResult(
                            op_id=op.op_id,
                            rule_id=op.rule_id,
                            action_type=op.action_type,
                            target=op.target_designator or op.target_net,
                            status="FAILED",
                            detail=str(exc),
                        )
                    )

            # Optional fault injection for rollback verification (case04)
            if simulate_fault and ir_before.components:
                # Intentionally place a colliding duplicate component right on top of the first component
                victim = ir_before.components[0]
                vx = victim.x if victim.x is not None else 400.0
                vy = victim.y if victim.y is not None else 300.0
                c_fault = eda.get_device_by_lcsc(handle, "C25804")
                eda.add_component(
                    handle,
                    library_uuid=c_fault.library_uuid,
                    name=c_fault.name,
                    x=vx,
                    y=vy,
                    designator=allocator.next_designator("R"),
                )
                any_applied = True

            if any_applied:
                eda.wait_dual_barriers(handle)

            nl_after, drc_after, ov_after = eda.collect_baseline(handle)
            overlays_after = load_esch2_overlays(proj_dir)
            ir_after = build_ir_from_netlist(
                nl_after,
                project_name=proj_dir.name,
                schematic_name=handle.identity.schematic_name,
                page_name=handle.identity.page_name,
                esch2_overlays=overlays_after,
            )
            audit_after = run_audit(
                ir_after,
                locked_components=lock_comps,
                locked_nets=lock_nets,
                drc_errors=drc_after.error_count,
                drc_warnings=drc_after.warn_count,
                overlap_count=ov_after.overlap_count,
            )
            ext_after = _count_unique_extended_passives(ir_after)

            if export_screenshots and any_applied:
                a_png = eda.export_png(handle, out_dir / "after.png")
                if a_png:
                    after_png_str = str(a_png)

        # ---- Evaluate all 4 deterministic quality gates (after session closed & persisted) ----
        g1_ok = drc_after.error_count <= drc_before.error_count
        gates.append(
            GateCheckResult(
                gate_id="G1_DRC",
                name="原理图原生 DRC 门禁",
                passed=g1_ok,
                detail=f"DRC ERROR: {drc_before.error_count} -> {drc_after.error_count}",
            )
        )

        g2_ok = ov_after.overlap_count <= ov_before.overlap_count
        gates.append(
            GateCheckResult(
                gate_id="G2_OVERLAP",
                name="器件防重叠门禁",
                passed=g2_ok,
                detail=f"疑似重叠器件: {ov_before.overlap_count} -> {ov_after.overlap_count}",
            )
        )

        g3_ok, g3_msg = check_netlist_invariance(
            ir_before,
            ir_after,
            locked_components=lock_comps,
            locked_nets=lock_nets,
        )
        gates.append(
            GateCheckResult(
                gate_id="G3_NETLIST",
                name="锁定约束与原有连接不变性门禁",
                passed=g3_ok,
                detail=g3_msg,
            )
        )

        esch2_files = sorted((proj_dir / "sch").rglob("*.esch2"))
        val_errors = 0
        val_details: list[str] = []
        for sf in esch2_files:
            vrep = eda.format_validate(sf)
            if not vrep.ok or vrep.error_count > 0:
                val_errors += max(1, vrep.error_count)
                val_details.append(f"{sf.name}: {vrep.error_count} errors")
            else:
                val_details.append(f"{sf.name}: OK ({vrep.record_count} records)")
        g4_ok = val_errors == 0
        gates.append(
            GateCheckResult(
                gate_id="G4_FORMAT_VALIDATE",
                name="官方 format validate 磁盘源码门禁",
                passed=g4_ok,
                detail="; ".join(val_details) or "no .esch2 files",
            )
        )

        # Also fail transaction if any ECO operation raised hard FAILED error
        failed_ops = [o for o in op_results if o.status == "FAILED"]
        all_passed = all(g.passed for g in gates) and not failed_ops

        if not all_passed:
            failed_reasons = [f"{g.gate_id}({g.detail})" for g in gates if not g.passed]
            failed_reasons.extend(f"{o.op_id}({o.detail})" for o in failed_ops)
            restored_digest = snap.restore()
            return EcoExecutionReport(
                project_name=proj_dir.name,
                project_dir=str(proj_dir),
                status="ROLLED_BACK",
                baseline_digest=baseline_digest,
                final_digest=restored_digest,
                locked_components=sorted(lock_comps),
                locked_nets=sorted(lock_nets),
                operations=op_results,
                gates=gates,
                audit_before=audit_before,
                audit_after=audit_after,
                drc_errors_before=drc_before.error_count,
                drc_errors_after=drc_after.error_count,
                overlaps_before=ov_before.overlap_count,
                overlaps_after=ov_after.overlap_count,
                extended_parts_before=ext_before,
                extended_parts_after=ext_after,
                before_png=before_png_str,
                after_png=after_png_str,
                rollback_reason=" | ".join(failed_reasons),
            )

        from .snapshot import compute_manifest, manifest_digest

        final_digest = manifest_digest(compute_manifest(proj_dir))
        saved_types = max(0, ext_before - ext_after)
        return EcoExecutionReport(
            project_name=proj_dir.name,
            project_dir=str(proj_dir),
            status="COMMITTED",
            baseline_digest=baseline_digest,
            final_digest=final_digest,
            locked_components=sorted(lock_comps),
            locked_nets=sorted(lock_nets),
            operations=op_results,
            gates=gates,
            audit_before=audit_before,
            audit_after=audit_after,
            drc_errors_before=drc_before.error_count,
            drc_errors_after=drc_after.error_count,
            overlaps_before=ov_before.overlap_count,
            overlaps_after=ov_after.overlap_count,
            extended_parts_before=ext_before,
            extended_parts_after=ext_after,
            estimated_smt_fee_saved_cny=saved_types * 20,
            before_png=before_png_str,
            after_png=after_png_str,
        )
