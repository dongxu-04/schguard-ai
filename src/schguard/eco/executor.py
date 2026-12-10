"""Transactional rollback-safe ECO execution engine with 4 verification gates & multi-page support."""

from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from schguard.core import (
    AuditReport,
    ChipKnowledgeStore,
    ComponentIR,
    SchematicIR,
    build_ir_from_netlist,
    load_esch2_overlays,
)
from schguard.core.rules import run_audit
from schguard.core.units import parse_capacitance_farads
from schguard.eda import DrcReport, EdaClient, OverlapReport, PinGeometry, SessionHandle

from .bom_matcher import resolve_basic_part
from .snapshot import ProjectSnapshot, compute_manifest, manifest_digest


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


def _rects_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


class SlotAllocator:
    """Multi-page AABB collision-avoiding placement grid using real .esch2 symbol bounding boxes."""

    def __init__(
        self,
        ir: SchematicIR,
        *,
        symbol_margin: float = 40.0,
        passive_half_w: float = 58.0,
        passive_half_h: float = 34.0,
    ) -> None:
        self.symbol_margin = symbol_margin
        self.passive_half_w = passive_half_w
        self.passive_half_h = passive_half_h
        self.default_page = ir.page_name or "P1"
        self.occupied_boxes: dict[str, list[tuple[float, float, float, float]]] = {}
        self.used_designators: set[str] = {c.designator.upper() for c in ir.components}

        for c in ir.components:
            page = c.page_name or self.default_page
            if c.bbox is not None:
                x0, y0, x1, y1 = c.bbox
                box = (x0 - symbol_margin, y0 - symbol_margin, x1 + symbol_margin, y1 + symbol_margin)
                self.occupied_boxes.setdefault(page, []).append(box)
            elif c.x is not None and c.y is not None:
                box = (c.x - 65.0, c.y - 50.0, c.x + 65.0, c.y + 50.0)
                self.occupied_boxes.setdefault(page, []).append(box)

    def next_designator(self, prefix: str) -> str:
        """Allocate the next unused component designator starting at <prefix>901."""
        idx = 901
        while f"{prefix.upper()}{idx}" in self.used_designators:
            idx += 1
        des = f"{prefix.upper()}{idx}"
        self.used_designators.add(des)
        return des

    def allocate_position(self, page_name: str | None = None) -> tuple[float, float]:
        """Find a collision-free coordinate inside A4 bounds on the requested page."""
        page = page_name or self.default_page
        obstacles = self.occupied_boxes.setdefault(page, [])
        hw, hh = self.passive_half_w, self.passive_half_h

        for y in range(160, 710, 80):
            for x in range(200, 1020, 130):
                cand_box = (x - hw, y - hh, x + hw, y + hh)
                if not any(_rects_overlap(cand_box, obs) for obs in obstacles):
                    obstacles.append(cand_box)
                    return float(x), float(y)

        # Fallback row if sheet is extremely dense
        idx = len(obstacles)
        pt = (200.0 + 130.0 * (idx % 6), 740.0)
        obstacles.append((pt[0] - hw, pt[1] - hh, pt[0] + hw, pt[1] + hh))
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
    *,
    page_name: str | None = None,
    stub: float = 30.0,
) -> None:
    pins = client.get_pin_geometry(handle, primitive_id, page_name=page_name)
    if len(pins) < 2:
        raise RuntimeError(f"Expected >=2 pins for passive {primitive_id}, got {len(pins)}")
    for pin, net_name in ((pins[0], net1), (pins[1], net2)):
        ddx, ddy = _outward_stub_delta(pin, cx, cy, stub=stub)
        ex, ey = pin.x + ddx, pin.y + ddy
        client.add_wire(handle, points=[[pin.x, pin.y], [ex, ey]], page_name=page_name)
        client.add_net_label(handle, x=ex, y=ey, net=net_name, page_name=page_name)


def _ensure_floating_pin_labeled(
    client: EdaClient,
    handle: SessionHandle,
    comp: ComponentIR | None,
    pin_name: str,
    target_net: str,
    *,
    page_name: str | None = None,
    stub: float = 30.0,
) -> bool:
    """If `comp.<pin_name>` is currently floating (net == ''), wire an outward stub & net label to it."""
    if comp is None or not comp.primitive_id or not pin_name or not target_net:
        return False
    # Check whether pin already has a net in IR
    matched_ir_pins = [p for p in comp.pins.values() if p.name.upper() == pin_name.upper()]
    if matched_ir_pins and any(p.net for p in matched_ir_pins):
        return False

    pins_geom = client.get_pin_geometry(handle, comp.primitive_id, page_name=page_name)
    target_geom = next((pg for pg in pins_geom if pg.pin_name.upper() == pin_name.upper()), None)
    if target_geom is None:
        return False

    cx = comp.x if comp.x is not None else target_geom.x
    cy = comp.y if comp.y is not None else target_geom.y
    ddx, ddy = _outward_stub_delta(target_geom, cx, cy, stub=stub)
    ex, ey = target_geom.x + ddx, target_geom.y + ddy
    client.add_wire(handle, points=[[target_geom.x, target_geom.y], [ex, ey]], page_name=page_name)
    client.add_net_label(handle, x=ex, y=ey, net=target_net, page_name=page_name)
    return True


def compile_eco_plan(audit: AuditReport) -> list[EcoOperation]:
    """Compile actionable, unlocked findings from an AuditReport into a deduplicated ECO plan."""
    ops: list[EcoOperation] = []
    seen_targets: set[tuple[str, str]] = set()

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
                key = ("COMPONENT_MUTATION", hint.target_designator.upper())
            else:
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


def check_drc_no_new_errors(drc_before: DrcReport, drc_after: DrcReport) -> tuple[bool, str]:
    """Gate 1: verify zero NEW DRC errors were introduced (compares violation multiset, not just totals)."""
    before_sigs = Counter(v.signature() for v in drc_before.error_violations())
    after_sigs = Counter(v.signature() for v in drc_after.error_violations())
    new_errors = after_sigs - before_sigs
    if new_errors:
        sample = "; ".join(f"{rule}:{msg}" for (_t, rule, msg) in list(new_errors.elements())[:3])
        return False, (
            f"新增 {sum(new_errors.values())} 项 DRC ERROR "
            f"(总数 {drc_before.error_count} -> {drc_after.error_count}): {sample}"
        )
    return True, f"DRC ERROR: {drc_before.error_count} -> {drc_after.error_count}（新增 0 项）"


def check_netlist_invariance(
    ir_before: SchematicIR,
    ir_after: SchematicIR,
    *,
    locked_components: set[str],
    locked_nets: set[str],
) -> tuple[bool, str]:
    """Gate 3: verify locked components, locked nets, and existing component integrity are intact."""
    issues: list[str] = []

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

    for nname in sorted(locked_nets):
        n0 = next((v for k, v in ir_before.nets.items() if k.upper() == nname), None)
        n1 = next((v for k, v in ir_after.nets.items() if k.upper() == nname), None)
        if n0 is None:
            continue
        set0 = {(p.designator.upper(), p.pin_number) for p in n0.pins}
        set1 = {(p.designator.upper(), p.pin_number) for p in (n1.pins if n1 else [])}
        if set0 != set1:
            issues.append(f"锁定网络 {nname} 连接集合变化: {sorted(set0)} -> {sorted(set1)}")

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
    return len(
        {
            c.lcsc_id
            for c in ir.components
            if c.is_extended_part and c.category in {"resistor", "capacitor"} and c.is_two_pin and c.lcsc_id
        }
    )


def execute_eco_transaction(
    project_path: Path,
    *,
    operations: list[EcoOperation] | None = None,
    locked_components: list[str] | None = None,
    locked_nets: list[str] | None = None,
    knowledge_store: ChipKnowledgeStore | None = None,
    headless: bool = True,
    export_screenshots: bool = True,
    report_dir: Path | None = None,
    simulate_fault: bool = False,
    client: EdaClient | None = None,
    existing_handle: SessionHandle | None = None,
    precomputed_baseline: tuple[SchematicIR, AuditReport, DrcReport, OverlapReport] | None = None,
) -> EcoExecutionReport:
    """Execute transactional ECO revisions under guaranteed snapshot rollback and 4 quality gates."""
    eda = client or EdaClient()
    lock_comps = {c.strip().upper() for c in (locked_components or []) if c.strip()}
    lock_nets = {n.strip().upper() for n in (locked_nets or []) if n.strip()}
    store = knowledge_store or ChipKnowledgeStore()

    from schguard.eda import resolve_project_index

    idx_path = resolve_project_index(project_path)
    proj_dir = idx_path.parent
    # Keep default reports strictly outside proj_dir so project directory stays clean
    out_dir = report_dir or (proj_dir.parent / f".schguard_reports_{proj_dir.name}")

    # When attached to a user-owned live GUI window, flush pending edits to disk BEFORE snapshot!
    if existing_handle is not None and not existing_handle.owned_by_cli:
        eda.save_and_sync(existing_handle)

    with ProjectSnapshot(proj_dir) as snap:
        baseline_digest = snap.baseline_digest
        before_png_str = ""
        after_png_str = ""
        op_results: list[EcoOperationResult] = []
        gates: list[GateCheckResult] = []
        owns_session = existing_handle is None

        try:
            session_ctx = (
                eda.session(idx_path, headless=headless)
                if owns_session
                else nullcontext(existing_handle)
            )
            with session_ctx as handle:
                assert handle is not None
                if precomputed_baseline is not None:
                    ir_before, audit_before, drc_before, ov_before = precomputed_baseline
                else:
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
                        knowledge_store=store,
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
                default_gnd = ir_before.preferred_ground_net()

                for op in plan:
                    # Defense-in-depth lock checks (component + net + component's attached nets)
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

                            # Penetrating lock-net guard for component mutations
                            hit_pin_nets = sorted(n for n in comp.pin_nets() if n.upper() in lock_nets)
                            if hit_pin_nets:
                                op_results.append(
                                    EcoOperationResult(
                                        op_id=op.op_id,
                                        rule_id=op.rule_id,
                                        action_type=op.action_type,
                                        target=comp.designator,
                                        status="BLOCKED",
                                        detail=f"器件连接了锁定网络 ({', '.join(hit_pin_nets)})，执行器拒绝修改。",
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
                            min_v = (
                                float(op.params["min_voltage_v"])
                                if op.params.get("min_voltage_v") is not None
                                else comp.voltage_rating_v
                            )
                            min_w = (
                                float(op.params["min_power_w"])
                                if op.params.get("min_power_w") is not None
                                else comp.power_rating_w
                            )
                            min_diel = (
                                int(op.params["min_dielectric_rank"])
                                if op.params.get("min_dielectric_rank") is not None
                                else (comp.dielectric_rank[1] if comp.dielectric_rank else None)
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
                                min_voltage_v=min_v,
                                min_power_w=min_w,
                                min_dielectric_rank=min_diel,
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
                                        detail="未找到满足阻容/精度/耐压/功率不降级约束的基础库候选料，已安全跳过。",
                                    )
                                )
                                continue

                            target_page = comp.page_name or handle.identity.page_name
                            eda.replace_component(
                                handle,
                                primitive_id=comp.primitive_id,
                                library_uuid=cand.library_uuid,
                                name=cand.name,
                                page_name=target_page,
                            )
                            any_applied = True
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=comp.designator,
                                    status="APPLIED",
                                    detail=f"原地无损替换 {comp.designator} ({target_page}) -> {cand.name} ({cand.lcsc_id}, Basic Part)",
                                    old_lcsc=comp.lcsc_id,
                                    new_lcsc=cand.lcsc_id,
                                    old_value=comp.value,
                                    new_value=cand.value,
                                )
                            )

                        elif op.action_type == "add_pull_resistor":
                            ohms = float(op.params.get("ohms") or 4700.0)
                            rail = str(op.params.get("rail") or default_gnd)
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

                            target_comp = (
                                ir_before.component_by_designator(op.target_designator)
                                if op.target_designator
                                else None
                            )
                            target_page = (
                                target_comp.page_name
                                if target_comp and target_comp.page_name
                                else handle.identity.page_name
                            )

                            # Auto-stub truly floating IC/connector pins before placing pull resistor
                            pin_labeled = False
                            if op.params.get("pin_missing_net") and target_comp is not None:
                                pin_labeled = _ensure_floating_pin_labeled(
                                    eda,
                                    handle,
                                    target_comp,
                                    str(op.params.get("pin_name") or ""),
                                    op.target_net,
                                    page_name=target_page,
                                )

                            cx, cy = allocator.allocate_position(page_name=target_page)
                            des = allocator.next_designator("R")
                            placed = eda.add_component(
                                handle,
                                library_uuid=cand.library_uuid,
                                name=cand.name,
                                x=cx,
                                y=cy,
                                designator=des,
                                page_name=target_page,
                            )
                            _wire_two_pin_passive(
                                eda,
                                handle,
                                placed["primitiveId"],
                                cx,
                                cy,
                                op.target_net,
                                rail,
                                page_name=target_page,
                            )
                            any_applied = True
                            stub_note = "（已自动从悬空引脚引线打标）" if pin_labeled else ""
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=op.target_net,
                                    status="APPLIED",
                                    detail=(
                                        f"新增基础库电阻 {des} ({cand.value}, {cand.lcsc_id}) "
                                        f"连接 {op.target_net} <-> {rail} @ ({cx:g},{cy:g}){stub_note}"
                                    ),
                                    new_lcsc=cand.lcsc_id,
                                    new_value=cand.value,
                                    created_designators=[des],
                                )
                            )

                        elif op.action_type == "add_decoupling_cap":
                            cap_text = str(op.params.get("capacitance") or "100nF")
                            farads = parse_capacitance_farads(cap_text) or 100e-9
                            rail = str(op.params.get("rail") or op.target_net or "3V3")
                            gnd_net = str(op.params.get("ground_net") or default_gnd)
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

                            target_comp = (
                                ir_before.component_by_designator(op.target_designator)
                                if op.target_designator
                                else None
                            )
                            target_page = (
                                target_comp.page_name
                                if target_comp and target_comp.page_name
                                else handle.identity.page_name
                            )

                            pin_labeled = False
                            if op.params.get("pin_missing_net") and target_comp is not None:
                                pin_labeled = _ensure_floating_pin_labeled(
                                    eda,
                                    handle,
                                    target_comp,
                                    str(op.params.get("pin_name") or ""),
                                    rail,
                                    page_name=target_page,
                                )

                            cx, cy = allocator.allocate_position(page_name=target_page)
                            des = allocator.next_designator("C")
                            placed = eda.add_component(
                                handle,
                                library_uuid=cand.library_uuid,
                                name=cand.name,
                                x=cx,
                                y=cy,
                                designator=des,
                                page_name=target_page,
                            )
                            _wire_two_pin_passive(
                                eda,
                                handle,
                                placed["primitiveId"],
                                cx,
                                cy,
                                rail,
                                gnd_net,
                                page_name=target_page,
                            )
                            any_applied = True
                            stub_note = "（已自动从悬空引脚引线打标）" if pin_labeled else ""
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=rail,
                                    status="APPLIED",
                                    detail=(
                                        f"新增基础库滤波/去耦电容 {des} ({cand.value}, {cand.lcsc_id}) "
                                        f"连接 {rail} <-> {gnd_net} @ ({cx:g},{cy:g}){stub_note}"
                                    ),
                                    new_lcsc=cand.lcsc_id,
                                    new_value=cand.value,
                                    created_designators=[des],
                                )
                            )

                        elif op.action_type == "add_reset_rc":
                            ohms = float(op.params.get("ohms") or 10000.0)
                            rail = str(op.params.get("rail") or "3V3")
                            gnd_net = str(op.params.get("ground_net") or default_gnd)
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
                            target_comp = (
                                ir_before.component_by_designator(op.target_designator)
                                if op.target_designator
                                else None
                            )
                            target_page = (
                                target_comp.page_name
                                if target_comp and target_comp.page_name
                                else handle.identity.page_name
                            )

                            pin_labeled = False
                            if op.params.get("pin_missing_net") and target_comp is not None:
                                pin_labeled = _ensure_floating_pin_labeled(
                                    eda,
                                    handle,
                                    target_comp,
                                    str(op.params.get("pin_name") or ""),
                                    op.target_net,
                                    page_name=target_page,
                                )

                            created: list[str] = []
                            if r_cand:
                                rx, ry = allocator.allocate_position(page_name=target_page)
                                rdes = allocator.next_designator("R")
                                r_placed = eda.add_component(
                                    handle,
                                    library_uuid=r_cand.library_uuid,
                                    name=r_cand.name,
                                    x=rx,
                                    y=ry,
                                    designator=rdes,
                                    page_name=target_page,
                                )
                                _wire_two_pin_passive(
                                    eda,
                                    handle,
                                    r_placed["primitiveId"],
                                    rx,
                                    ry,
                                    op.target_net,
                                    rail,
                                    page_name=target_page,
                                )
                                created.append(rdes)
                            if c_cand:
                                cx, cy = allocator.allocate_position(page_name=target_page)
                                cdes = allocator.next_designator("C")
                                c_placed = eda.add_component(
                                    handle,
                                    library_uuid=c_cand.library_uuid,
                                    name=c_cand.name,
                                    x=cx,
                                    y=cy,
                                    designator=cdes,
                                    page_name=target_page,
                                )
                                _wire_two_pin_passive(
                                    eda,
                                    handle,
                                    c_placed["primitiveId"],
                                    cx,
                                    cy,
                                    op.target_net,
                                    gnd_net,
                                    page_name=target_page,
                                )
                                created.append(cdes)
                            any_applied = any_applied or bool(created)
                            stub_note = "（已自动从悬空引脚引线打标）" if pin_labeled else ""
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=op.target_net,
                                    status="APPLIED" if created else "SKIPPED",
                                    detail=f"为复位网络 {op.target_net} 补全 RC 上拉({rail})与滤波({gnd_net}): {', '.join(created)}{stub_note}",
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
                    victim = ir_before.components[0]
                    vx = victim.x if victim.x is not None else 400.0
                    vy = victim.y if victim.y is not None else 300.0
                    vpage = victim.page_name or handle.identity.page_name
                    c_fault = eda.get_device_by_lcsc(handle, "C25804")
                    eda.add_component(
                        handle,
                        library_uuid=c_fault.library_uuid,
                        name=c_fault.name,
                        x=vx,
                        y=vy,
                        designator=allocator.next_designator("R"),
                        page_name=vpage,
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
                    knowledge_store=store,
                    drc_errors=drc_after.error_count,
                    drc_warnings=drc_after.warn_count,
                    overlap_count=ov_after.overlap_count,
                )
                ext_after = _count_unique_extended_passives(ir_after)

                if export_screenshots and any_applied:
                    a_png = eda.export_png(handle, out_dir / "after.png")
                    if a_png:
                        after_png_str = str(a_png)

            # ---- Evaluate all 4 deterministic quality gates ----
            g1_ok, g1_detail = check_drc_no_new_errors(drc_before, drc_after)
            gates.append(
                GateCheckResult(
                    gate_id="G1_DRC",
                    name="原理图原生 DRC 增量零新增门禁",
                    passed=g1_ok,
                    detail=g1_detail,
                )
            )

            g2_ok = ov_after.overlap_count <= ov_before.overlap_count
            gates.append(
                GateCheckResult(
                    gate_id="G2_OVERLAP",
                    name="器件防重叠门禁（多页全检）",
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

            failed_ops = [o for o in op_results if o.status == "FAILED"]
            all_passed = all(g.passed for g in gates) and not failed_ops

            if not all_passed:
                # Close borrowed CLI-owned session before restoring snapshot so editor doesn't overwrite restore.
                # NEVER close/destroy an attached user-owned GUI window!
                if not owns_session and existing_handle is not None:
                    if existing_handle.owned_by_cli:
                        eda.close_session(existing_handle.session_id, destroy=True)
                    else:
                        try:
                            eda.wait_dual_barriers(existing_handle)
                        except Exception:
                            pass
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
        except Exception:
            # Guaranteed atomic rollback even on mid-transaction crash / timeout!
            # NEVER close/destroy an attached user-owned GUI window.
            if not owns_session and existing_handle is not None:
                if existing_handle.owned_by_cli:
                    eda.close_session(existing_handle.session_id, destroy=True)
            snap.restore()
            raise
