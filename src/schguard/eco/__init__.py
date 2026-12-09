"""Transactional ECO execution, Basic Part matching, snapshot rollback, and reporting."""

from .bom_matcher import (
    VERIFIED_BASIC_CAPACITORS,
    VERIFIED_BASIC_RESISTORS,
    is_candidate_non_degrading,
    lookup_curated_basic_lcsc,
    resolve_basic_part,
)
from .executor import (
    EcoExecutionReport,
    EcoOperation,
    EcoOperationResult,
    GateCheckResult,
    SlotAllocator,
    check_drc_no_new_errors,
    check_netlist_invariance,
    compile_eco_plan,
    execute_eco_transaction,
)
from .reporter import render_html_report, render_markdown_report, write_eco_reports
from .snapshot import ProjectSnapshot, SnapshotDiff, compute_manifest, manifest_digest

__all__ = [
    "EcoExecutionReport",
    "EcoOperation",
    "EcoOperationResult",
    "GateCheckResult",
    "ProjectSnapshot",
    "SlotAllocator",
    "SnapshotDiff",
    "VERIFIED_BASIC_CAPACITORS",
    "VERIFIED_BASIC_RESISTORS",
    "check_drc_no_new_errors",
    "check_netlist_invariance",
    "compile_eco_plan",
    "compute_manifest",
    "execute_eco_transaction",
    "is_candidate_non_degrading",
    "lookup_curated_basic_lcsc",
    "manifest_digest",
    "render_html_report",
    "render_markdown_report",
    "resolve_basic_part",
    "write_eco_reports",
]
