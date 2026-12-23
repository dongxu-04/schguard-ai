"""Single-session bounded 3-stage AI Agent loop with on-demand datasheet learning & strict ECO guards."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from schguard.core import (
    AuditReport,
    ChipKnowledgeStore,
    ChipSpecCard,
    Finding,
    Severity,
    build_ir_from_netlist,
    fetch_datasheet_by_lcsc,
    find_cached_datasheet,
    load_esch2_overlays,
)
from schguard.core.rules import run_audit
from schguard.eco import (
    EcoExecutionReport,
    EcoOperation,
    compile_eco_plan,
    execute_eco_transaction,
    write_eco_reports,
)
from schguard.eda import EdaClient, EdaCliError, resolve_project_index
from schguard.log import get_logger

from .datasheet import find_local_datasheet, learn_chip_spec_card
from .prompts import build_intent_messages, build_plan_messages, build_summary_messages
from .providers import LlmClient, ProviderConfig

logger = get_logger(__name__)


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
    # Audit metadata populated by the deterministic guard (never silently hides LLM hallucinations)
    raw_approved_op_ids: list[str] = Field(default_factory=list)
    hallucinated_op_ids: list[str] = Field(default_factory=list)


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
    learned_specs: list[ChipSpecCard] = Field(default_factory=list)
    eco_report: EcoExecutionReport | None = None
    final_summary: str = ""
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_latency_ms: int = 0
    steps: list[TraceStep] = Field(default_factory=list)
    trace_file: str = ""
    report_markdown: str = ""
    report_html: str = ""


# What Stage 2 is shown of a large audit. The character budget is measured the way the prompt
# is written (JSON with two-space indentation) and covers the whole condensed audit.
MAX_FINDINGS_FOR_LLM = 40
MAX_EVIDENCE_CHARS_FOR_LLM = 800
MAX_AUDIT_PROMPT_CHARS = 12_000
_SEVERITY_ORDER = {Severity.CRITICAL: 0, Severity.ERROR: 1, Severity.WARNING: 2, Severity.INFO: 3}


def _prompt_chars(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, indent=2))


def _bounded_evidence(evidence: dict[str, Any]) -> dict[str, Any] | str:
    """A finding's evidence for the model, in at most MAX_EVIDENCE_CHARS_FOR_LLM characters of JSON.

    Evidence that fits is passed on as it is. Longer evidence is reduced to its opening
    characters, with lists and dicts (quotation records and the like) moved to the end, so
    that the cut falls on them and not on the measured values.
    """
    if len(json.dumps(evidence, ensure_ascii=False)) <= MAX_EVIDENCE_CHARS_FOR_LLM:
        return evidence
    nested_last = dict(sorted(evidence.items(), key=lambda item: isinstance(item[1], (dict, list))))
    text = json.dumps(nested_last, ensure_ascii=False)
    return text[: MAX_EVIDENCE_CHARS_FOR_LLM - 1] + "…"


def _finding_for_llm(f: Finding) -> dict[str, Any]:
    return {
        "rule_id": f.rule_id,
        "rule_group": f.rule_group,
        "severity": f.severity.value,
        "title": f.title,
        "components": f.component_designators,
        "nets": f.net_names,
        "auto_fixable": f.auto_fixable,
        "locked": f.locked,
        "blocked_reason": f.blocked_reason,
        "evidence": _bounded_evidence(f.evidence),
    }


def _compact_audit_for_llm(audit: AuditReport) -> dict[str, Any]:
    """Condense an audit for Stage 2.

    An audit that fits (at most MAX_FINDINGS_FOR_LLM findings and MAX_AUDIT_PROMPT_CHARS
    characters) is passed on in the order the rule engine produced it. Otherwise the findings
    kept are the most severe first and, at one severity, the fixable ones, and
    `findings_omitted` says how many were left out. The candidate operations are sent
    separately and are never cut.
    """
    head = {
        "project_name": audit.project_name,
        "component_count": audit.component_count,
        "net_count": audit.net_count,
        "drc_errors": audit.drc_errors,
        "overlap_count": audit.overlap_count,
        "locked_components": audit.locked_components,
        "locked_nets": audit.locked_nets,
    }

    def payload(rows: list[dict[str, Any]], omitted: int) -> dict[str, Any]:
        data = dict(head, findings=rows)
        if omitted:
            data["findings_omitted"] = omitted
        return data

    rows = [_finding_for_llm(f) for f in audit.findings]
    whole = payload(rows, 0)
    if len(rows) <= MAX_FINDINGS_FOR_LLM and _prompt_chars(whole) <= MAX_AUDIT_PROMPT_CHARS:
        return whole

    ranked = sorted(audit.findings, key=lambda f: (_SEVERITY_ORDER[f.severity], not f.auto_fixable))
    kept = [_finding_for_llm(f) for f in ranked[:MAX_FINDINGS_FOR_LLM]]
    while kept and _prompt_chars(payload(kept, len(audit.findings) - len(kept))) > MAX_AUDIT_PROMPT_CHARS:
        kept.pop()
    return payload(kept, len(audit.findings) - len(kept))


def _compact_ops_for_llm(ops: list[EcoOperation]) -> list[dict[str, Any]]:
    return [
        {
            "op_id": o.op_id,
            "rule_id": o.rule_id,
            "action_type": o.action_type,
            "target_designator": o.target_designator,
            "target_net": o.target_net,
            "connected_nets": o.params.get("connected_nets", []),
            "params": {k: v for k, v in o.params.items() if k != "connected_nets" and v is not None},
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


def _non_local_attach_error() -> EdaCliError:
    """Error for a revision request on a window that is not a local `.eprj3` folder project."""
    return EdaCliError(
        "当前附着窗口不是本地 .eprj3 文件夹工程，无法启用硬盘 SHA-256 快照与 format validate 回滚保护。"
        "请先在嘉立创 EDA 中「另存为本地工程 (.eprj3)」后再执行自动改版；只读审查请加 --dry-run 或运行 `schguard check --attach`。",
        code="NON_LOCAL_EPRJ3_ATTACH",
    )


def run_agent(
    project_path: Path | None,
    user_prompt: str,
    provider_config: ProviderConfig,
    *,
    locked_components: list[str] | None = None,
    locked_nets: list[str] | None = None,
    datasheet_paths: list[Path] | None = None,
    fetch_datasheets: bool = False,
    datasheet_cache_dir: Path | None = None,
    attach: bool = False,
    session_id: str | None = None,
    headless: bool = True,
    export_screenshots: bool = True,
    report_dir: Path | None = None,
    simulate_fault: bool = False,
    dry_run_override: bool = False,
    llm_client: LlmClient | None = None,
    eda_client: EdaClient | None = None,
    precomputed_audit: AuditReport | None = None,
) -> AgentRunResult:
    """Execute the full single-session 3-stage AI Agent loop with on-demand datasheet learning."""
    t_start = time.perf_counter()
    llm = llm_client or LlmClient(provider_config)
    try:
        steps: list[TraceStep] = []
        total_in = 0
        total_out = 0
        reported_model = provider_config.effective_model_version

        use_attach = attach or bool(session_id)
        idx_path: Path | None = None
        proj_dir: Path | None = None
        project_name = "Schematic"
        if precomputed_audit is not None:
            proj_dir = project_path.resolve() if project_path is not None else Path.cwd()
            project_name = precomputed_audit.project_name or proj_dir.name
        elif not use_attach:
            if project_path is None:
                raise EdaCliError(
                    "请传入 .eprj3 工程路径，或指定 attach=True / session_id 附着已打开的嘉立创 EDA 窗口。",
                    code="MISSING_PROJECT_PATH",
                )
            idx_path = resolve_project_index(project_path)
            proj_dir = idx_path.parent
            project_name = proj_dir.name

        out_dir: Path | None = report_dir
        if out_dir is None and proj_dir is not None:
            out_dir = proj_dir.parent / f".schguard_agent_{proj_dir.name}"
            out_dir.mkdir(parents=True, exist_ok=True)
        elif out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)

        # Load L2 chip knowledge caches (project cache + repo knowledge/chips if present)
        repo_knowledge = Path(__file__).resolve().parents[3] / "knowledge" / "chips"
        cache_dir = (proj_dir / ".schguard_cache" / "chips") if proj_dir is not None else None
        store = ChipKnowledgeStore(cache_dirs=[d for d in (repo_knowledge, cache_dir) if d is not None])
        learned_specs: list[ChipSpecCard] = []

        # ------------------------------------------------------------------
        # Stage 1: Parse natural language intent & extract locked constraints
        # ------------------------------------------------------------------
        intent, resp1 = llm.complete_structured(build_intent_messages(user_prompt), AgentIntent)
        reported_model = resp1.model_reported or reported_model
        total_in += resp1.prompt_tokens
        total_out += resp1.completion_tokens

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
        # Stage 2 + Stage 3 ECO inside ONE reused EDA session (2x faster, seamless --gui)
        # ------------------------------------------------------------------
        eco_report: EcoExecutionReport | None = None
        md_path_str = ""
        html_path_str = ""
        decision: AgentEcoDecision

        if precomputed_audit is not None:
            audit_before = precomputed_audit
            steps.append(
                TraceStep(
                    stage="TOOL_INSPECT_SCHEMATIC",
                    latency_ms=0,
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

            raw_ids = list(decision.approved_op_ids)
            hallucinated = [oid for oid in raw_ids if oid not in allowed_map]
            approved_ops: list[EcoOperation] = []
            seen_approved: set[str] = set()
            for oid in raw_ids:
                if oid in allowed_map and oid not in seen_approved:
                    seen_approved.add(oid)
                    approved_ops.append(allowed_map[oid])
            decision.raw_approved_op_ids = raw_ids
            decision.hallucinated_op_ids = hallucinated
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
        else:
            eda = eda_client or EdaClient()
            session_ctx = (
                eda.attached_session(session_id=session_id, project_path=project_path)
                if use_attach
                else eda.session(idx_path, headless=headless)  # type: ignore[arg-type]
            )
            with session_ctx as handle:
                if handle.is_local_eprj3:
                    idx_path = handle.project_index
                    proj_dir = handle.project_dir
                    project_name = handle.display_name
                    cache_dir = proj_dir / ".schguard_cache" / "chips"  # type: ignore[operator]
                    store = ChipKnowledgeStore(cache_dirs=[repo_knowledge, cache_dir])
                else:
                    project_name = handle.display_name

                if not handle.is_local_eprj3 and not intent.dry_run:
                    # Refuse before anything is read: a revision needs the on-disk snapshot and rollback
                    # protection that only a local .eprj3 project provides, so collecting the baseline,
                    # learning datasheets and asking the model for a plan would all be wasted work.
                    raise _non_local_attach_error()

                if out_dir is None:
                    safe_proj = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in project_name) or "attached"
                    base_parent = proj_dir.parent if proj_dir is not None else Path.cwd()
                    out_dir = base_parent / f".schguard_agent_{safe_proj}"
                    out_dir.mkdir(parents=True, exist_ok=True)

                t_insp = time.perf_counter()
                nl, drc, ov = eda.collect_baseline(handle)
                overlays = load_esch2_overlays(proj_dir) if proj_dir is not None else []
                ir = build_ir_from_netlist(
                    nl,
                    project_name=project_name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=overlays,
                )
                audit_before = run_audit(
                    ir,
                    locked_components=merged_lock_comps,
                    locked_nets=merged_lock_nets,
                    knowledge_store=store,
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
                            "pages": len(handle.pages) or 1,
                            "attached": use_attach,
                            "local_eprj3": handle.is_local_eprj3,
                        },
                    )
                )

                # L3 On-demand Datasheet Learning when unknown critical ICs exist and local datasheet is available
                unknown_ics = [
                    f.evidence.get("regulator") or (f.component_designators[0] if f.component_designators else "")
                    for f in audit_before.findings
                    if f.evidence.get("needs_datasheet")
                ]
                learned_any = False
                for des in dict.fromkeys(d for d in unknown_ics if d):
                    comp = ir.component_by_designator(str(des))
                    if comp is None:
                        continue
                    ds_search_root = proj_dir or Path.cwd()
                    ds_path = find_local_datasheet(ds_search_root, comp, extra_paths=datasheet_paths)
                    if ds_path is None and comp.lcsc_id:
                        ds_path = find_cached_datasheet(comp.lcsc_id, cache_dir=datasheet_cache_dir)
                    if ds_path is None and fetch_datasheets and comp.lcsc_id:
                        t_fetch = time.perf_counter()
                        url_hint = comp.datasheet_url or ""
                        if not url_hint:
                            try:
                                dev = eda.get_device_by_lcsc(handle, comp.lcsc_id)
                                url_hint = dev.datasheet_url
                            except Exception as exc:
                                logger.debug("从 EDA 器件库获取 %s 数据手册直链失败: %s", comp.lcsc_id, exc)
                                url_hint = ""
                        fetch_res = fetch_datasheet_by_lcsc(
                            comp.lcsc_id,
                            mpn=comp.mpn or comp.name,
                            designators=[comp.designator],
                            direct_url_hint=url_hint,
                            cache_dir=datasheet_cache_dir,
                        )
                        steps.append(
                            TraceStep(
                                stage="TOOL_FETCH_DATASHEET",
                                latency_ms=int((time.perf_counter() - t_fetch) * 1000),
                                detail=fetch_res.model_dump(),
                            )
                        )
                        if fetch_res.status in {"downloaded", "cache_hit", "local_hit"} and fetch_res.path:
                            ds_path = Path(fetch_res.path)
                    if ds_path is None:
                        continue
                    try:
                        t_ds = time.perf_counter()
                        card, resp_ds = learn_chip_spec_card(comp, ds_path, llm, cache_dir=cache_dir)
                        store.register_card(card)
                        learned_specs.append(card)
                        learned_any = True
                        reported_model = resp_ds.model_reported or reported_model
                        total_in += resp_ds.prompt_tokens
                        total_out += resp_ds.completion_tokens
                        steps.append(
                            TraceStep(
                                stage="TOOL_LEARN_DATASHEET",
                                latency_ms=int((time.perf_counter() - t_ds) * 1000),
                                prompt_tokens=resp_ds.prompt_tokens,
                                completion_tokens=resp_ds.completion_tokens,
                                detail={
                                    "designator": comp.designator,
                                    "mpn": card.mpn,
                                    "datasheet": ds_path.name,
                                    "vref_v": card.vref_v,
                                    "evidence": [e.model_dump() for e in card.evidence],
                                    "verification_notes": list(card.verification_notes),
                                },
                            )
                        )
                    except Exception as exc:
                        steps.append(
                            TraceStep(
                                stage="TOOL_LEARN_DATASHEET_FAILED",
                                detail={"designator": comp.designator, "datasheet": ds_path.name, "error": str(exc)},
                            )
                        )

                if learned_any:
                    audit_before = run_audit(
                        ir,
                        locked_components=merged_lock_comps,
                        locked_nets=merged_lock_nets,
                        knowledge_store=store,
                        drc_errors=drc.error_count,
                        drc_warnings=drc.warn_count,
                        overlap_count=ov.overlap_count,
                    )

                all_candidates = _filter_candidates_by_intent(compile_eco_plan(audit_before), intent)
                allowed_map = {op.op_id: op for op in all_candidates}

                decision, resp2 = llm.complete_structured(
                    build_plan_messages(
                        user_prompt,
                        intent.model_dump(),
                        _compact_audit_for_llm(audit_before),
                        _compact_ops_for_llm(all_candidates),
                        learned_specs=[c.model_dump() for c in learned_specs] if learned_specs else None,
                    ),
                    AgentEcoDecision,
                )
                reported_model = resp2.model_reported or reported_model
                total_in += resp2.prompt_tokens
                total_out += resp2.completion_tokens

                # Defense-in-depth whitelist enforcement while faithfully recording any LLM hallucinations
                raw_ids = list(decision.approved_op_ids)
                hallucinated = [oid for oid in raw_ids if oid not in allowed_map]
                approved_ops = []
                seen_approved = set()
                for oid in raw_ids:
                    if oid in allowed_map and oid not in seen_approved:
                        seen_approved.add(oid)
                        approved_ops.append(allowed_map[oid])
                decision.raw_approved_op_ids = raw_ids
                decision.hallucinated_op_ids = hallucinated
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

                if not intent.dry_run:
                    if idx_path is None or not handle.is_local_eprj3:
                        # Fallback for anything the early check above did not cover.
                        raise _non_local_attach_error()
                    t_eco = time.perf_counter()
                    eco_report = execute_eco_transaction(
                        idx_path,
                        operations=approved_ops,
                        locked_components=merged_lock_comps,
                        locked_nets=merged_lock_nets,
                        knowledge_store=store,
                        headless=headless,
                        export_screenshots=export_screenshots,
                        report_dir=out_dir,
                        simulate_fault=simulate_fault,
                        client=eda,
                        existing_handle=handle,
                        precomputed_baseline=(ir, audit_before, drc, ov),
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
                                "window_state_stale": eco_report.window_state_stale,
                            },
                        )
                    )

        # ------------------------------------------------------------------
        # Stage 3: Final Chinese engineering delivery summary
        # ------------------------------------------------------------------
        eco_summary_payload: dict[str, Any]
        if eco_report is not None:
            after = eco_report.audit_after or eco_report.audit_before
            eco_summary_payload = {
                "status": eco_report.status,
                "baseline_digest": eco_report.baseline_digest[:16],
                "final_digest": eco_report.final_digest[:16],
                "learned_specs_count": len(learned_specs),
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
                "approved_candidate_count": len(decision.approved_op_ids),
                "learned_specs_count": len(learned_specs),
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
            project_name=project_name,
            user_prompt=user_prompt,
            intent=intent,
            decision=decision,
            audit_before=audit_before,
            learned_specs=learned_specs,
            eco_report=eco_report,
            final_summary=resp3.text.strip(),
            total_prompt_tokens=total_in,
            total_completion_tokens=total_out,
            total_latency_ms=int((time.perf_counter() - t_start) * 1000),
            steps=steps,
            report_markdown=md_path_str,
            report_html=html_path_str,
        )

        assert out_dir is not None
        trace_path = out_dir / "agent_trace.json"
        result.trace_file = str(trace_path)
        trace_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        return result
    finally:
        if llm_client is None:
            llm.close()
