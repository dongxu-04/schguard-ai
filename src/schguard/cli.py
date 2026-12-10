"""SchGuard-AI command-line entrypoint."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from schguard import __version__
from schguard.agent import (
    PROVIDER_PRESETS,
    LlmClient,
    build_provider_config,
    learn_chip_spec_card,
    run_agent,
)
from schguard.bench import (
    CASE05_DATASHEET_BENCH_CASE,
    DEFAULT_BENCH_CASES,
    load_providers_from_yaml,
    render_compatibility_markdown,
    run_benchmark_matrix,
)
from schguard.core import (
    AuditReport,
    ChipKnowledgeStore,
    ComponentIR,
    Severity,
    build_ir_from_eprj3_offline,
    build_ir_from_netlist,
    load_esch2_overlays,
)
from schguard.core.rules import ALL_RULE_GROUPS, run_audit
from schguard.eco import (
    EcoExecutionReport,
    compile_eco_plan,
    execute_eco_transaction,
    write_eco_reports,
)
from schguard.eda import EdaCliError, EdaClient, check_path_safety, detect_eda_cli, resolve_project_index


def _load_dotenv_if_present() -> None:
    """Lightweight .env loader (zero extra deps) so local API keys work out of the box."""
    for env_path in (Path.cwd() / ".env", Path(__file__).resolve().parents[2] / ".env"):
        if not env_path.is_file():
            continue
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val:
                os.environ.setdefault(key, val)


def _prepare_target_project(project_path: Path, output_dir: Path | None) -> Path:
    """Resolve source .eprj3 project, optionally cloning into output_dir to avoid in-place mutation."""
    idx = resolve_project_index(project_path)
    if output_dir is None:
        return idx
    dst = output_dir.resolve()
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(idx.parent, dst)
    return resolve_project_index(dst)


def _build_knowledge_store(project_dir: Path | None = None) -> ChipKnowledgeStore:
    dirs: list[Path] = []
    repo_kb = Path(__file__).resolve().parents[2] / "knowledge" / "chips"
    if repo_kb.is_dir():
        dirs.append(repo_kb)
    if project_dir is not None:
        proj_cache = project_dir / ".schguard_cache" / "chips"
        if proj_cache.is_dir():
            dirs.append(proj_cache)
    return ChipKnowledgeStore(cache_dirs=dirs)


app = typer.Typer(
    name="schguard",
    help="SchGuard-AI: 嘉立创 EDA (.eprj3) 原理图深度体检、数据手册学习与可回滚自动改版 AI Agent",
    no_args_is_help=True,
)
console = Console()

_SEVERITY_STYLE = {
    Severity.CRITICAL: "[bold red]CRITICAL[/bold red]",
    Severity.ERROR: "[red]ERROR[/red]",
    Severity.WARNING: "[yellow]WARNING[/yellow]",
    Severity.INFO: "[cyan]INFO[/cyan]",
}


@app.command()
def version() -> None:
    """显示当前版本信息。"""
    console.print(f"schguard-ai {__version__}")


@app.command()
def doctor(
    cli_path: str | None = typer.Option(None, "--cli", help="显式指定 lceda-pro / easyeda-pro 路径"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """探测本地嘉立创 EDA 专业版 CLI 版本、运行模式与可用性。"""
    info = detect_eda_cli(explicit_path=cli_path)
    if as_json:
        typer.echo(info.model_dump_json(indent=2))
        raise typer.Exit(0 if info.ok else 1)

    table = Table(title="SchGuard-AI · JLCEDA Pro 环境自检")
    table.add_column("项目", style="cyan")
    table.add_column("状态 / 值", style="white")
    table.add_row("检测结果", "[green]就绪[/green]" if info.ok else "[red]未就绪[/red]")
    table.add_row("发行版", f"{info.edition} ({info.command})")
    table.add_row("可执行路径", info.executable or "-")
    table.add_row("客户端版本", f"{info.version or '-'} ({'满足 >=4.1.118' if info.min_version_satisfied else '版本偏低'})")
    table.add_row("运行模式", info.mode)
    table.add_row("活跃桥接", "已连接" if info.bridge_connected else "未连接（调用 open 时按需拉起）")
    console.print(table)

    for w in info.warnings:
        console.print(f"[yellow]⚠ {w}[/yellow]")

    raise typer.Exit(0 if info.ok else 1)


@app.command()
def validate(
    file_path: Path = typer.Argument(..., exists=True, help="待校验的 .esch2 / .epcb2 源文件路径"),
    lenient: bool = typer.Option(False, "--lenient", help="对旧版缺失字段降级为警告"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """调用官方 `lceda-pro format validate` 校验 .eprj3 源文件。"""
    client = EdaClient()
    report = client.format_validate(file_path, lenient=lenient)
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        status = "[green]PASS[/green]" if report.ok else "[red]FAIL[/red]"
        console.print(
            f"format validate: {status} | records={report.record_count} "
            f"| errors={report.error_count} | warnings={report.warn_count}"
        )
        for p in report.problems[:10]:
            console.print(f"  - {p}")
    raise typer.Exit(0 if report.ok else 1)


@app.command()
def sessions(
    show_all: bool = typer.Option(False, "--all", help="显示包含已关闭历史会话在内的全部记录"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """列出当前正在运行的嘉立创 EDA 工程窗口（供 `--attach` / `--session` 直连）。"""
    client = EdaClient()
    items = client.list_sessions(alive_only=not show_all)
    if as_json:
        typer.echo(json.dumps([s.model_dump() for s in items], ensure_ascii=False, indent=2))
        return

    if not items:
        console.print("[yellow]当前未检测到正在运行的嘉立创 EDA 窗口。[/yellow]")
        console.print("[dim]提示：在嘉立创 EDA 打开任意工程后，直接运行 `schguard check --attach` 即可无干扰体检。[/dim]")
        return

    table = Table(title="SchGuard-AI · 嘉立创 EDA 活跃窗口列表")
    table.add_column("Session ID", style="cyan", no_wrap=True)
    table.add_column("来源", style="magenta", no_wrap=True)
    table.add_column("状态", no_wrap=True)
    table.add_column("窗口 / 工程", style="white")
    table.add_column("本地工程路径", style="dim", overflow="fold")
    for s in items:
        st = "[green]alive[/green]" if s.is_alive else "[dim]closed[/dim]"
        src = "GUI(用户)" if s.origin == "user" else ("CLI(无头)" if s.headless else "CLI(可见)")
        table.add_row(s.session_id[:8], src, st, s.short_title, s.path or "云端 / 非 .eprj3 路径")
    console.print(table)
    console.print("[dim]提示：运行 `schguard check --attach` 可直接体检当前打开的窗口（不会关闭窗口）；多窗口时加 `--session <ID>`。[/dim]")


@app.command()
def inspect(
    project_path: Path | None = typer.Argument(
        None,
        exists=True,
        help=".eprj3 工程目录或索引文件路径（使用 --attach 时可省略）",
    ),
    attach: bool = typer.Option(False, "--attach", "-a", help="直接附着到已打开的嘉立创 EDA 窗口（不关窗口）"),
    session_id: str | None = typer.Option(None, "--session", help="指定附着的会话 ID 或前缀（隐含 --attach）"),
    headless: bool = typer.Option(True, "--headless/--gui", help="是否无头模式打开工程（非 --attach 时生效）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """只读打开或附着已开工程并提取基础元信息、多页列表、网表器件数、DRC 与重叠基线。"""
    use_attach = attach or bool(session_id)
    if not use_attach and project_path is None:
        console.print("[red]错误：请传入 .eprj3 工程路径，或使用 `--attach` 直接附着已打开的嘉立创 EDA 窗口。[/red]")
        raise typer.Exit(1)
    if project_path is not None and not use_attach:
        for w in check_path_safety(project_path):
            if not as_json:
                console.print(f"[yellow]⚠ {w}[/yellow]")

    client = EdaClient()
    try:
        ctx = (
            client.attached_session(session_id=session_id, project_path=project_path)
            if use_attach
            else client.session(project_path, headless=headless)  # type: ignore[arg-type]
        )
        with ctx as handle:
            netlist, drc, overlaps = client.collect_baseline(handle)
    except EdaCliError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(1) from exc

    components = netlist.get("components") or {}
    payload = {
        "project_name": handle.display_name,
        "project_id": handle.identity.project_id,
        "schematic_name": handle.identity.schematic_name,
        "page_name": handle.identity.page_name,
        "pages": [p.page_name for p in handle.pages] or [handle.identity.page_name],
        "attached": use_attach,
        "local_eprj3": handle.is_local_eprj3,
        "component_count": len(components),
        "drc": {
            "errors": drc.error_count,
            "warnings": drc.warn_count,
            "total": len(drc.violations),
        },
        "overlaps": {
            "checked": overlaps.checked_count,
            "count": overlaps.overlap_count,
        },
    }
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode_tag = " [附着活跃窗口]" if use_attach else ""
        table = Table(title=f"工程体检基线 · {handle.display_name}{mode_tag}")
        table.add_column("指标", style="cyan")
        table.add_column("数值", style="white")
        table.add_row("原理图 / 图页", f"{handle.identity.schematic_name} / {', '.join(payload['pages'])}")
        table.add_row("工程形态", "本地 .eprj3" if handle.is_local_eprj3 else "云端 / 非 .eprj3 会话")
        table.add_row("网表器件数", str(len(components)))
        table.add_row("原生 DRC 错误 / 警告", f"{drc.error_count} / {drc.warn_count}")
        table.add_row("疑似重叠器件数", str(overlaps.overlap_count))
        console.print(table)


def _render_audit_table(report: AuditReport) -> None:
    summary = Table(title=f"SchGuard-AI 深度体检报告 · {report.project_name or 'Schematic'}")
    summary.add_column("指标", style="cyan")
    summary.add_column("结果", style="white")
    summary.add_row("器件数 / 网络数", f"{report.component_count} / {report.net_count}")
    summary.add_row("原生 DRC 错误 / 警告", f"{report.drc_errors} / {report.drc_warnings}")
    summary.add_row("疑似重叠器件数", str(report.overlap_count))
    summary.add_row(
        "深度体检发现",
        f"严重/错误 {report.critical_or_error_count} | 警告 {report.warning_count} | "
        f"可自动 ECO {report.auto_fixable_count} | 总计 {len(report.findings)}",
    )
    if report.locked_components or report.locked_nets:
        summary.add_row(
            "锁定保护约束",
            f"器件={report.locked_components or '-'} | 网络={report.locked_nets or '-'}",
        )
    console.print(summary)

    if not report.findings:
        console.print("[green]✓ 未发现 R1–R6 工程缺陷或降本可优化项。[/green]")
        return

    ftable = Table(title="问题与优化清单", show_lines=True, expand=True)
    ftable.add_column("级别", no_wrap=True)
    ftable.add_column("规则", style="magenta", overflow="fold")
    ftable.add_column("对象", overflow="fold")
    ftable.add_column("说明与建议", style="white", ratio=3, overflow="fold")
    ftable.add_column("ECO", no_wrap=True)

    for f in report.findings:
        targets = ", ".join(f.component_designators + f.net_names) or "-"
        eco_tag = (
            "[yellow]已锁定[/yellow]"
            if f.locked
            else ("[green]自动[/green]" if f.auto_fixable else "[dim]权衡[/dim]")
        )
        detail = f"{f.title}\n[dim]{f.description}[/dim]"
        if f.blocked_reason:
            detail += f"\n[yellow]拦截：{f.blocked_reason}[/yellow]"
        ftable.add_row(
            _SEVERITY_STYLE.get(f.severity, str(f.severity)),
            f.rule_id,
            targets,
            detail,
            eco_tag,
        )
    console.print(ftable)


@app.command()
def check(
    project_path: Path | None = typer.Argument(
        None,
        exists=True,
        help=".eprj3 工程目录、索引文件或 JLCEDA 网表 JSON（使用 --attach 时可省略）",
    ),
    attach: bool = typer.Option(
        False,
        "--attach",
        "-a",
        help="直接附着到已打开的嘉立创 EDA 窗口做无干扰只读体检（不会关闭窗口，支持云端与本地工程）",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session",
        help="指定附着的会话 ID 或前缀（隐含 --attach，运行 `schguard sessions` 查看）",
    ),
    netlist_file: Path | None = typer.Option(
        None,
        "--netlist",
        exists=True,
        help="离线模式指定已导出的 JLCEDA JSON 网表文件（不启动 EDA）",
    ),
    offline: bool = typer.Option(
        False,
        "--offline",
        help="纯离线扫描 .esch2 源数据（不启动本地 EDA，仅做器件与 BOM 规则检查）",
    ),
    rules: list[str] | None = typer.Option(
        None,
        "--rule",
        help=f"指定启用的规则组（可多次传入），可选：{', '.join(ALL_RULE_GROUPS)}",
    ),
    lock_component: list[str] = typer.Option(
        [],
        "--lock-component",
        help="锁定不可自动修改的器件位号（可多次传入，例如 --lock-component R10）",
    ),
    lock_net: list[str] = typer.Option(
        [],
        "--lock-net",
        help="锁定不可自动修改的网络名称（可多次传入，例如 --lock-net LED_NET）",
    ),
    headless: bool = typer.Option(True, "--headless/--gui", help="实机读取网表时是否使用无头模式（非 --attach 时生效）"),
    with_plan: bool = typer.Option(False, "--with-plan", help="一并输出预编译候选 ECO 清单（含 ECO-01 等 op_id，供跨宿主 Skill 审批）"),
    out_file: Path | None = typer.Option(None, "--out", help="将结构化 JSON 体检报告写入指定文件"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出至标准输出"),
) -> None:
    """执行 R1–R6 确定性电路与 BOM 深度体检（支持实机、附着已开窗口与离线模式）。"""
    drc_err = 0
    drc_warn = 0
    overlaps_cnt = 0
    proj_dir: Path | None = None
    use_attach = attach or bool(session_id)
    attached_non_local_note = False

    if not use_attach and project_path is None:
        console.print("[red]错误：请传入 .eprj3 工程路径，或使用 `--attach` 直接体检当前已打开的嘉立创 EDA 窗口。[/red]")
        raise typer.Exit(1)

    if use_attach:
        client = EdaClient()
        try:
            with client.attached_session(session_id=session_id, project_path=project_path) as handle:
                proj_dir = handle.project_dir
                netlist, drc, overlaps = client.collect_baseline(handle)
                drc_err = drc.error_count
                drc_warn = drc.warn_count
                overlaps_cnt = overlaps.overlap_count
                overlays = load_esch2_overlays(handle.project_dir) if handle.project_dir is not None else {}
                attached_non_local_note = not handle.is_local_eprj3
                ir = build_ir_from_netlist(
                    netlist,
                    project_name=handle.display_name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=overlays,
                )
        except EdaCliError as exc:
            console.print(f"[red]✗ {exc}[/red]")
            raise typer.Exit(1) from exc
    elif project_path is not None and project_path.is_file() and project_path.suffix.lower() == ".json":
        nl = json.loads(project_path.read_text(encoding="utf-8"))
        ir = build_ir_from_netlist(nl, project_name=project_path.stem)
    elif netlist_file is not None and project_path is not None:
        idx = resolve_project_index(project_path)
        proj_dir = idx.parent
        nl = json.loads(netlist_file.read_text(encoding="utf-8"))
        overlays = load_esch2_overlays(idx.parent)
        ir = build_ir_from_netlist(nl, project_name=idx.parent.name, esch2_overlays=overlays)
    elif offline and project_path is not None:
        proj_dir = project_path.parent if project_path.is_file() else project_path
        ir = build_ir_from_eprj3_offline(project_path)
    else:
        assert project_path is not None
        for w in check_path_safety(project_path):
            if not as_json:
                console.print(f"[yellow]⚠ {w}[/yellow]")
        client = EdaClient()
        with client.session(project_path, headless=headless) as handle:
            proj_dir = handle.project_dir
            netlist, drc, overlaps = client.collect_baseline(handle)
            drc_err = drc.error_count
            drc_warn = drc.warn_count
            overlaps_cnt = overlaps.overlap_count
            overlays = load_esch2_overlays(handle.project_dir) if handle.project_dir is not None else {}
            ir = build_ir_from_netlist(
                netlist,
                project_name=handle.display_name,
                schematic_name=handle.identity.schematic_name,
                page_name=handle.identity.page_name,
                esch2_overlays=overlays,
            )

    store = _build_knowledge_store(proj_dir)
    report = run_audit(
        ir,
        enabled_groups=rules,
        locked_components=lock_component,
        locked_nets=lock_net,
        knowledge_store=store,
        drc_errors=drc_err,
        drc_warnings=drc_warn,
        overlap_count=overlaps_cnt,
    )
    compiled_ops = compile_eco_plan(report) if with_plan else None

    if out_file is not None:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    if as_json:
        if with_plan and compiled_ops is not None:
            payload = {
                "audit": report.model_dump(),
                "candidate_eco_ops": [o.model_dump() for o in compiled_ops],
            }
            typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            typer.echo(report.model_dump_json(indent=2))
    else:
        if attached_non_local_note:
            console.print(
                "[dim]ℹ 已附着当前打开的非本地 .eprj3 会话（云端/桌面工程）：已完成实时网表 R1–R6 + DRC + 重叠只读体检（窗口保持打开）。"
                "如需自动改版与 SHA-256 快照回滚，请在嘉立创 EDA 中另存为本地 .eprj3 工程。[/dim]"
            )
        _render_audit_table(report)
        if with_plan and compiled_ops:
            ptable = Table(title="预编译候选 ECO 清单（可用 `schguard fix --approve-op <ID>` 精确审批）")
            ptable.add_column("op_id", style="cyan", no_wrap=True)
            ptable.add_column("规则", style="magenta")
            ptable.add_column("动作")
            ptable.add_column("目标")
            ptable.add_column("说明")
            for op in compiled_ops:
                ptable.add_row(op.op_id, op.rule_id, op.action_type, op.target_designator or op.target_net, op.reason)
            console.print(ptable)


def _render_eco_summary(rep: EcoExecutionReport, md_path: Path, html_path: Path) -> None:
    after = rep.audit_after or rep.audit_before
    status_fmt = (
        "[bold green]COMMITTED[/bold green]"
        if rep.status == "COMMITTED"
        else ("[bold red]ROLLED_BACK[/bold red]" if rep.status == "ROLLED_BACK" else "[cyan]NO_OP[/cyan]")
    )
    table = Table(title=f"SchGuard-AI 事务级 ECO 执行结果 · {rep.project_name}")
    table.add_column("项目", style="cyan")
    table.add_column("结果", style="white")
    table.add_row("事务状态", status_fmt)
    table.add_row("严重/错误缺陷", f"{rep.audit_before.critical_or_error_count} -> {after.critical_or_error_count}")
    table.add_row("扩展库阻容种数", f"{rep.extended_parts_before} -> {rep.extended_parts_after}")
    table.add_row("预估节省 SMT 费用", f"¥{rep.estimated_smt_fee_saved_cny}")
    table.add_row("原生 DRC 错误 / 重叠", f"{rep.drc_errors_after} / {rep.overlaps_after}")
    table.add_row("SHA-256 (前 / 后)", f"{rep.baseline_digest[:12]}... / {rep.final_digest[:12]}...")
    if rep.rollback_reason:
        table.add_row("回滚原因", f"[red]{rep.rollback_reason}[/red]")
    table.add_row("报告输出", f"{md_path}\n{html_path}")
    console.print(table)

    if rep.gates:
        gtable = Table(title="四重确定性质量闸门")
        gtable.add_column("闸门", style="magenta")
        gtable.add_column("状态", no_wrap=True)
        gtable.add_column("详情")
        for g in rep.gates:
            gtable.add_row(g.gate_id, "[green]PASS[/green]" if g.passed else "[red]FAIL[/red]", g.detail)
        console.print(gtable)


@app.command()
def fix(
    project_path: Path | None = typer.Argument(
        None,
        exists=True,
        help=".eprj3 工程目录或索引文件路径（使用 --attach 时可省略）",
    ),
    attach: bool = typer.Option(
        False,
        "--attach",
        "-a",
        help="附着已打开的本地 .eprj3 窗口执行热同步 ECO（加 --output-dir 则先保存再改副本，绝不关闭窗口）",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session",
        help="指定附着的会话 ID 或前缀（隐含 --attach）",
    ),
    output_dir: Path | None = typer.Option(
        None,
        "--output-dir",
        "-o",
        help="将工程复制到指定目录再改版（不修改原始工程，强烈推荐在示例工程上试用时开启）",
    ),
    approve_op: list[str] = typer.Option(
        [],
        "--approve-op",
        help="仅执行指定 op_id（如 --approve-op ECO-01，供宿主 Agent 精确审批；省略则执行全部合规候选）",
    ),
    lock_component: list[str] = typer.Option(
        [],
        "--lock-component",
        help="锁定不可自动修改的器件位号（可多次传入）",
    ),
    lock_net: list[str] = typer.Option(
        [],
        "--lock-net",
        help="锁定不可自动修改的网络名称（可多次传入）",
    ),
    report_dir: Path | None = typer.Option(
        None,
        "--report-dir",
        help="对比报告与前后 PNG 截图输出目录（默认写入工程外同级 .schguard_reports_<name>）",
    ),
    headless: bool = typer.Option(True, "--headless/--gui", help="是否无头模式执行（选 --gui 可实时观看改板）"),
    screenshots: bool = typer.Option(True, "--screenshots/--no-screenshots", help="是否导出前后原理图 PNG 截图"),
    simulate_fault: bool = typer.Option(
        False,
        "--simulate-fault",
        help="故障注入开关：人为制造重叠违例以验证四重闸门拦截与 SHA-256 原子回滚",
    ),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """在快照保护与四重质量闸门下执行事务级自动 ECO 改版与复验。"""
    use_attach = attach or bool(session_id)
    if not use_attach and project_path is None:
        console.print("[red]错误：请传入 .eprj3 工程路径，或使用 `--attach` 附着已打开的本地 .eprj3 窗口。[/red]")
        raise typer.Exit(1)

    eda = EdaClient()
    if use_attach:
        try:
            with eda.attached_session(session_id=session_id, project_path=project_path) as live_handle:
                if not live_handle.is_local_eprj3 or live_handle.project_index is None:
                    console.print(
                        "[red]✗ 当前打开的窗口不是本地 .eprj3 文件夹工程，无法启用硬盘 SHA-256 快照与 format validate 回滚保护。\n"
                        "请在嘉立创 EDA 中「另存为本地工程 (.eprj3)」后再执行自动改版；只读体检请运行 `schguard check --attach`。[/red]"
                    )
                    raise typer.Exit(1)

                if output_dir is not None:
                    # Flush latest canvas edits first, then clone cleanly into output_dir without touching open GUI
                    eda.save_and_sync(live_handle)
                    target_idx = _prepare_target_project(live_handle.project_index, output_dir)
                    out_dir = report_dir or (target_idx.parent.parent / f".schguard_reports_{target_idx.parent.name}")
                    store = _build_knowledge_store(target_idx.parent)
                    if approve_op:
                        wanted_ids = {oid.strip().upper() for oid in approve_op if oid.strip()}
                        with eda.session(target_idx, headless=headless) as handle:
                            nl, drc, ov = eda.collect_baseline(handle)
                            overlays = load_esch2_overlays(target_idx.parent)
                            ir = build_ir_from_netlist(
                                nl,
                                project_name=target_idx.parent.name,
                                schematic_name=handle.identity.schematic_name,
                                page_name=handle.identity.page_name,
                                esch2_overlays=overlays,
                            )
                            audit = run_audit(
                                ir,
                                locked_components=lock_component,
                                locked_nets=lock_net,
                                knowledge_store=store,
                                drc_errors=drc.error_count,
                                drc_warnings=drc.warn_count,
                                overlap_count=ov.overlap_count,
                            )
                            selected_ops = [op for op in compile_eco_plan(audit) if op.op_id.upper() in wanted_ids]
                            result = execute_eco_transaction(
                                target_idx,
                                operations=selected_ops,
                                locked_components=lock_component,
                                locked_nets=lock_net,
                                knowledge_store=store,
                                headless=headless,
                                export_screenshots=screenshots,
                                report_dir=out_dir,
                                simulate_fault=simulate_fault,
                                client=eda,
                                existing_handle=handle,
                                precomputed_baseline=(ir, audit, drc, ov),
                            )
                    else:
                        result = execute_eco_transaction(
                            target_idx,
                            locked_components=lock_component,
                            locked_nets=lock_net,
                            knowledge_store=store,
                            headless=headless,
                            export_screenshots=screenshots,
                            report_dir=out_dir,
                            simulate_fault=simulate_fault,
                            client=eda,
                        )
                else:
                    target_idx = live_handle.project_index
                    out_dir = report_dir or (target_idx.parent.parent / f".schguard_reports_{target_idx.parent.name}")
                    store = _build_knowledge_store(target_idx.parent)
                    if approve_op:
                        wanted_ids = {oid.strip().upper() for oid in approve_op if oid.strip()}
                        eda.save_and_sync(live_handle)
                        nl, drc, ov = eda.collect_baseline(live_handle)
                        overlays = load_esch2_overlays(target_idx.parent)
                        ir = build_ir_from_netlist(
                            nl,
                            project_name=live_handle.display_name,
                            schematic_name=live_handle.identity.schematic_name,
                            page_name=live_handle.identity.page_name,
                            esch2_overlays=overlays,
                        )
                        audit = run_audit(
                            ir,
                            locked_components=lock_component,
                            locked_nets=lock_net,
                            knowledge_store=store,
                            drc_errors=drc.error_count,
                            drc_warnings=drc.warn_count,
                            overlap_count=ov.overlap_count,
                        )
                        selected_ops = [op for op in compile_eco_plan(audit) if op.op_id.upper() in wanted_ids]
                        result = execute_eco_transaction(
                            target_idx,
                            operations=selected_ops,
                            locked_components=lock_component,
                            locked_nets=lock_net,
                            knowledge_store=store,
                            headless=live_handle.headless,
                            export_screenshots=screenshots,
                            report_dir=out_dir,
                            simulate_fault=simulate_fault,
                            client=eda,
                            existing_handle=live_handle,
                            precomputed_baseline=(ir, audit, drc, ov),
                        )
                    else:
                        result = execute_eco_transaction(
                            target_idx,
                            locked_components=lock_component,
                            locked_nets=lock_net,
                            knowledge_store=store,
                            headless=live_handle.headless,
                            export_screenshots=screenshots,
                            report_dir=out_dir,
                            simulate_fault=simulate_fault,
                            client=eda,
                            existing_handle=live_handle,
                        )
        except EdaCliError as exc:
            console.print(f"[red]✗ {exc}[/red]")
            raise typer.Exit(1) from exc
    else:
        assert project_path is not None
        target_idx = _prepare_target_project(project_path, output_dir)
        out_dir = report_dir or (target_idx.parent.parent / f".schguard_reports_{target_idx.parent.name}")
        store = _build_knowledge_store(target_idx.parent)

        if approve_op:
            wanted_ids = {oid.strip().upper() for oid in approve_op if oid.strip()}
            with eda.session(target_idx, headless=headless) as handle:
                nl, drc, ov = eda.collect_baseline(handle)
                overlays = load_esch2_overlays(target_idx.parent)
                ir = build_ir_from_netlist(
                    nl,
                    project_name=target_idx.parent.name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=overlays,
                )
                audit = run_audit(
                    ir,
                    locked_components=lock_component,
                    locked_nets=lock_net,
                    knowledge_store=store,
                    drc_errors=drc.error_count,
                    drc_warnings=drc.warn_count,
                    overlap_count=ov.overlap_count,
                )
                all_ops = compile_eco_plan(audit)
                selected_ops = [op for op in all_ops if op.op_id.upper() in wanted_ids]
                result = execute_eco_transaction(
                    target_idx,
                    operations=selected_ops,
                    locked_components=lock_component,
                    locked_nets=lock_net,
                    knowledge_store=store,
                    headless=headless,
                    export_screenshots=screenshots,
                    report_dir=out_dir,
                    simulate_fault=simulate_fault,
                    client=eda,
                    existing_handle=handle,
                    precomputed_baseline=(ir, audit, drc, ov),
                )
        else:
            result = execute_eco_transaction(
                target_idx,
                locked_components=lock_component,
                locked_nets=lock_net,
                knowledge_store=store,
                headless=headless,
                export_screenshots=screenshots,
                report_dir=out_dir,
                simulate_fault=simulate_fault,
                client=eda,
            )

    md_path, html_path, _ = write_eco_reports(result, out_dir)

    if as_json:
        typer.echo(result.model_dump_json(indent=2))
    else:
        _render_eco_summary(result, md_path, html_path)

    if result.status == "ROLLED_BACK" and not simulate_fault:
        raise typer.Exit(2)


@app.command()
def learn(
    datasheet_path: Path = typer.Argument(..., exists=True, help="芯片数据手册 PDF 或文本文件路径"),
    mpn: str = typer.Option(..., "--mpn", help="芯片型号（如 TPS54332DDAR）"),
    lcsc_id: str = typer.Option("", "--lcsc", help="可选立创商城编号（如 C41312）"),
    vendor: str = typer.Option("deepseek", "--vendor", "-v", help="用于解析手册的模型厂商 ID"),
    model: str | None = typer.Option(None, "--model", "-m", help="覆盖默认模型名"),
    base_url: str | None = typer.Option(None, "--base-url", help="自定义网关 URL"),
    api_key: str | None = typer.Option(None, "--api-key", help="显式 API Key"),
    cache_dir: Path | None = typer.Option(None, "--cache-dir", help="将抽取的芯片知识卡 JSON 缓存到指定目录"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """从芯片数据手册 PDF/文本按需抽取带原文引证的 ChipSpecCard 知识卡。"""
    _load_dotenv_if_present()
    cfg = build_provider_config(vendor, model=model, base_url=base_url, api_key=api_key)
    comp = ComponentIR(unique_id="learn_cli", designator="U1", name=mpn, mpn=mpn, lcsc_id=lcsc_id)
    card, resp = learn_chip_spec_card(comp, datasheet_path, LlmClient(cfg), cache_dir=cache_dir)
    if as_json:
        typer.echo(card.model_dump_json(indent=2))
        return
    table = Table(title=f"ChipSpecCard 抽取结果 · {card.mpn} ({resp.model_reported})")
    table.add_column("字段", style="cyan")
    table.add_column("数值 / 证据")
    table.add_row("基准电压 Vref", f"{card.vref_v} V" if card.vref_v is not None else "-")
    table.add_row("反馈公式", card.vref_formula or "-")
    table.add_row("供电范围", f"{card.vin_min_v}V ~ {card.vin_max_v}V" if card.vin_min_v or card.vin_max_v else "-")
    table.add_row("最小压差 Dropout", f"{card.dropout_v} V" if card.dropout_v is not None else "-")
    table.add_row("5V 耐压 IO", str(card.io_5v_tolerant) if card.io_5v_tolerant is not None else "-")
    table.add_row("BOOT 引脚", ", ".join(card.boot_pins) or "-")
    for idx, ev in enumerate(card.evidence, start=1):
        table.add_row(f"原文引证 #{idx}", f"[Page {ev.page or '?'}] {ev.quote}")
    console.print(table)


@app.command()
def providers() -> None:
    """查看内置支持的全球主流模型厂商预置与本机 API Key 就绪状态。"""
    _load_dotenv_if_present()
    table = Table(title="SchGuard-AI 支持的模型厂商预置清单")
    table.add_column("Vendor ID", style="cyan")
    table.add_column("厂商名称", style="white")
    table.add_column("协议", style="magenta")
    table.add_column("默认模型")
    table.add_column("环境变量")
    table.add_column("本机状态", no_wrap=True)

    for key, p in PROVIDER_PRESETS.items():
        env_name = p.get("api_key_env", "")
        if key == "ollama":
            state = "[cyan]本地免Key[/cyan]"
        elif env_name and os.environ.get(env_name, "").strip():
            state = "[green]已配置[/green]"
        else:
            state = "[dim]未配置[/dim]"
        table.add_row(
            key,
            str(p.get("display_name", key)),
            str(p.get("protocol", "")),
            str(p.get("default_model", "")),
            env_name or "-",
            state,
        )
    console.print(table)


@app.command()
def agent(
    project_path: Path | None = typer.Argument(
        None,
        exists=True,
        help=".eprj3 工程目录或索引文件路径（使用 --attach 时可省略）",
    ),
    attach: bool = typer.Option(
        False,
        "--attach",
        "-a",
        help="直接附着到已打开的嘉立创 EDA 窗口（只读审查支持云端与本地工程；自动改版需本地 .eprj3）",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session",
        help="指定附着的会话 ID 或前缀（隐含 --attach）",
    ),
    output_dir: Path | None = typer.Option(
        None,
        "--output-dir",
        "-o",
        help="将工程复制到指定目录再执行改版（保护原始工程不被原地修改）",
    ),
    prompt: str = typer.Option(
        "请全面检查这块原理图，自动修复所有安全可修复的电路与基础库 BOM 问题，并对高风险冲突给出工程权衡建议。",
        "--prompt",
        "-p",
        help="自然语言工程任务指令（可直接在句中指定锁定器件或网络）",
    ),
    vendor: str = typer.Option("deepseek", "--vendor", "-v", help="模型厂商 ID（运行 `schguard providers` 查看）"),
    model: str | None = typer.Option(None, "--model", "-m", help="覆盖该厂商默认模型名称"),
    base_url: str | None = typer.Option(None, "--base-url", help="自定义 OpenAI-compatible 网关 URL"),
    api_key: str | None = typer.Option(None, "--api-key", help="显式传入 API Key（默认读取对应环境变量或 .env）"),
    lock_component: list[str] = typer.Option([], "--lock-component", help="额外显式锁定的器件位号"),
    lock_net: list[str] = typer.Option([], "--lock-net", help="额外显式锁定的网络名称"),
    datasheet: list[Path] = typer.Option([], "--datasheet", help="额外指定的芯片数据手册 PDF/文本路径或目录"),
    report_dir: Path | None = typer.Option(None, "--report-dir", help="轨迹与 ECO 报告输出目录"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅体检与 LLM 规划决策，不修改原工程"),
    headless: bool = typer.Option(True, "--headless/--gui", help="是否无头模式执行"),
    screenshots: bool = typer.Option(True, "--screenshots/--no-screenshots", help="是否导出前后 PNG 截图"),
    simulate_fault: bool = typer.Option(False, "--simulate-fault", help="注入重叠故障验证自动回滚"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出完整运行结果"),
) -> None:
    """运行多模型 AI Agent：意图解析 -> 单会话体检与按需学手册 -> 审批与事务级 ECO 交付。"""
    _load_dotenv_if_present()
    use_attach = attach or bool(session_id)
    if not use_attach and project_path is None:
        console.print("[red]错误：请传入 .eprj3 工程路径，或使用 `--attach` 附着已打开的嘉立创 EDA 窗口。[/red]")
        raise typer.Exit(1)

    cfg = build_provider_config(vendor, model=model, base_url=base_url, api_key=api_key)
    try:
        if use_attach and output_dir is not None:
            eda = EdaClient()
            with eda.attached_session(session_id=session_id, project_path=project_path) as live_handle:
                if not live_handle.is_local_eprj3 or live_handle.project_index is None:
                    raise EdaCliError(
                        "当前打开的窗口不是本地 .eprj3 文件夹工程，无法复制到 --output-dir；只读审查请使用 `--attach --dry-run`。",
                        code="NON_LOCAL_EPRJ3_ATTACH",
                    )
                eda.save_and_sync(live_handle)
                target_idx = _prepare_target_project(live_handle.project_index, output_dir)
            res = run_agent(
                target_idx,
                prompt,
                cfg,
                locked_components=lock_component,
                locked_nets=lock_net,
                datasheet_paths=datasheet or None,
                headless=headless,
                export_screenshots=screenshots,
                report_dir=report_dir,
                simulate_fault=simulate_fault,
                dry_run_override=dry_run,
            )
        elif use_attach:
            res = run_agent(
                project_path,
                prompt,
                cfg,
                locked_components=lock_component,
                locked_nets=lock_net,
                datasheet_paths=datasheet or None,
                attach=True,
                session_id=session_id,
                headless=headless,
                export_screenshots=screenshots,
                report_dir=report_dir,
                simulate_fault=simulate_fault,
                dry_run_override=dry_run,
            )
        else:
            assert project_path is not None
            target_idx = _prepare_target_project(project_path, output_dir)
            res = run_agent(
                target_idx,
                prompt,
                cfg,
                locked_components=lock_component,
                locked_nets=lock_net,
                datasheet_paths=datasheet or None,
                headless=headless,
                export_screenshots=screenshots,
                report_dir=report_dir,
                simulate_fault=simulate_fault,
                dry_run_override=dry_run,
            )
    except EdaCliError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(res.model_dump_json(indent=2))
        return

    console.print(
        Panel(
            res.final_summary,
            title=f"SchGuard-AI Agent 交付总结 · {res.vendor_label} ({res.model_reported})",
            border_style="green" if (not res.eco_report or res.eco_report.status != "ROLLED_BACK") else "red",
        )
    )
    if res.learned_specs:
        learned_str = ", ".join(f"{c.mpn}(Vref={c.vref_v}V)" for c in res.learned_specs)
        console.print(f"[cyan]📘 本次现场学习芯片数据手册: {learned_str}[/cyan]")
    console.print(
        f"[dim]锁定约束: 器件={res.intent.locked_components or '-'} | 网络={res.intent.locked_nets or '-'} | "
        f"Tokens={res.total_prompt_tokens + res.total_completion_tokens} | 耗时={res.total_latency_ms / 1000:.1f}s[/dim]"
    )
    console.print(f"[dim]轨迹日志: {res.trace_file}[/dim]")
    if res.report_markdown:
        console.print(f"[dim]ECO 报告: {res.report_markdown} | {res.report_html}[/dim]")


@app.command()
def bench(
    config: Path = typer.Option(
        Path("bench/providers.local.yaml"),
        "--config",
        "-c",
        exists=True,
        help="多厂商配置文件路径（可复制 bench/providers.example.yaml 修改）",
    ),
    examples_dir: Path = typer.Option(Path("examples"), "--examples", exists=True, help="统一测试工程样例目录"),
    out: Path = typer.Option(
        Path("docs/model-compatibility-report.md"),
        "--out",
        "-o",
        help="输出的 Markdown 兼容性实测报告路径",
    ),
    artifacts_dir: Path = typer.Option(Path("bench/results"), "--artifacts-dir", help="原始轨迹与单案例报告归档目录"),
    only_vendor: list[str] = typer.Option([], "--vendor", help="仅评测指定厂商 ID（可多次传入）"),
    only_case: list[str] = typer.Option([], "--case", help="仅评测指定样例 ID（可多次传入）"),
    include_datasheet_case: bool = typer.Option(
        False,
        "--include-datasheet-case",
        help="额外纳入第 5 样例 case05_unknown_ic_datasheet（验证按需读手册 PDF 能力）",
    ),
    skip_missing_keys: bool = typer.Option(
        True,
        "--skip-missing-keys/--fail-missing-keys",
        help="跳过未配置环境变量 API Key 的厂商",
    ),
    screenshots: bool = typer.Option(False, "--screenshots/--no-screenshots", help="矩阵评测时是否导出前后 PNG 截图"),
) -> None:
    """使用同一代码版本与同一组测试样例，批量实测多厂商模型兼容性并生成赛事标准报告。"""
    _load_dotenv_if_present()
    provider_list = load_providers_from_yaml(config)
    if only_vendor:
        wanted = {v.strip().lower() for v in only_vendor}
        provider_list = [p for p in provider_list if p.vendor.lower() in wanted]

    cases = list(DEFAULT_BENCH_CASES)
    if include_datasheet_case:
        cases.append(CASE05_DATASHEET_BENCH_CASE)
    if only_case:
        wanted_c = {c.strip() for c in only_case}
        all_pool = [*DEFAULT_BENCH_CASES, CASE05_DATASHEET_BENCH_CASE]
        cases = [c for c in all_pool if c.case_id in wanted_c]

    matrix = run_benchmark_matrix(
        provider_list,
        examples_dir,
        artifacts_dir=artifacts_dir,
        cases=cases,
        skip_missing_keys=skip_missing_keys,
        export_screenshots=screenshots,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_compatibility_markdown(matrix, cases=cases), encoding="utf-8")
    (artifacts_dir / "bench_matrix.json").write_text(matrix.model_dump_json(indent=2), encoding="utf-8")

    table = Table(title=f"多厂商兼容性矩阵实测汇总 · 通过 {matrix.verified_vendor_count} 家真实厂商")
    table.add_column("厂商", style="cyan")
    table.add_column("模型及版本")
    table.add_column("通过样例", justify="center")
    table.add_column("结论", no_wrap=True)
    for v in matrix.vendors:
        st = (
            "[bold green]PASS[/bold green]"
            if v.status == "PASSED"
            else ("[yellow]SKIPPED[/yellow]" if v.status == "SKIPPED" else "[bold red]FAIL[/bold red]")
        )
        table.add_row(v.display_name, v.model_reported or v.model_requested, f"{v.cases_passed}/{v.cases_total}", st)
    console.print(table)
    console.print(f"[green]✓ 兼容性实测报告已写入：{out}[/green]")


if __name__ == "__main__":
    app()
