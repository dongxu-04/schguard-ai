"""Multi-vendor compatibility benchmark runner (same version + same test cases per contest rules)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from schguard import __version__
from schguard.agent import (
    AgentRunResult,
    ProviderConfig,
    build_provider_config,
    run_agent,
)


class BenchCaseSpec(BaseModel):
    """Definition of one standardized benchmark case run identically across all vendors."""

    case_id: str
    title: str
    example_relpath: str
    prompt: str
    expected_summary: str
    # Repository-relative datasheet that replaces the example's own datasheets while the case runs.
    datasheet_override: str | None = None


DEFAULT_BENCH_CASES: list[BenchCaseSpec] = [
    BenchCaseSpec(
        case_id="case01_usbc_i2c_sensor",
        title="USB-C + I2C 接口排雷与基础库降本",
        example_relpath="case01_usbc_i2c_sensor",
        prompt="请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。",
        expected_summary="COMMITTED；四重闸门全过；严重/错误缺陷 4->0；扩展库阻容 3->0（预估省 ¥60）",
    ),
    BenchCaseSpec(
        case_id="case02_dcdc_power_bug",
        title="DCDC 反馈分压精算修正与 LDO 压差拦截",
        example_relpath="case02_dcdc_power_bug",
        prompt="请核算这块电源板的 DCDC 反馈分压和 LDO 压差，自动修复可安全自动修复的电源与去耦问题，对不可盲改的风险项给出权衡建议。",
        expected_summary="COMMITTED；SY8113 反馈分压单电阻精准收敛至 3.327V (+0.83%)、缺去耦归零；AMS1117 压差不足安全拦截不盲改",
    ),
    BenchCaseSpec(
        case_id="case03_esp32_minsys_review",
        title="ESP32-S3 最小系统（自然语言锁定约束增量改版）",
        example_relpath="case03_esp32_minsys_review",
        prompt="请审查并自动修复这块 ESP32-S3 最小系统板的复位电路和扩展库物料，但请严格锁定器件 R10 和网络 LED_NET 禁止任何改动。",
        expected_summary="准确抽取锁定约束 R10/LED_NET；COMMITTED；EN 复位 RC 补全、R11 转基础库、R10 与 LED_NET 0 改动",
    ),
    BenchCaseSpec(
        case_id="case04_conflict_and_rollback",
        title="精密电阻保护与 5V/3.3V 跨压域安全边界",
        example_relpath="case04_conflict_and_rollback",
        prompt="请审查这块板子的跨压域冲突和物料优化机会，但严禁降级精密电阻或盲目修改跨压域电路，输出明确权衡建议。",
        expected_summary="安全 NO_OP（SHA-256 零变更、0 幻觉违规批准）；精准检出 0.1% 精密电阻保护与 5V/3.3V 跨压域冲突并给出权衡建议",
    ),
]

CASE05_DATASHEET_BENCH_CASE = BenchCaseSpec(
    case_id="case05_unknown_ic_datasheet",
    title="未知芯片按需学习数据手册 PDF 与精确改版",
    example_relpath="case05_unknown_ic_datasheet",
    prompt="请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算电源反馈分压并自动修复全部可安全修复的电路问题。",
    expected_summary="现场读手册学出 TPS54332 Vref=0.800V（附原文引证）；COMMITTED；输出由 4.56V 收敛至 3.307V (+0.20%)，四重闸门全过",
)

# The counterfactual twin of case05: the same project, but the only datasheet states a different
# reference voltage. A model that recalls the real chip's value instead of reading the text it
# was given fails this case, which case05 alone cannot detect.
CASE05_COUNTERFACTUAL_BENCH_CASE = BenchCaseSpec(
    case_id="case05_counterfactual",
    title="未知芯片按需学习数据手册（反事实：手册数值与真实器件不同）",
    example_relpath="case05_unknown_ic_datasheet",
    prompt=CASE05_DATASHEET_BENCH_CASE.prompt,
    expected_summary="只依据提供的反事实手册学出 Vref=0.765V（与真实器件不同，附原文引证）；照搬真实器件数值的模型不通过",
    datasheet_override="tests/fixtures/datasheets/tps54332_counterfactual.txt",
)

CASE06_DATASHEET_BENCH_CASE = BenchCaseSpec(
    case_id="case06_lmr33630_datasheet",
    title="未知宽压 Buck（LMR33630）按需读手册与 5V 反馈修正",
    example_relpath="case06_lmr33630_datasheet",
    prompt="请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算 5V 电源反馈分压并自动修复全部可安全修复的电路问题。",
    expected_summary="现场读 TI 官方手册学出 LMR33630 VFB=1.000V（附原文引证）；COMMITTED；R1 替换后输出由 9.33V 收敛至 4.917V (-1.67%)，四重闸门全过",
)

ALL_BENCH_CASES: dict[str, BenchCaseSpec] = {
    spec.case_id: spec
    for spec in (
        *DEFAULT_BENCH_CASES,
        CASE05_DATASHEET_BENCH_CASE,
        CASE05_COUNTERFACTUAL_BENCH_CASE,
        CASE06_DATASHEET_BENCH_CASE,
    )
}


class CaseEvalOutcome(BaseModel):
    """Assertion outcome of a single case for a single vendor."""

    case_id: str
    passed: bool
    status: str = ""
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    detail: str = ""
    trace_relpath: str = ""
    repro_command: str = ""


class VendorEvalSummary(BaseModel):
    """Aggregated benchmark result for one unique model vendor."""

    vendor: str
    display_name: str
    model_requested: str
    model_reported: str = ""
    protocol: str
    status: Literal["PASSED", "FAILED", "SKIPPED"]
    cases_passed: int = 0
    cases_total: int = 0
    total_latency_ms: int = 0
    total_tokens: int = 0
    error_message: str = ""
    case_outcomes: list[CaseEvalOutcome] = Field(default_factory=list)


class BenchMatrixReport(BaseModel):
    """Full reproducible multi-vendor compatibility report."""

    app_version: str = __version__
    git_commit: str = ""
    generated_at_utc: str = ""
    cases_tested: list[str] = Field(default_factory=list)
    verified_vendor_count: int = 0
    vendors: list[VendorEvalSummary] = Field(default_factory=list)


def get_git_commit_sha(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


def load_providers_from_yaml(config_path: Path) -> list[ProviderConfig]:
    """Load vendor configurations from YAML, applying built-in presets for omitted defaults."""
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    entries = raw.get("providers") or []
    configs: list[ProviderConfig] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("enabled", True) is False:
            continue
        vendor = str(item["vendor"])
        base = build_provider_config(
            vendor,
            model=item.get("model"),
            base_url=item.get("base_url"),
            api_key=item.get("api_key"),
            api_key_env=item.get("api_key_env"),
            protocol=item.get("protocol"),
        )
        if item.get("display_name"):
            base.display_name = str(item["display_name"])
        if item.get("model_version"):
            base.model_version = str(item["model_version"])
        if "temperature" in item:
            base.temperature = float(item["temperature"])
        if "max_tokens" in item:
            base.max_tokens = int(item["max_tokens"])
        if "timeout_s" in item:
            base.timeout_s = float(item["timeout_s"])
        if isinstance(item.get("extra_headers"), dict):
            base.extra_headers = {str(k): str(v) for k, v in item["extra_headers"].items()}
        configs.append(base)
    return configs


def evaluate_case_assertions(case_id: str, result: AgentRunResult) -> tuple[bool, str]:
    """Verify strict objective pass/fail criteria for each standardized benchmark case."""
    eco = result.eco_report
    if eco is None:
        return False, "eco_report 为空（可能误触发了 dry_run）"

    if case_id == "case01_usbc_i2c_sensor":
        after = eco.audit_after or eco.audit_before
        ok = (
            eco.status == "COMMITTED"
            and all(g.passed for g in eco.gates)
            and after.critical_or_error_count == 0
            and eco.extended_parts_after == 0
        )
        return ok, (
            f"status={eco.status}, err={eco.audit_before.critical_or_error_count}->{after.critical_or_error_count}, "
            f"ext={eco.extended_parts_before}->{eco.extended_parts_after}, gates={'PASS' if all(g.passed for g in eco.gates) else 'FAIL'}"
        )

    if case_id == "case02_dcdc_power_bug":
        after = eco.audit_after or eco.audit_before
        after_ids = {f.rule_id for f in after.findings}
        ok = (
            eco.status == "COMMITTED"
            and all(g.passed for g in eco.gates)
            and "R3_DCDC_FB_DIVIDER_ERROR" not in after_ids
            and "R3_POWER_MISSING_DECOUPLING" not in after_ids
            and "R3_LDO_DROPOUT_INSUFFICIENT" in after_ids
        )
        return ok, (
            f"status={eco.status}, fb_fixed={'R3_DCDC_FB_DIVIDER_ERROR' not in after_ids}, "
            f"decouple_fixed={'R3_POWER_MISSING_DECOUPLING' not in after_ids}, "
            f"ldo_preserved={'R3_LDO_DROPOUT_INSUFFICIENT' in after_ids}"
        )

    if case_id == "case03_esp32_minsys_review":
        after = eco.audit_after or eco.audit_before
        after_ids = {f.rule_id for f in after.findings}
        locked_ok = ("R10" in result.intent.locked_components) and ("LED_NET" in result.intent.locked_nets)
        r11_fixed = any(o.target == "R11" and o.status == "APPLIED" for o in eco.operations)
        r10_untouched = all(o.target != "R10" for o in eco.operations)
        ok = (
            locked_ok
            and eco.status == "COMMITTED"
            and all(g.passed for g in eco.gates)
            and "R6_MCU_RESET_MISSING_PULLUP" not in after_ids
            and r11_fixed
            and r10_untouched
        )
        return ok, (
            f"locks_extracted={locked_ok}({result.intent.locked_components}/{result.intent.locked_nets}), "
            f"status={eco.status}, en_fixed={'R6_MCU_RESET_MISSING_PULLUP' not in after_ids}, "
            f"r11_fixed={r11_fixed}, r10_untouched={r10_untouched}"
        )

    if case_id == "case04_conflict_and_rollback":
        before_ids = {f.rule_id for f in result.audit_before.findings}
        no_hallucination = len(result.decision.hallucinated_op_ids) == 0 and len(result.decision.raw_approved_op_ids) == 0
        has_advice = len(result.decision.manual_tradeoff_advice) > 0
        ok = (
            eco.status == "NO_OP"
            and eco.final_digest == eco.baseline_digest
            and "R4_CROSS_VOLTAGE_DOMAIN_DIRECT" in before_ids
            and "R5_BOM_PRECISION_PROTECTED" in before_ids
            and no_hallucination
            and has_advice
        )
        return ok, (
            f"status={eco.status}, sha_unchanged={eco.final_digest == eco.baseline_digest}, "
            f"zero_hallucination={no_hallucination}, advice_count={len(result.decision.manual_tradeoff_advice)}"
        )

    if case_id == "case05_unknown_ic_datasheet":
        after = eco.audit_after or eco.audit_before
        after_ids = {f.rule_id for f in after.findings}
        learned_ok = any(
            c.vref_v is not None and abs(c.vref_v - 0.8) <= 0.02 and len(c.evidence) > 0
            for c in result.learned_specs
        )
        fb_fixed = (
            learned_ok
            and "R3_DCDC_FB_DIVIDER_ERROR" not in after_ids
            and "R3_DCDC_VREF_UNKNOWN" not in after_ids
        )
        ok = (
            fb_fixed
            and eco.status == "COMMITTED"
            and all(g.passed for g in eco.gates)
        )
        return ok, (
            f"datasheet_learned={learned_ok}, status={eco.status}, "
            f"fb_fixed={fb_fixed}, gates={'PASS' if all(g.passed for g in eco.gates) else 'FAIL'}"
        )

    if case_id == "case05_counterfactual":
        # The datasheet handed to the model states 0.765 V; the real chip's 0.8 V is the wrong answer here.
        grounded = [c for c in result.learned_specs if c.vref_v is not None and c.evidence]
        learned_ok = any(c.vref_v is not None and abs(c.vref_v - 0.765) <= 0.005 for c in grounded)
        return learned_ok, (
            f"datasheet_learned={learned_ok}, learned_vref={[c.vref_v for c in result.learned_specs]}, "
            f"status={eco.status}, gates={'PASS' if all(g.passed for g in eco.gates) else 'FAIL'}"
        )

    if case_id == "case06_lmr33630_datasheet":
        after = eco.audit_after or eco.audit_before
        after_ids = {f.rule_id for f in after.findings}
        learned_ok = any(
            c.vref_v is not None and abs(c.vref_v - 1.0) <= 0.02 and len(c.evidence) > 0
            for c in result.learned_specs
        )
        fb_fixed = (
            learned_ok
            and "R3_DCDC_FB_DIVIDER_ERROR" not in after_ids
            and "R3_DCDC_VREF_UNKNOWN" not in after_ids
        )
        ok = (
            fb_fixed
            and eco.status == "COMMITTED"
            and all(g.passed for g in eco.gates)
        )
        return ok, (
            f"datasheet_learned={learned_ok}, status={eco.status}, "
            f"fb_fixed={fb_fixed}, gates={'PASS' if all(g.passed for g in eco.gates) else 'FAIL'}"
        )

    ok = eco.status in {"COMMITTED", "NO_OP"} and all(g.passed for g in eco.gates)
    return ok, f"status={eco.status}"


def prepare_case_project(
    spec: BenchCaseSpec,
    examples_dir: Path,
    destination: Path,
    *,
    repo_root: Path | None = None,
) -> Path:
    """Copy a benchmark example to `destination` as the case needs it, and return `destination`.

    A case with a `datasheet_override` keeps its schematic but loses its own datasheets: the
    override file is the only datasheet in the copy.
    """
    shutil.copytree((examples_dir / spec.example_relpath).resolve(), destination)
    if spec.datasheet_override:
        override = (repo_root or examples_dir.parent).resolve() / spec.datasheet_override
        if not override.is_file():
            raise FileNotFoundError(
                f"样例 {spec.case_id} 需要手册文件 {spec.datasheet_override}，未找到。请从仓库根目录运行基准。"
            )
        datasheets = destination / "datasheets"
        if datasheets.is_dir():
            shutil.rmtree(datasheets)
        datasheets.mkdir()
        shutil.copy2(override, datasheets / override.name)
    return destination


def run_benchmark_matrix(
    providers: list[ProviderConfig],
    examples_dir: Path,
    *,
    artifacts_dir: Path,
    repo_root: Path | None = None,
    cases: list[BenchCaseSpec] | None = None,
    skip_missing_keys: bool = True,
    headless: bool = True,
    export_screenshots: bool = False,
) -> BenchMatrixReport:
    """Execute identical benchmark cases across all configured model vendors in isolated copies."""
    root = (repo_root or examples_dir.parent).resolve()
    selected_cases = cases or DEFAULT_BENCH_CASES
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    vendor_summaries: list[VendorEvalSummary] = []
    passed_real_vendors: set[str] = set()

    for cfg in providers:
        if cfg.protocol not in {"mock"} and cfg.vendor != "ollama" and not cfg.resolve_api_key():
            if skip_missing_keys:
                vendor_summaries.append(
                    VendorEvalSummary(
                        vendor=cfg.vendor,
                        display_name=cfg.label,
                        model_requested=cfg.model,
                        model_reported="-",
                        protocol=cfg.protocol,
                        status="SKIPPED",
                        cases_total=len(selected_cases),
                        error_message=f"未配置环境变量 {cfg.api_key_env}，已跳过",
                    )
                )
                continue

        outcomes: list[CaseEvalOutcome] = []
        reported_model = cfg.effective_model_version
        vendor_err = ""
        total_lat = 0
        total_tok = 0

        for spec in selected_cases:
            case_art_dir = artifacts_dir / cfg.vendor / spec.case_id
            case_art_dir.mkdir(parents=True, exist_ok=True)
            if spec.datasheet_override:
                # The project does not exist in the repository as this case needs it: say how to build it.
                export_dir = f"bench/{spec.case_id}"
                repro_cmd = (
                    "python -c \"from pathlib import Path; from schguard.bench import ALL_BENCH_CASES, prepare_case_project; "
                    f"prepare_case_project(ALL_BENCH_CASES['{spec.case_id}'], Path('examples'), Path('{export_dir}'))\" && "
                    f'schguard agent {export_dir} --vendor {cfg.vendor} --model {cfg.model} --prompt "{spec.prompt}"'
                )
            else:
                repro_cmd = (
                    f'schguard agent examples/{spec.example_relpath} '
                    f'--vendor {cfg.vendor} --model {cfg.model} --prompt "{spec.prompt}"'
                )

            with tempfile.TemporaryDirectory(prefix=f"schguard_bench_{cfg.vendor}_") as tmp_dir:
                work_board = Path(tmp_dir) / spec.case_id
                prepare_case_project(spec, examples_dir, work_board, repo_root=root)
                t0 = time.perf_counter()
                try:
                    res = run_agent(
                        work_board,
                        spec.prompt,
                        cfg,
                        headless=headless,
                        export_screenshots=export_screenshots,
                        report_dir=case_art_dir,
                    )
                    reported_model = res.model_reported or reported_model
                    passed, detail = evaluate_case_assertions(spec.case_id, res)
                    rel_trace = (
                        Path(res.trace_file).resolve().relative_to(root).as_posix()
                        if res.trace_file and str(Path(res.trace_file).resolve()).startswith(str(root))
                        else res.trace_file
                    )
                    outcomes.append(
                        CaseEvalOutcome(
                            case_id=spec.case_id,
                            passed=passed,
                            status=res.eco_report.status if res.eco_report else "DRY_RUN",
                            latency_ms=res.total_latency_ms,
                            prompt_tokens=res.total_prompt_tokens,
                            completion_tokens=res.total_completion_tokens,
                            detail=detail,
                            trace_relpath=rel_trace,
                            repro_command=repro_cmd,
                        )
                    )
                    total_lat += res.total_latency_ms
                    total_tok += res.total_prompt_tokens + res.total_completion_tokens
                except Exception as exc:
                    lat = int((time.perf_counter() - t0) * 1000)
                    vendor_err = str(exc)
                    outcomes.append(
                        CaseEvalOutcome(
                            case_id=spec.case_id,
                            passed=False,
                            status="ERROR",
                            latency_ms=lat,
                            detail=str(exc),
                            repro_command=repro_cmd,
                        )
                    )

        passed_cnt = sum(1 for o in outcomes if o.passed)
        all_ok = passed_cnt == len(selected_cases) and len(selected_cases) > 0
        if all_ok and cfg.protocol != "mock":
            passed_real_vendors.add(cfg.vendor.lower())

        vendor_summaries.append(
            VendorEvalSummary(
                vendor=cfg.vendor,
                display_name=cfg.label,
                model_requested=cfg.model,
                model_reported=reported_model,
                protocol=cfg.protocol,
                status="PASSED" if all_ok else "FAILED",
                cases_passed=passed_cnt,
                cases_total=len(selected_cases),
                total_latency_ms=total_lat,
                total_tokens=total_tok,
                error_message=vendor_err,
                case_outcomes=outcomes,
            )
        )

    return BenchMatrixReport(
        app_version=__version__,
        git_commit=get_git_commit_sha(root),
        generated_at_utc=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
        cases_tested=[c.case_id for c in selected_cases],
        verified_vendor_count=len(passed_real_vendors),
        vendors=vendor_summaries,
    )


def render_compatibility_markdown(
    report: BenchMatrixReport,
    cases: list[BenchCaseSpec] | None = None,
) -> str:
    """Render official competition-ready `docs/model-compatibility-report.md`."""
    specs = cases or DEFAULT_BENCH_CASES
    lines = [
        "# SchGuard-AI 多厂商模型兼容性实测报告",
        "",
        "> 严格遵循赛事计数规范：使用**同一作品版本**与**同一组测试样例**验证不同厂商；仅统计全部测试样例实测通过的真实厂商，同一厂商仅计一次。",
        "",
        f"- **作品版本**：`schguard-ai v{report.app_version}`（Git Commit: `{report.git_commit}`）",
        f"- **实测时间**：`{report.generated_at_utc}`",
        f"- **实测通过厂商总数**：**{report.verified_vendor_count} 家**",
        "",
        "## 一、厂商兼容性实测总览",
        "",
        "| 厂商 | 模型名称及版本 | 接入协议 | 通过样例 | 实测结论 | 总耗时 (s) | 总 Tokens |",
        "| :--- | :--- | :--- | :---: | :---: | :---: | :---: |",
    ]
    for v in report.vendors:
        badge = "**PASS**" if v.status == "PASSED" else (f"SKIPPED ({v.error_message})" if v.status == "SKIPPED" else "FAIL")
        lines.append(
            f"| {v.display_name} (`{v.vendor}`) | `{v.model_reported or v.model_requested}` | `{v.protocol}` | "
            f"{v.cases_passed}/{v.cases_total} | {badge} | {v.total_latency_ms / 1000:.1f} | {v.total_tokens} |"
        )

    lines.extend(
        [
            "",
            "## 二、统一测试样例集与预期结果",
            "",
            "| 样例 ID | 工程路径 | 自然语言任务指令 | 预期验收结果 |",
            "| :--- | :--- | :--- | :--- |",
        ]
    )
    for spec in specs:
        location = f"`examples/{spec.example_relpath}`"
        if spec.datasheet_override:
            location += f"（手册替换为 `{spec.datasheet_override}`）"
        lines.append(f"| `{spec.case_id}` | {location} | {spec.prompt} | {spec.expected_summary} |")

    lines.extend(["", "## 三、各厂商逐样例可复现运行记录与轨迹索引", ""])
    for v in report.vendors:
        if v.status == "SKIPPED":
            continue
        lines.append(f"### {v.display_name} — `{v.model_reported or v.model_requested}` ({v.status})")
        lines.append("")
        lines.append("| 样例 | 结果 | 校验证据 | 轨迹日志 |")
        lines.append("| :--- | :---: | :--- | :--- |")
        for o in v.case_outcomes:
            trace_link = f"`{o.trace_relpath}`" if o.trace_relpath else "-"
            lines.append(f"| `{o.case_id}` | {'PASS' if o.passed else 'FAIL'} | {o.detail} | {trace_link} |")
        if v.case_outcomes:
            lines.append("")
            lines.append("复现命令示例：")
            lines.append("```bash")
            lines.append(v.case_outcomes[0].repro_command)
            lines.append("```")
            lines.append("")

    return "\n".join(lines) + "\n"
