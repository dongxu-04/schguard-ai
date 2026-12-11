"""Unified deterministic rule engine with chip-knowledge injection & locked-constraint guardrails."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from schguard.core.ir import AuditReport, Finding, SchematicIR
from schguard.core.knowledge import ChipKnowledgeStore

from .r1_usbc import check_r1_usbc
from .r2_bus import check_r2_bus
from .r3_power import check_r3_power
from .r4_voltage_domain import check_r4_voltage_domain
from .r5_bom_jlc import check_r5_bom_jlc
from .r6_mcu_minsys import check_r6_mcu_minsys

RuleFn = Callable[[SchematicIR, ChipKnowledgeStore | None], list[Finding]]

ALL_RULE_GROUPS: dict[str, RuleFn] = {
    "R1_USBC": check_r1_usbc,
    "R2_BUS": check_r2_bus,
    "R3_POWER": check_r3_power,
    "R4_VOLTAGE_DOMAIN": check_r4_voltage_domain,
    "R5_BOM_JLC": check_r5_bom_jlc,
    "R6_MCU": check_r6_mcu_minsys,
}


def run_audit(
    ir: SchematicIR,
    *,
    enabled_groups: Iterable[str] | None = None,
    locked_components: Iterable[str] = (),
    locked_nets: Iterable[str] = (),
    knowledge_store: ChipKnowledgeStore | None = None,
    drc_errors: int = 0,
    drc_warnings: int = 0,
    overlap_count: int = 0,
    board_name: str = "",
    pages_scanned: list[str] | None = None,
    other_schematics_in_project: list[str] | None = None,
    l1_metadata_loaded: bool = False,
    coverage_notes: list[str] | None = None,
    drc_summary: dict[str, Any] | None = None,
) -> AuditReport:
    """Execute deterministic R1-R6 rules on SchematicIR and enforce locked-constraint guardrails."""
    lock_comps = {c.strip().upper() for c in locked_components if c.strip()}
    lock_nets = {n.strip().upper() for n in locked_nets if n.strip()}
    store = knowledge_store or ChipKnowledgeStore()

    groups = list(enabled_groups) if enabled_groups is not None else list(ALL_RULE_GROUPS.keys())
    findings: list[Finding] = []
    for grp in groups:
        fn = ALL_RULE_GROUPS.get(grp)
        if fn is None:
            raise ValueError(f"Unknown rule group: {grp}")
        findings.extend(fn(ir, store))

    # Enforce locked-constraint guardrail (with component->connected-net penetration for mutations)
    for finding in findings:
        hit_comps = [d for d in finding.component_designators if d.strip().upper() in lock_comps]
        candidate_nets: list[str] = list(finding.net_names)
        for hint in finding.suggested_actions:
            if hint.target_net:
                candidate_nets.append(hint.target_net)
            if hint.action_type in {"replace_component", "update_resistor_value"} and hint.target_designator:
                comp = ir.component_by_designator(hint.target_designator)
                if comp is not None:
                    candidate_nets.extend(comp.pin_nets())

        hit_nets = sorted({n for n in candidate_nets if n.strip().upper() in lock_nets})
        if hit_comps or hit_nets:
            finding.locked = True
            finding.auto_fixable = False
            parts = []
            if hit_comps:
                parts.append(f"锁定器件({', '.join(hit_comps)})")
            if hit_nets:
                parts.append(f"锁定网络({', '.join(hit_nets)})")
            finding.blocked_reason = f"命中用户{'与'.join(parts)}约束，保留诊断但禁止自动修改。"

    return AuditReport(
        project_id=ir.project_id,
        project_name=ir.project_name,
        board_name=board_name,
        schematic_name=ir.schematic_name,
        page_name=ir.page_name,
        pages_scanned=list(pages_scanned) if pages_scanned is not None else [ir.page_name],
        other_schematics_in_project=list(other_schematics_in_project or []),
        l1_metadata_loaded=l1_metadata_loaded,
        coverage_notes=list(coverage_notes or []),
        component_count=len(ir.components),
        net_count=len(ir.nets),
        locked_components=sorted(lock_comps),
        locked_nets=sorted(lock_nets),
        drc_errors=drc_errors,
        drc_warnings=drc_warnings,
        drc_summary=dict(drc_summary or {}),
        overlap_count=overlap_count,
        findings=findings,
    )
