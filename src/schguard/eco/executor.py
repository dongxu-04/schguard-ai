"""Transactional rollback-safe ECO execution engine with 4 verification gates & multi-page support."""

from __future__ import annotations

import hashlib
import json
import sys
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
from schguard.core.units import is_ground_net, parse_capacitance_farads
from schguard.eda import CanvasElement, DrcReport, EdaClient, OverlapReport, PinGeometry, SessionHandle
from schguard.log import get_logger

from .bom_matcher import derive_spec_floors, resolve_basic_part
from .layout import (
    SchematicLayoutPlanner,
    attach_net_endpoint,
    classify_net_flag,
    signal_stub_length,
    wire_vertical_decoupling_cap,
    wire_vertical_pull_resistor,
    wire_vertical_reset_rc_totem,
)
from .snapshot import ProjectSnapshot, compute_manifest, manifest_digest

logger = get_logger(__name__)


def _canonical(value: Any) -> Any:
    """Turn an operation parameter into JSON data with a deterministic order.

    Sets become sorted lists and mappings are ordered by key, so the same content always hashes the
    same way regardless of how a rule happened to build its values.
    """
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(item) for item in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def netlist_fingerprint(netlist: dict[str, Any]) -> str:
    """Digest of what a JLCEDA netlist says about its components, independent of the order it lists them.

    Every component contributes all of its properties and its pins (number, name and net). Two readings
    of the same circuit therefore give the same digest even when the editor returns components or pins
    in a different order, while any change to a component, its properties or its connections does not.
    """

    payload = json.dumps(
        _canonical(netlist.get("components") or {}),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# Shown after a rollback when the attached window still holds the rejected changes.
WINDOW_STALE_WARNING = (
    "附着的嘉立创 EDA 窗口里仍保留着已被回滚的改动，请勿保存该窗口。"
    "关闭这个工程时选择“不保存”，然后重新打开，窗口内容才会与磁盘上已恢复的工程一致。"
)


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

    @property
    def fingerprint(self) -> str:
        """Short digest of everything that determines what this operation does.

        `op_id` is only a position in the plan, so it cannot tell whether the project changed between
        `check` and `fix`. The digest covers the rule, action, targets and all parameters (including
        `connected_nets`, because approvals of BOM replacements depend on the circuit role) but not the
        free-text `reason`.
        """
        payload = json.dumps(
            {
                "rule_id": self.rule_id,
                "action_type": self.action_type,
                "target_designator": self.target_designator,
                "target_net": self.target_net,
                "params": _canonical(self.params),
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]

    @property
    def ref_id(self) -> str:
        """Approval token that names this exact operation, e.g. `ECO-01@3fa9c2d1`."""
        return f"{self.op_id}@{self.fingerprint}"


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
    # After a rollback on an attached user window: that window still shows changes which are not in
    # the restored files, or its live state could not be read. Saving the window would write the
    # rejected changes back.
    window_state_stale: bool = False


def _pin_direction(pin: PinGeometry, cx: float, cy: float) -> Literal["up", "down", "left", "right"]:
    s = (pin.side or "").strip().lower()
    if s == "left":
        return "left"
    if s == "right":
        return "right"
    if s == "top":
        return "up"
    if s == "bottom":
        return "down"
    dx = pin.x - cx
    if abs(dx) > 1e-3:
        return "right" if dx > 0 else "left"
    dy = pin.y - cy
    return "up" if dy >= 0 else "down"


def _find_target_pin_geometry(
    client: EdaClient,
    handle: SessionHandle,
    comp: ComponentIR | None,
    *,
    pin_name: str = "",
    net_name: str = "",
    page_name: str | None = None,
    cache: dict[str, list[PinGeometry]] | None = None,
) -> PinGeometry | None:
    """Resolve exact world-space geometry for a specific pin (by name or connected net) on `comp`."""
    if comp is None or not comp.primitive_id:
        return None
    pins_geom: list[PinGeometry]
    if cache is not None and comp.primitive_id in cache:
        pins_geom = cache[comp.primitive_id]
    else:
        try:
            pins_geom = client.get_pin_geometry(handle, comp.primitive_id, page_name=page_name)
        except Exception as exc:
            logger.debug("获取器件 %s 引脚几何坐标失败: %s", comp.designator, exc)
            pins_geom = []
        if cache is not None:
            cache[comp.primitive_id] = pins_geom

    if pin_name:
        want = pin_name.strip().upper()
        hit = next((pg for pg in pins_geom if pg.pin_name.upper() == want or pg.pin_number.upper() == want), None)
        if hit is not None:
            return hit

    if net_name:
        want_net = net_name.strip().upper()
        matched_nums = {p.number.upper() for p in comp.pins.values() if p.net.upper() == want_net}
        if matched_nums:
            hit = next((pg for pg in pins_geom if pg.pin_number.upper() in matched_nums), None)
            if hit is not None:
                return hit
    return None


def _ensure_floating_pin_labeled(
    client: EdaClient,
    handle: SessionHandle,
    comp: ComponentIR | None,
    pin_name: str,
    target_net: str,
    *,
    ir: SchematicIR | None = None,
    page_name: str | None = None,
    pin_cache: dict[str, list[PinGeometry]] | None = None,
) -> bool:
    """If `comp.<pin_name>` is currently floating (net == ''), attach a grid-snapped stub & NetFlag/NetLabel."""
    if comp is None or not comp.primitive_id or not pin_name or not target_net:
        return False
    matched_ir_pins = [p for p in comp.pins.values() if p.name.upper() == pin_name.upper()]
    if matched_ir_pins and any(p.net for p in matched_ir_pins):
        return False

    target_geom = _find_target_pin_geometry(
        client,
        handle,
        comp,
        pin_name=pin_name,
        page_name=page_name,
        cache=pin_cache,
    )
    if target_geom is None:
        return False

    cx = comp.x if comp.x is not None else target_geom.x
    cy = comp.y if comp.y is not None else target_geom.y
    direction = _pin_direction(target_geom, cx, cy)
    attach_net_endpoint(
        client,
        handle,
        pin_x=target_geom.x,
        pin_y=target_geom.y,
        net_name=target_net,
        direction=direction,
        ir=ir,
        page_name=page_name,
    )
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


def _format_error_problems(report: Any) -> list[dict[str, Any]]:
    raw = getattr(report, "problems", None) or []
    return [
        p
        for p in raw
        if isinstance(p, dict) and str(p.get("severity") or "error").upper() == "ERROR"
    ]


def _format_problem_signature(problem: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Stable error identity ignoring line/offset shifts caused by normal schematic edits."""
    return (
        str(problem.get("docType") or "").upper(),
        str(problem.get("docUuid") or ""),
        str(problem.get("code") or ""),
        str(problem.get("field") or ""),
        str(problem.get("type") or ""),
    )


def check_format_no_new_errors(
    after_report: Any,
    before_report: Any | None = None,
    *,
    file_label: str = "schematic.esch2",
) -> tuple[bool, str]:
    """Gate 4: verify zero NEW `format validate` errors were introduced (tolerates unchanged legacy lib errors)."""
    after_err_count = int(getattr(after_report, "error_count", 0) or 0)
    after_ok = bool(getattr(after_report, "ok", False))
    record_count = int(getattr(after_report, "record_count", 0) or 0)

    if after_ok and after_err_count == 0:
        return True, f"{file_label}: OK ({record_count} records)"

    effective_after = max(1, after_err_count)
    if before_report is None:
        return False, f"{file_label}: {effective_after} errors"

    before_err_count = int(getattr(before_report, "error_count", 0) or 0)
    before_ok = bool(getattr(before_report, "ok", False))
    if before_ok and before_err_count == 0:
        return False, f"{file_label}: 新增 {effective_after} 项格式错误 (0 -> {effective_after})"

    before_errs = _format_error_problems(before_report)
    after_errs = _format_error_problems(after_report)

    if before_errs or after_errs:
        before_sigs = Counter(_format_problem_signature(p) for p in before_errs)
        after_sigs = Counter(_format_problem_signature(p) for p in after_errs)
        new_sigs = after_sigs - before_sigs
        sch_after = sum(1 for p in after_errs if str(p.get("docType") or "").upper() == "SCH")
        if new_sigs or after_err_count > before_err_count:
            new_count = max(sum(new_sigs.values()), max(0, after_err_count - before_err_count))
            sample = "; ".join(
                f"{dt or '?'}:{code or '?'}:{field or typ or '?'}"
                for (dt, _uuid, code, field, typ) in list(new_sigs.elements())[:3]
            )
            suffix = f": {sample}" if sample else ""
            return False, (
                f"{file_label}: 新增 {new_count} 项格式错误 "
                f"(总数 {before_err_count} -> {after_err_count}){suffix}"
            )
        return True, (
            f"{file_label}: OK (新增 0 项；保留基线既有 {after_err_count} 项旧库告警，SCH {sch_after} 错)"
        )

    if after_err_count > before_err_count:
        return False, (
            f"{file_label}: 新增 {after_err_count - before_err_count} 项格式错误 "
            f"({before_err_count} -> {after_err_count})"
        )
    return True, f"{file_label}: OK (新增 0 项；保留基线既有 {after_err_count} 项告警)"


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


def _live_fingerprint(eda: EdaClient, handle: SessionHandle) -> str:
    """Fingerprint of what a window shows right now; empty when the window cannot be read."""
    try:
        return netlist_fingerprint(eda.get_netlist(handle))
    except Exception as exc:
        logger.debug("读取附着窗口实时网表指纹失败: %s", exc)
        return ""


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
    # Only a window the user opened outlives a rollback, so only its live state has to be compared
    # with the restored files afterwards.
    attached_user_window = existing_handle is not None and not existing_handle.owned_by_cli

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

        class _NoOpTransaction(Exception):
            def __init__(self, report: EcoExecutionReport) -> None:
                self.report = report

        try:
            session_ctx = (
                eda.session(idx_path, headless=headless)
                if owns_session
                else nullcontext(existing_handle)
            )
            with session_ctx as handle:
                assert handle is not None
                nl_before: dict[str, Any] | None = None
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
                if attached_user_window and existing_handle is not None:
                    # Reference for the comparison made after a rollback. An empty digest means the
                    # window could not be read and is later treated as not matching the files.
                    baseline_fingerprint = (
                        netlist_fingerprint(nl_before) if nl_before is not None else _live_fingerprint(eda, handle)
                    )
                else:
                    baseline_fingerprint = ""

                plan = operations if operations is not None else compile_eco_plan(audit_before)

                if not plan and not simulate_fault:
                    raise _NoOpTransaction(
                        EcoExecutionReport(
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
                    )

                if export_screenshots:
                    b_png = eda.export_png(handle, out_dir / "before.png")
                    if b_png:
                        before_png_str = str(b_png)

                # Build full-canvas 2D obstacle map (existing components, wires, flags, labels, title block)
                canvas_by_page: dict[str, list[CanvasElement]] = {}
                page_list = [p.page_name for p in handle.pages] or [handle.identity.page_name]
                for pg_name in dict.fromkeys(page_list):
                    canvas_by_page[pg_name] = eda.get_elements_in_region(handle, page_name=pg_name)

                planner = SchematicLayoutPlanner(
                    ir_before,
                    proj_dir=proj_dir,
                    canvas_elements_by_page=canvas_by_page,
                )
                pin_geom_cache: dict[str, list[PinGeometry]] = {}
                any_applied = False
                default_gnd = ir_before.preferred_ground_net()

                # Pre-allocate horizontally aligned column groups for sibling additive ops
                # (e.g. Type-C CC1+CC2 pull-downs near J1, I2C SCL+SDA pull-ups near U1, decoupling banks)
                def _resolve_op_anchor_comp(op_item: EcoOperation) -> ComponentIR | None:
                    if op_item.target_designator:
                        c_hit = ir_before.component_by_designator(op_item.target_designator)
                        if c_hit is not None:
                            return c_hit
                    if op_item.target_net:
                        peers = ir_before.components_on_net(op_item.target_net)
                        ic_or_conn = [p for p in peers if p.category in {"ic", "connector"}]
                        if ic_or_conn:
                            return ic_or_conn[0]
                        if peers:
                            return peers[0]
                    return None

                grouped_ops: dict[tuple[str, str, str, bool], list[EcoOperation]] = {}
                for op_item in plan:
                    if op_item.action_type not in {"add_pull_resistor", "add_decoupling_cap"}:
                        continue
                    if op_item.target_designator and op_item.target_designator.upper() in lock_comps:
                        continue
                    if op_item.target_net and op_item.target_net.upper() in lock_nets:
                        continue
                    ac = _resolve_op_anchor_comp(op_item)
                    pg = (ac.page_name if ac and ac.page_name else handle.identity.page_name)
                    rail_val = str(op_item.params.get("rail") or default_gnd)
                    is_pd = (
                        op_item.action_type == "add_pull_resistor"
                        and (classify_net_flag(rail_val, ir_before) in {"Ground", "AnalogGround", "ProtectGround"} or is_ground_net(rail_val))
                    )
                    gkey = (pg, ac.designator.upper() if ac else "", op_item.action_type, is_pd)
                    grouped_ops.setdefault(gkey, []).append(op_item)

                preallocated_centers: dict[str, tuple[float, float]] = {}
                for (pg, _ades, act_type, _is_pd), ops_in_grp in grouped_ops.items():
                    ac = _resolve_op_anchor_comp(ops_in_grp[0])
                    sample_pins: list[PinGeometry] = []
                    for oi in ops_in_grp:
                        pg_hit = _find_target_pin_geometry(
                            eda,
                            handle,
                            ac,
                            pin_name=str(oi.params.get("pin_name") or ""),
                            net_name=oi.target_net,
                            page_name=pg,
                            cache=pin_geom_cache,
                        )
                        if pg_hit is not None:
                            sample_pins.append(pg_hit)
                    if sample_pins:
                        avg_x = sum(p.x for p in sample_pins) / len(sample_pins)
                        avg_y = sum(p.y for p in sample_pins) / len(sample_pins)
                        anchor_xy: tuple[float, float] | None = (avg_x, avg_y)
                        pref_side = sample_pins[0].side or ""
                    else:
                        anchor_xy, pref_side = planner.component_anchor(ac)

                    if act_type == "add_decoupling_cap":
                        centers = planner.allocate_group_columns(
                            count=len(ops_in_grp),
                            col_pitch=80.0,
                            block_height=140.0,
                            left_pad=35.0,
                            right_pad=50.0,
                            page_name=pg,
                            anchor=anchor_xy,
                            prefer_side=pref_side,
                        )
                    else:
                        max_stub = max(signal_stub_length(oi.target_net) for oi in ops_in_grp)
                        lpad = max(65.0, max_stub + 10.0)
                        rpad = 60.0
                        centers = planner.allocate_group_columns(
                            count=len(ops_in_grp),
                            col_pitch=lpad + rpad,
                            block_height=140.0,
                            left_pad=lpad,
                            right_pad=rpad,
                            page_name=pg,
                            anchor=anchor_xy,
                            prefer_side=pref_side,
                        )
                    for oi, pt in zip(ops_in_grp, centers, strict=False):
                        preallocated_centers[oi.op_id] = pt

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
                            # A limit the original part does not state is derived from the circuit or the
                            # footprint; if that is impossible the replacement is not judged and not made.
                            floors, floor_problem = derive_spec_floors(comp, ir_before, op.params)
                            if floors is None:
                                op_results.append(
                                    EcoOperationResult(
                                        op_id=op.op_id,
                                        rule_id=op.rule_id,
                                        action_type=op.action_type,
                                        target=comp.designator,
                                        status="SKIPPED",
                                        detail=floor_problem,
                                    )
                                )
                                continue
                            pref = op.params.get("preferred_lcsc")

                            cand = resolve_basic_part(
                                eda,
                                handle,
                                category=category,
                                footprint=fp,
                                target_ohms=target_ohms,
                                target_farads=target_farads,
                                max_tolerance_pct=floors.max_tolerance_pct,
                                min_voltage_v=floors.min_voltage_v,
                                min_power_w=floors.min_power_w,
                                min_dielectric_rank=floors.min_dielectric_rank,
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
                                    detail=f"原地无损替换 {comp.designator} ({target_page}) -> {cand.name} ({cand.lcsc_id}, Basic Part)；下限来源：{floors.describe()}",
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

                            target_comp = _resolve_op_anchor_comp(op)
                            target_page = (
                                target_comp.page_name
                                if target_comp and target_comp.page_name
                                else handle.identity.page_name
                            )
                            pin_missing = bool(op.params.get("pin_missing_net"))
                            target_pin_geom = _find_target_pin_geometry(
                                eda,
                                handle,
                                target_comp,
                                pin_name=str(op.params.get("pin_name") or ""),
                                net_name=op.target_net,
                                page_name=target_page,
                                cache=pin_geom_cache,
                            )

                            if op.op_id in preallocated_centers:
                                cx, cy = preallocated_centers[op.op_id]
                            else:
                                anc, pside = planner.component_anchor(target_comp, pin_geom=target_pin_geom)
                                max_stub = signal_stub_length(op.target_net)
                                lpad = max(65.0, max_stub + 10.0)
                                cx, cy = planner.allocate_group_columns(
                                    count=1,
                                    col_pitch=lpad + 60.0,
                                    left_pad=lpad,
                                    right_pad=60.0,
                                    page_name=target_page,
                                    anchor=anc,
                                    prefer_side=pside,
                                )[0]

                            des = planner.next_designator("R")
                            placed = eda.add_component(
                                handle,
                                library_uuid=cand.library_uuid,
                                name=cand.name,
                                x=cx,
                                y=cy,
                                rotation=90,
                                designator=des,
                                page_name=target_page,
                            )
                            direct_wired = wire_vertical_pull_resistor(
                                eda,
                                handle,
                                primitive_id=placed["primitiveId"],
                                signal_net=op.target_net,
                                rail_net=rail,
                                ir=ir_before,
                                omap=planner.page_map(target_page),
                                direct_pin=target_pin_geom if pin_missing else None,
                                pin_was_floating=pin_missing,
                                page_name=target_page,
                            )
                            pin_labeled = False
                            if pin_missing and not direct_wired and target_comp is not None:
                                pin_labeled = _ensure_floating_pin_labeled(
                                    eda,
                                    handle,
                                    target_comp,
                                    str(op.params.get("pin_name") or ""),
                                    op.target_net,
                                    ir=ir_before,
                                    page_name=target_page,
                                    pin_cache=pin_geom_cache,
                                )
                            any_applied = True
                            stub_note = (
                                "（已 L 型导线直连悬空脚并挂载原生电源/地符号）"
                                if direct_wired
                                else ("（已自动从悬空引脚引线打标并挂载原生电源/地符号）" if pin_labeled else "")
                            )
                            op_results.append(
                                EcoOperationResult(
                                    op_id=op.op_id,
                                    rule_id=op.rule_id,
                                    action_type=op.action_type,
                                    target=op.target_net,
                                    status="APPLIED",
                                    detail=(
                                        f"新增竖直基础库电阻 {des} ({cand.value}, {cand.lcsc_id}) "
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

                            target_comp = _resolve_op_anchor_comp(op)
                            target_page = (
                                target_comp.page_name
                                if target_comp and target_comp.page_name
                                else handle.identity.page_name
                            )
                            pin_missing = bool(op.params.get("pin_missing_net"))
                            pin_labeled = False
                            if pin_missing and target_comp is not None:
                                pin_labeled = _ensure_floating_pin_labeled(
                                    eda,
                                    handle,
                                    target_comp,
                                    str(op.params.get("pin_name") or ""),
                                    rail,
                                    ir=ir_before,
                                    page_name=target_page,
                                    pin_cache=pin_geom_cache,
                                )

                            if op.op_id in preallocated_centers:
                                cx, cy = preallocated_centers[op.op_id]
                            else:
                                anc, pside = planner.component_anchor(target_comp)
                                cx, cy = planner.allocate_group_columns(
                                    count=1,
                                    col_pitch=80.0,
                                    left_pad=35.0,
                                    right_pad=50.0,
                                    page_name=target_page,
                                    anchor=anc,
                                    prefer_side=pside,
                                )[0]
                            des = planner.next_designator("C")
                            placed = eda.add_component(
                                handle,
                                library_uuid=cand.library_uuid,
                                name=cand.name,
                                x=cx,
                                y=cy,
                                rotation=90,
                                designator=des,
                                page_name=target_page,
                            )
                            wire_vertical_decoupling_cap(
                                eda,
                                handle,
                                primitive_id=placed["primitiveId"],
                                rail_net=rail,
                                ground_net=gnd_net,
                                ir=ir_before,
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
                                        f"新增竖直基础库滤波/去耦电容 {des} ({cand.value}, {cand.lcsc_id}) "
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
                            target_comp = _resolve_op_anchor_comp(op)
                            target_page = (
                                target_comp.page_name
                                if target_comp and target_comp.page_name
                                else handle.identity.page_name
                            )
                            pin_missing = bool(op.params.get("pin_missing_net"))
                            target_pin_geom = _find_target_pin_geometry(
                                eda,
                                handle,
                                target_comp,
                                pin_name=str(op.params.get("pin_name") or ""),
                                net_name=op.target_net,
                                page_name=target_page,
                                cache=pin_geom_cache,
                            )
                            anc, pside = planner.component_anchor(target_comp, pin_geom=target_pin_geom)

                            created: list[str] = []
                            direct_wired = False
                            if r_cand and c_cand:
                                # Unified vertical Reset RC totem-pole: Power -> R -> midpoint tap -> C -> Ground
                                tcx, tcy = planner.allocate_reset_totem_center(
                                    page_name=target_page,
                                    anchor=anc,
                                    prefer_side=pside,
                                )
                                rdes = planner.next_designator("R")
                                cdes = planner.next_designator("C")
                                r_placed = eda.add_component(
                                    handle,
                                    library_uuid=r_cand.library_uuid,
                                    name=r_cand.name,
                                    x=tcx,
                                    y=tcy + 40.0,
                                    rotation=90,
                                    designator=rdes,
                                    page_name=target_page,
                                )
                                c_placed = eda.add_component(
                                    handle,
                                    library_uuid=c_cand.library_uuid,
                                    name=c_cand.name,
                                    x=tcx,
                                    y=tcy - 40.0,
                                    rotation=90,
                                    designator=cdes,
                                    page_name=target_page,
                                )
                                direct_wired = wire_vertical_reset_rc_totem(
                                    eda,
                                    handle,
                                    res_primitive_id=r_placed["primitiveId"],
                                    cap_primitive_id=c_placed["primitiveId"],
                                    signal_net=op.target_net,
                                    rail_net=rail,
                                    ground_net=gnd_net,
                                    ir=ir_before,
                                    omap=planner.page_map(target_page),
                                    direct_pin=target_pin_geom if pin_missing else None,
                                    pin_was_floating=pin_missing,
                                    page_name=target_page,
                                )
                                created.extend([rdes, cdes])
                            elif r_cand:
                                rx, ry = planner.allocate_group_columns(
                                    count=1, page_name=target_page, anchor=anc, prefer_side=pside
                                )[0]
                                rdes = planner.next_designator("R")
                                r_placed = eda.add_component(
                                    handle,
                                    library_uuid=r_cand.library_uuid,
                                    name=r_cand.name,
                                    x=rx,
                                    y=ry,
                                    rotation=90,
                                    designator=rdes,
                                    page_name=target_page,
                                )
                                direct_wired = wire_vertical_pull_resistor(
                                    eda,
                                    handle,
                                    primitive_id=r_placed["primitiveId"],
                                    signal_net=op.target_net,
                                    rail_net=rail,
                                    ir=ir_before,
                                    omap=planner.page_map(target_page),
                                    direct_pin=target_pin_geom if pin_missing else None,
                                    pin_was_floating=pin_missing,
                                    page_name=target_page,
                                )
                                created.append(rdes)
                            elif c_cand:
                                cx, cy = planner.allocate_group_columns(
                                    count=1, page_name=target_page, anchor=anc, prefer_side=pside
                                )[0]
                                cdes = planner.next_designator("C")
                                c_placed = eda.add_component(
                                    handle,
                                    library_uuid=c_cand.library_uuid,
                                    name=c_cand.name,
                                    x=cx,
                                    y=cy,
                                    rotation=90,
                                    designator=cdes,
                                    page_name=target_page,
                                )
                                wire_vertical_decoupling_cap(
                                    eda,
                                    handle,
                                    primitive_id=c_placed["primitiveId"],
                                    rail_net=op.target_net,
                                    ground_net=gnd_net,
                                    ir=ir_before,
                                    page_name=target_page,
                                )
                                created.append(cdes)

                            pin_labeled = False
                            if pin_missing and not direct_wired and target_comp is not None:
                                pin_labeled = _ensure_floating_pin_labeled(
                                    eda,
                                    handle,
                                    target_comp,
                                    str(op.params.get("pin_name") or ""),
                                    op.target_net,
                                    ir=ir_before,
                                    page_name=target_page,
                                    pin_cache=pin_geom_cache,
                                )
                            any_applied = any_applied or bool(created)
                            stub_note = (
                                "（一体化竖直 RC 图腾柱已 L 型直连悬空脚）"
                                if direct_wired
                                else ("（已自动从悬空引脚引线打标）" if pin_labeled else "（一体化竖直 RC 图腾柱）")
                            )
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
                        designator=planner.next_designator("R"),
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
            g4_ok = True
            val_details: list[str] = []
            for sf in esch2_files:
                vrep = eda.format_validate(sf)
                before_vrep: Any = None
                if not vrep.ok or vrep.error_count > 0:
                    base_sf = snap.baseline_file(sf)
                    if base_sf is not None:
                        before_vrep = eda.format_validate(base_sf)
                file_ok, file_detail = check_format_no_new_errors(
                    vrep,
                    before_vrep,
                    file_label=sf.name,
                )
                if not file_ok:
                    g4_ok = False
                val_details.append(file_detail)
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
                window_stale = False
                if attached_user_window and existing_handle is not None:
                    # The files are back at the baseline. A window that no longer matches them still
                    # shows the rejected changes, and saving it would write them over the restore.
                    live_fingerprint = _live_fingerprint(eda, existing_handle)
                    window_stale = not baseline_fingerprint or live_fingerprint != baseline_fingerprint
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
                    window_state_stale=window_stale,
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
        except _NoOpTransaction as noop:
            # Session is already closed by `with session_ctx`. Restore any benign editor-open
            # metadata/EOL rewrites (e.g. CRLF -> LF on Windows checkouts) so NO_OP is byte-identical.
            if owns_session and not snap.diff().is_clean:
                snap.restore()
            return noop.report
        except Exception:
            # Guaranteed atomic rollback even on mid-transaction crash / timeout!
            # NEVER close/destroy an attached user-owned GUI window.
            if not owns_session and existing_handle is not None:
                if existing_handle.owned_by_cli:
                    eda.close_session(existing_handle.session_id, destroy=True)
            snap.restore()
            if attached_user_window:
                # No report is returned on this path, so the warning goes to the terminal directly.
                print(f"⚠ {WINDOW_STALE_WARNING}", file=sys.stderr)
            raise
