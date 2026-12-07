"""SchGuard-AI command-line entrypoint."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from schguard import __version__
from schguard.eda import EdaClient, check_path_safety, detect_eda_cli

app = typer.Typer(
    name="schguard",
    help="SchGuard-AI: 嘉立创 EDA (.eprj3) 原理图深度体检与可回滚自动改版 AI Agent",
    no_args_is_help=True,
)
console = Console()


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


if __name__ == "__main__":
    app()
