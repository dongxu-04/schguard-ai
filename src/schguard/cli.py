"""SchGuard-AI command-line entrypoint."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from schguard import __version__
from schguard.core import (
    AuditReport,
    Severity,
    build_ir_from_eprj3_offline,
    build_ir_from_netlist,
    load_esch2_overlays,
)
from schguard.core.rules import ALL_RULE_GROUPS, run_audit
from schguard.eda import EdaClient, check_path_safety, detect_eda_cli, resolve_project_index

app = typer.Typer(
    name="schguard",
    help="SchGuard-AI: 嘉立创 EDA (.eprj3) 原理图深度体检与可回滚自动改版 AI Agent",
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
def inspect(
    project_path: Path = typer.Argument(..., exists=True, help=".eprj3 工程目录或索引文件路径"),
    headless: bool = typer.Option(True, "--headless/--gui", help="是否无头模式打开工程"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """只读打开 .eprj3 工程并提取基础元信息、网表器件数、DRC 与重叠基线。"""
    for w in check_path_safety(project_path):
        if not as_json:
            console.print(f"[yellow]⚠ {w}[/yellow]")

    client = EdaClient()
    with client.session(project_path, headless=headless) as handle:
        netlist, drc, overlaps = client.collect_baseline(handle)

    components = netlist.get("components") or {}
    payload = {
        "project_id": handle.identity.project_id,
        "schematic_name": handle.identity.schematic_name,
        "page_name": handle.identity.page_name,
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
        table = Table(title=f"工程体检基线 · {handle.project_dir.name}")
        table.add_column("指标", style="cyan")
        table.add_column("数值", style="white")
        table.add_row("原理图 / 图页", f"{handle.identity.schematic_name} / {handle.identity.page_name}")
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
    project_path: Path = typer.Argument(..., exists=True, help=".eprj3 工程目录、索引文件或 JLCEDA 网表 JSON"),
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
    headless: bool = typer.Option(True, "--headless/--gui", help="实机读取网表时是否使用无头模式"),
    out_file: Path | None = typer.Option(None, "--out", help="将结构化 JSON 体检报告写入指定文件"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出至标准输出"),
) -> None:
    """执行 R1–R6 确定性电路与 BOM 深度体检（支持实机与离线模式）。"""
    drc_err = 0
    drc_warn = 0
    overlaps_cnt = 0

    if project_path.is_file() and project_path.suffix.lower() == ".json":
        nl = json.loads(project_path.read_text(encoding="utf-8"))
        ir = build_ir_from_netlist(nl, project_name=project_path.stem)
    elif netlist_file is not None:
        idx = resolve_project_index(project_path)
        nl = json.loads(netlist_file.read_text(encoding="utf-8"))
        overlays = load_esch2_overlays(idx.parent)
        ir = build_ir_from_netlist(nl, project_name=idx.parent.name, esch2_overlays=overlays)
    elif offline:
        ir = build_ir_from_eprj3_offline(project_path)
    else:
        for w in check_path_safety(project_path):
            if not as_json:
                console.print(f"[yellow]⚠ {w}[/yellow]")
        client = EdaClient()
        with client.session(project_path, headless=headless) as handle:
            netlist, drc, overlaps = client.collect_baseline(handle)
            drc_err = drc.error_count
            drc_warn = drc.warn_count
            overlaps_cnt = overlaps.overlap_count
            overlays = load_esch2_overlays(handle.project_dir)
            ir = build_ir_from_netlist(
                netlist,
                project_name=handle.project_dir.name,
                schematic_name=handle.identity.schematic_name,
                page_name=handle.identity.page_name,
                esch2_overlays=overlays,
            )

    report = run_audit(
        ir,
        enabled_groups=rules,
        locked_components=lock_component,
        locked_nets=lock_net,
        drc_errors=drc_err,
        drc_warnings=drc_warn,
        overlap_count=overlaps_cnt,
    )

    if out_file is not None:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    if as_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        _render_audit_table(report)


if __name__ == "__main__":
    app()
