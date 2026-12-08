"""Bounded 3-stage AI Agent orchestration loop over deterministic EDA/ECO tools."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from schguard.core import AuditReport, build_ir_from_netlist, load_esch2_overlays
from schguard.core.rules import run_audit
from schguard.eco import (
    EcoExecutionReport,
    EcoOperation,
    compile_eco_plan,
    execute_eco_transaction,
    write_eco_reports,
)
from schguard.eda import EdaClient, resolve_project_index

from .prompts import build_intent_messages, build_plan_messages, build_summary_messages
from .providers import LlmClient, ProviderConfig


class AgentIntent(BaseModel):
    """Structured task intent and user constraints extracted by Stage 1 LLM."""

    objective: str = "执行原理图深度体检并安全完成自动 ECO 改版"
    locked_components: list[str] = Field(default_factory=list)
    locked_nets: list[str] = Field(default_factory=list)
    allow_electrical_fixes: bool = True
    allow_bom_optimization: bool = True
    dry_run: bool = False


class RejectedOpNote(BaseModel):
    """Optional rationale if the LLM rejects a candidate ECO operation."""

    op_id: str
    reason: str = ""


class AgentEcoDecision(BaseModel):
    """Structured Stage 2 engineering review and ECO approval decision."""

    approved_op_ids: list[str] = Field(default_factory=list)
    rejected_ops: list[RejectedOpNote] = Field(default_factory=list)
    engineering_diagnosis: str = ""
    manual_tradeoff_advice: list[str] = Field(default_factory=list)


class TraceStep(BaseModel):
    """Auditable telemetry record for a single Agent reasoning or tool stage."""

    stage: str
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    detail: dict[str, Any] = Field(default_factory=dict)


class AgentRunResult(BaseModel):
    """Complete reproducible result & audit trace of one SchGuard-AI Agent run."""

    vendor: str
    vendor_label: str
    model_requested: str
    model_reported: str = ""
    project_name: str
    user_prompt: str
    intent: AgentIntent
    decision: AgentEcoDecision
    audit_before: AuditReport
    eco_report: EcoExecutionReport | None = None
    final_summary: str = ""
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_latency_ms: int = 0
    steps: list[TraceStep] = Field(default_factory=list)
    trace_file: str = ""
    report_markdown: str = ""
    report_html: str = ""


def _compact_audit_for_llm(audit: AuditReport) -> dict[str, Any]:
    return {
        "project_name": audit.project_name,
        "component_count": audit.component_count,
        "net_count": audit.net_count,
        "drc_errors": audit.drc_errors,
        "overlap_count": audit.overlap_count,
        "locked_components": audit.locked_components,
        "locked_nets": audit.locked_nets,
        "findings": [
            {
                "rule_id": f.rule_id,
                "rule_group": f.rule_group,
                "severity": f.severity.value,
                "title": f.title,
                "components": f.component_designators,
                "nets": f.net_names,
                "auto_fixable": f.auto_fixable,
                "locked": f.locked,
                "blocked_reason": f.blocked_reason,
                "evidence": f.evidence,
            }
            for f in audit.findings
        ],
    }


def _compact_ops_for_llm(ops: list[EcoOperation]) -> list[dict[str, Any]]:
    return [
        {
            "op_id": o.op_id,
            "rule_id": o.rule_id,
            "action_type": o.action_type,
            "target_designator": o.target_designator,
            "target_net": o.target_net,
            "reason": o.reason,
        }
        for o in ops
    ]


def _filter_candidates_by_intent(ops: list[EcoOperation], intent: AgentIntent) -> list[EcoOperation]:
    filtered: list[EcoOperation] = []
    for op in ops:
        is_bom = op.rule_id.startswith("R5_") or op.action_type == "replace_component"
        if is_bom and not intent.allow_bom_optimization:
            continue
        if (not is_bom) and not intent.allow_electrical_fixes:
            continue
        filtered.append(op)
    return filtered


def run_agent(
    project_path: Path,
    user_prompt: str,
    provider_config: ProviderConfig,
    *,
    locked_components: list[str] | None = None,
    locked_nets: list[str] | None = None,
    headless: bool = True,
    export_screenshots: bool = True,
    report_dir: Path | None = None,
    simulate_fault: bool = False,
    dry_run_override: bool = False,
    llm_client: LlmClient | None = None,
    eda_client: EdaClient | None = None,
    precomputed_audit: AuditReport | None = None,
) -> AgentRunResult:
    """Execute the full bounded 3-stage AI Agent loop on a local .eprj3 schematic project."""
    t_start = time.perf_counter()
    llm = llm_client or LlmClient(provider_config)
    steps: list[TraceStep] = []
    total_in = 0
    total_out = 0
    reported_model = provider_config.effective_model_version

    idx_path = resolve_project_index(project_path) if precomputed_audit is None else project_path.resolve()
    proj_dir = idx_path.parent if idx_path.is_file() else idx_path
    out_dir = report_dir or (proj_dir.parent / f".schguard_agent_{proj_dir.name}")
    out_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Stage 1: Parse natural language intent & extract locked constraints
    # ------------------------------------------------------------------
    intent, resp1 = llm.complete_structured(build_intent_messages(user_prompt), AgentIntent)
    reported_model = resp1.model_reported or reported_model
    total_in += resp1.prompt_tokens
    total_out += resp1.completion_tokens

    # Union explicit CLI locks with natural-language extracted locks (never loosen locks)
    merged_lock_comps = sorted(
        {c.strip().upper() for c in (locked_components or []) if c.strip()}
        | {c.strip().upper() for c in intent.locked_components if c.strip()}
    )
    merged_lock_nets = sorted(
        {n.strip().upper() for n in (locked_nets or []) if n.strip()}
        | {n.strip().upper() for n in intent.locked_nets if n.strip()}
    )
    intent.locked_components = merged_lock_comps
    intent.locked_nets = merged_lock_nets
    if dry_run_override:
        intent.dry_run = True

    steps.append(
        TraceStep(
            stage="STAGE_1_INTENT",
            latency_ms=resp1.latency_ms,
            prompt_tokens=resp1.prompt_tokens,
            completion_tokens=resp1.completion_tokens,
            detail=intent.model_dump(),
        )
    )

    # ------------------------------------------------------------------
    # Stage 2: Deterministic EDA Inspection + LLM ECO Review & Approval
    # ------------------------------------------------------------------
    t_insp = time.perf_counter()
    if precomputed_audit is not None:
        audit_before = precomputed_audit
    else:
        eda = eda_client or EdaClient()
        with eda.session(idx_path, headless=headless) as handle:
            nl, drc, ov = eda.collect_baseline(handle)
            overlays = load_esch2_overlays(proj_dir)
            ir = build_ir_from_netlist(
                nl,
                project_name=proj_dir.name,
                schematic_name=handle.identity.schematic_name,
                page_name=handle.identity.page_name,
                esch2_overlays=overlays,
            )
            audit_before = run_audit(
                ir,
                locked_components=merged_lock_comps,
                locked_nets=merged_lock_nets,
                drc_errors=drc.error_count,
                drc_warnings=drc.warn_count,
                overlap_count=ov.overlap_count,
            )

    steps.append(
        TraceStep(
            stage="TOOL_INSPECT_SCHEMATIC",
            latency_ms=int((time.perf_counter() - t_insp) * 1000),
            detail={
                "components": audit_before.component_count,
                "nets": audit_before.net_count,
                "findings": len(audit_before.findings),
                "auto_fixable": audit_before.auto_fixable_count,
            },
        )
    )

    all_candidates = _filter_candidates_by_intent(compile_eco_plan(audit_before), intent)
    allowed_map = {op.op_id: op for op in all_candidates}

    decision, resp2 = llm.complete_structured(
        build_plan_messages(
            user_prompt,
            intent.model_dump(),
            _compact_audit_for_llm(audit_before),
            _compact_ops_for_llm(all_candidates),
        ),
        AgentEcoDecision,
    )
    reported_model = resp2.model_reported or reported_model
    total_in += resp2.prompt_tokens
    total_out += resp2.completion_tokens

    # Defense-in-depth whitelist enforcement: LLM can NEVER approve non-whitelisted/locked ops
    approved_ops: list[EcoOperation] = []
    seen_approved: set[str] = set()
    for oid in decision.approved_op_ids:
        if oid in allowed_map and oid not in seen_approved:
            seen_approved.add(oid)
            approved_ops.append(allowed_map[oid])
    decision.approved_op_ids = [o.op_id for o in approved_ops]

    steps.append(
        TraceStep(
            stage="STAGE_2_PLAN_APPROVAL",
            latency_ms=resp2.latency_ms,
            prompt_tokens=resp2.prompt_tokens,
            completion_tokens=resp2.completion_tokens,
            detail=decision.model_dump(),
        )
    )

    # ------------------------------------------------------------------
    # Stage 3: Transactional ECO Execution (with 4 Gates) + Final Summary
    # ------------------------------------------------------------------
    eco_report: EcoExecutionReport | None = None
    md_path_str = ""
    html_path_str = ""

    if not intent.dry_run and precomputed_audit is None:
        t_eco = time.perf_counter()
        eco_report = execute_eco_transaction(
            idx_path,
            operations=approved_ops,
            locked_components=merged_lock_comps,
            locked_nets=merged_lock_nets,
            headless=headless,
            export_screenshots=export_screenshots,
            report_dir=out_dir,
            simulate_fault=simulate_fault,
            client=eda_client,
        )
        md_p, html_p, _ = write_eco_reports(eco_report, out_dir)
        md_path_str = str(md_p)
        html_path_str = str(html_p)
        steps.append(
            TraceStep(
                stage="TOOL_EXECUTE_ECO",
                latency_ms=int((time.perf_counter() - t_eco) * 1000),
                detail={
                    "status": eco_report.status,
                    "applied_ops": sum(1 for o in eco_report.operations if o.status == "APPLIED"),
                    "gates_passed": all(g.passed for g in eco_report.gates),
                    "estimated_smt_fee_saved_cny": eco_report.estimated_smt_fee_saved_cny,
                    "rollback_reason": eco_report.rollback_reason,
                },
            )
        )

    eco_summary_payload: dict[str, Any]
    if eco_report is not None:
        after = eco_report.audit_after or eco_report.audit_before
        eco_summary_payload = {
            "status": eco_report.status,
            "baseline_digest": eco_report.baseline_digest[:16],
            "final_digest": eco_report.final_digest[:16],
            "critical_or_error_before": eco_report.audit_before.critical_or_error_count,
            "critical_or_error_after": after.critical_or_error_count,
            "extended_parts_before": eco_report.extended_parts_before,
            "extended_parts_after": eco_report.extended_parts_after,
            "estimated_smt_fee_saved_cny": eco_report.estimated_smt_fee_saved_cny,
            "gates": [{"gate_id": g.gate_id, "passed": g.passed, "detail": g.detail} for g in eco_report.gates],
            "operations": [
                {"op_id": o.op_id, "target": o.target, "status": o.status, "detail": o.detail}
                for o in eco_report.operations
            ],
            "rollback_reason": eco_report.rollback_reason,
        }
    else:
        eco_summary_payload = {
            "status": "DRY_RUN",
            "findings_count": len(audit_before.findings),
            "approved_candidate_count": len(approved_ops),
        }

    resp3 = llm.complete(
        build_summary_messages(user_prompt, decision.model_dump(), eco_summary_payload),
        expect_json=False,
    )
    reported_model = resp3.model_reported or reported_model
    total_in += resp3.prompt_tokens
    total_out += resp3.completion_tokens

    steps.append(
        TraceStep(
            stage="STAGE_3_SUMMARY",
            latency_ms=resp3.latency_ms,
            prompt_tokens=resp3.prompt_tokens,
            completion_tokens=resp3.completion_tokens,
            detail={"summary_chars": len(resp3.text)},
        )
    )

    result = AgentRunResult(
        vendor=provider_config.vendor,
        vendor_label=provider_config.label,
        model_requested=provider_config.model,
        model_reported=reported_model,
        project_name=proj_dir.name,
        user_prompt=user_prompt,
        intent=intent,
        decision=decision,
        audit_before=audit_before,
        eco_report=eco_report,
        final_summary=resp3.text.strip(),
        total_prompt_tokens=total_in,
        total_completion_tokens=total_out,
        total_latency_ms=int((time.perf_counter() - t_start) * 1000),
        steps=steps,
        report_markdown=md_path_str,
        report_html=html_path_str,
    )

    trace_path = out_dir / "agent_trace.json"
    result.trace_file = str(trace_path)
    trace_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return result
