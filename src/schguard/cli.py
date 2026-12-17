"""SchGuard-AI command-line entrypoint."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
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
from schguard.core import (
    AuditReport,
    ChipKnowledgeStore,
    ComponentIR,
    DatasheetTarget,
    SchematicIR,
    Severity,
    build_ir_from_eprj3_offline,
    build_ir_from_netlist,
    build_schematic_context,
    collect_datasheet_targets,
    default_datasheet_cache_dir,
    discover_nearby_datasheets,
    fetch_datasheets_batch,
    find_cached_datasheet,
    list_cached_datasheets,
    load_esch2_overlays,
    match_local_datasheet,
    normalize_lcsc_id,
)
from schguard.core.rules import ALL_RULE_GROUPS, run_audit
from schguard.eco import (
    WINDOW_STALE_WARNING,
    EcoExecutionReport,
    EcoOperation,
    compile_eco_plan,
    execute_eco_transaction,
    write_eco_reports,
)
from schguard.eda import (
    DrcReport,
    EdaClient,
    EdaCliError,
    OverlapReport,
    SessionHandle,
    check_path_safety,
    detect_eda_cli,
    resolve_project_index,
)
from schguard.log import setup as setup_logging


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


_OUTPUT_MARKER = ".schguard_output"
_COPY_IGNORE = shutil.ignore_patterns(".schguard_reports_*", ".schguard_agent_*")

# How a datasheet quote was located in the excerpt (SpecEvidence.match), in words.
_EVIDENCE_MATCH_LABELS: dict[str, str] = {
    "exact": "逐字匹配",
    "fuzzy": "近似匹配",
    "page_fixed": "页码已更正",
}


def _is_within(child: Path, parent: Path) -> bool:
    """True when `child` equals `parent` or lies underneath it (both already resolved)."""
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


def _prepare_target_project(project_path: Path, output_dir: Path | None) -> Path:
    """Resolve source .eprj3 project, optionally cloning into output_dir to avoid in-place mutation.

    The clone is only ever written to a directory that is disjoint from the source project and that is
    either empty or was created by SchGuard itself (it carries `_OUTPUT_MARKER`), so `--output-dir`
    can never delete the source project or an unrelated directory.
    """
    idx = resolve_project_index(project_path)
    if output_dir is None:
        return idx
    src = idx.parent
    dst = output_dir.resolve()
    if dst == src or _is_within(dst, src) or _is_within(src, dst):
        raise EdaCliError(
            f"--output-dir 与源工程目录存在包含关系（源工程: {src}，输出目录: {dst}），已拒绝，以免误删源工程。"
            "请改用两者之外的新目录。",
            code="OUTPUT_DIR_OVERLAPS_SOURCE",
        )
    if dst.exists():
        if not dst.is_dir():
            raise EdaCliError(f"--output-dir 指向的路径已存在且不是目录: {dst}", code="OUTPUT_DIR_NOT_OWNED")
        has_content = any(dst.iterdir())
        if has_content and not (dst / _OUTPUT_MARKER).is_file():
            raise EdaCliError(
                f"目标目录已存在且非空，但不是 SchGuard 生成的副本（缺少 {_OUTPUT_MARKER} 标记）: {dst}。"
                "为避免覆盖其中的文件已拒绝，请换一个空目录。",
                code="OUTPUT_DIR_NOT_OWNED",
            )
        if has_content:
            shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=_COPY_IGNORE, dirs_exist_ok=True)
    (dst / _OUTPUT_MARKER).write_text(f"{src}\n", encoding="utf-8")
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


def _ensure_utf8_stdio() -> None:
    """Force UTF-8 stdout/stderr so Chinese JSON output never mojibakes on Windows PowerShell 5.1."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _build_coverage_notes(
    *,
    is_local_eprj3: bool,
    l1_metadata_loaded: bool,
    other_schematics: list[str],
    board_name: str,
    schematic_name: str,
    pages_scanned: list[str],
    no_page_switch: bool,
    source_path: Path | None,
) -> list[str]:
    notes: list[str] = []
    if not l1_metadata_loaded:
        if source_path is not None and source_path.suffix.lower() == ".eprj2":
            notes.append(
                "当前会话为 .eprj2 单文件工程，未加载本地 .esch2 L1 参数元数据"
                "（部分芯片压差/供电范围/高级属性依赖网表描述与知识库；如需事务级自动改版请另存为 .eprj3）。"
            )
        elif not is_local_eprj3:
            notes.append("当前会话为非本地 .eprj3 工程，未加载本地 .esch2 L1 参数元数据（仅只读诊断）。")
        else:
            notes.append("未加载本地 .esch2 L1 参数元数据。")
    if other_schematics:
        board_label = f"板子 {board_name} / " if board_name else ""
        notes.append(
            f"已按当前板级作用域隔离扫描（{board_label}原理图 {schematic_name}，共 {len(pages_scanned)} 页），"
            f"已跳过工程内其他原理图：{', '.join(other_schematics)}。"
        )
    if no_page_switch and len(pages_scanned) > 1:
        notes.append("已启用 --no-page-switch：网表与原生 DRC 仍覆盖当前板子全部图页，重叠与页内注释仅采集当前激活页。")
    notes.append("确定性引擎覆盖 R1–R6 高频硬伤；复杂模拟环路/运放容性负载/手册参数核对请结合 `schguard context` 进行二阶段深审。")
    return notes


_ERROR_HINTS: dict[str, str] = {
    "CLI_NOT_FOUND": "处置：安装嘉立创 EDA 专业版（>= 4.1.118）后重试，或设置环境变量 LCEDA_PRO_CLI 指向 "
    "lceda-pro 可执行文件；不依赖 EDA 的离线体检可用 `schguard check <工程> --offline`。",
    "CLI_TIMEOUT": "处置：确认没有残留的无头会话（`schguard sessions`），关闭后重试。",
    "OUTPUT_DIR_OVERLAPS_SOURCE": "处置：--output-dir 必须是源工程目录之外的新目录。",
    "OUTPUT_DIR_NOT_OWNED": "处置：换一个空目录作为 --output-dir，或先手动清理该目录。",
    "NO_ACTIVE_SESSION": "处置：先在嘉立创 EDA 中打开原理图，或去掉 --attach 直接传入 .eprj3 工程路径。",
    "MULTIPLE_ACTIVE_SESSIONS": "处置：运行 `schguard sessions` 查看窗口列表，再用 `--session <ID>` 指定目标窗口。",
    "SESSION_NOT_FOUND": "处置：运行 `schguard sessions` 查看当前活跃的会话 ID。",
    "NON_LOCAL_EPRJ3_ATTACH": "处置：在嘉立创 EDA 中另存为本地 .eprj3 工程后重试；只读审查可加 --dry-run。",
}


def _print_cli_error(exc: EdaCliError, *, stderr: bool = True) -> None:
    """Report an EDA bridge failure as `[CODE] message` plus a remedy hint.

    The text is escaped because error messages legitimately contain brackets (session listings such as
    `[user]`), which Rich would otherwise consume as markup and silently drop from the output.
    """
    out = Console(stderr=True) if stderr else console
    out.print(f"[red]✗ [{escape(exc.code)}] {escape(str(exc))}[/red]")
    hint = _ERROR_HINTS.get(exc.code)
    if hint:
        out.print(f"[dim]{escape(hint)}[/dim]")


class _SafeTyper(typer.Typer):
    """Typer app that reports an otherwise unhandled `EdaCliError` as one line on stderr, exit code 2.

    Commands that already handle `EdaCliError` themselves keep their in-command behaviour; this only
    catches what would otherwise escape as a raw traceback (for example when no EDA client is installed).
    """

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().__call__(*args, **kwargs)
        except EdaCliError as exc:
            _print_cli_error(exc, stderr=True)
            sys.exit(2)


app = _SafeTyper(
    name="schguard",
    help="SchGuard-AI: 嘉立创 EDA (.eprj3) 原理图深度体检、数据手册学习与可回滚自动改版 AI Agent",
    no_args_is_help=True,
)
datasheet_app = typer.Typer(
    name="datasheet",
    help="按立创编号（LCSC ID）三级解析、按需下载与管理本地芯片数据手册缓存。",
    no_args_is_help=True,
)
app.add_typer(datasheet_app, name="datasheet")
console = Console()


@app.callback()
def _cli_init() -> None:
    _ensure_utf8_stdio()
    # Warnings that used to be swallowed (a session that would not close, a page that could not be
    # exported) now reach the user; SCHGUARD_LOG_LEVEL sets how much else is shown.
    setup_logging()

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
    board: str | None = typer.Option(None, "--board", help="显式指定要扫描的板子名（如 v7）或原理图名；默认锁定当前板子"),
    all_schematics: bool = typer.Option(False, "--all-schematics", help="跨整个工程扫描全部原理图（默认仅当前板子）"),
    no_page_switch: bool = typer.Option(False, "--no-page-switch", help="禁止切页（仅检查当前激活页重叠，网表与 DRC 仍覆盖当前板子全页）"),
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
            client.attached_session(
                session_id=session_id,
                project_path=project_path,
                board_name=board,
                all_schematics=all_schematics,
            )
            if use_attach
            else client.session(
                project_path,  # type: ignore[arg-type]
                headless=headless,
                board_name=board,
                all_schematics=all_schematics,
            )
        )
        with ctx as handle:
            netlist, drc, overlaps = client.collect_baseline(handle, all_pages_overlaps=not no_page_switch)
    except EdaCliError as exc:
        _print_cli_error(exc)
        raise typer.Exit(2) from exc

    components = netlist.get("components") or {}
    page_names = [p.page_name for p in handle.pages] or [handle.identity.page_name]
    payload: dict[str, Any] = {
        "project_name": handle.display_name,
        "project_id": handle.identity.project_id,
        "board_name": handle.identity.board_name,
        "schematic_name": handle.identity.schematic_name,
        "page_name": handle.identity.page_name,
        "pages": page_names,
        "all_boards": handle.all_boards,
        "other_schematics_in_project": handle.other_schematics,
        "source_path": str(handle.source_path) if handle.source_path is not None else None,
        "attached": use_attach,
        "local_eprj3": handle.is_local_eprj3,
        "component_count": len(components),
        "drc": drc.summary_by_rule(page_uuid_to_name=handle.page_uuid_map),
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
        board_prefix = f"{handle.identity.board_name} / " if handle.identity.board_name else ""
        table.add_row("板子 / 原理图 / 图页", f"{board_prefix}{handle.identity.schematic_name} / {', '.join(page_names)}")
        if handle.other_schematics:
            table.add_row("已隔离跳过其他原理图", ", ".join(handle.other_schematics))
        table.add_row("工程形态", "本地 .eprj3" if handle.is_local_eprj3 else "云端 / 非 .eprj3 会话")
        table.add_row("网表器件数", str(len(components)))
        table.add_row("原生 DRC 错误 / 警告", f"{drc.error_count} / {drc.warn_count}")
        table.add_row("疑似重叠器件数", str(overlaps.overlap_count))
        console.print(table)


def _render_audit_table(report: AuditReport) -> None:
    summary = Table(title=f"SchGuard-AI 深度体检报告 · {report.project_name or 'Schematic'}")
    summary.add_column("指标", style="cyan")
    summary.add_column("结果", style="white")
    board_prefix = f"{report.board_name} / " if report.board_name else ""
    pages_str = ", ".join(report.pages_scanned) if report.pages_scanned else report.page_name
    summary.add_row("扫描作用域", f"{board_prefix}{report.schematic_name} ({len(report.pages_scanned) or 1}页: {pages_str})")
    if report.other_schematics_in_project:
        summary.add_row("已跳过其他原理图", ", ".join(report.other_schematics_in_project))
    summary.add_row("L1 .esch2 元数据", "[green]已加载[/green]" if report.l1_metadata_loaded else "[yellow]未加载（网表降级）[/yellow]")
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

    for note in report.coverage_notes:
        console.print(f"[dim]ℹ {note}[/dim]")

    if not report.findings:
        console.print("[green]✓ 未发现 R1–R6 确定性规则缺陷或降本可优化项（请继续结合 `schguard context` 做二阶段深度审查）。[/green]")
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
    board: str | None = typer.Option(
        None,
        "--board",
        help="显式指定要扫描的板子名（如 v7）或原理图名；默认自动锁定当前激活板子的全部原理图页",
    ),
    all_schematics: bool = typer.Option(
        False,
        "--all-schematics",
        help="扫描工程内全部原理图（默认仅扫描当前板子的原理图）",
    ),
    no_page_switch: bool = typer.Option(
        False,
        "--no-page-switch",
        help="禁止切页（网表与 DRC 仍覆盖当前板子全页，仅对当前激活页做重叠检测，实现零闪屏）",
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
    with_plan: bool = typer.Option(
        False,
        "--with-plan",
        help="一并输出候选 ECO 清单，每项带 `ECO-01@指纹` 形式的审批 ID（供传给 `fix --approve-op`）",
    ),
    out_file: Path | None = typer.Option(None, "--out", help="将结构化 JSON 体检报告写入指定文件"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出至标准输出"),
) -> None:
    """执行 R1–R6 确定性电路与 BOM 深度体检（支持板级作用域、附着已开窗口与离线模式）。"""
    if rules:
        # run_audit treats an unknown group as a programming error; at the CLI boundary it is a typo.
        rules = [rule.strip() for rule in rules]
        unknown = sorted({rule for rule in rules if rule not in ALL_RULE_GROUPS})
        if unknown:
            out = Console(stderr=True) if as_json else console
            out.print(
                f"[red]错误：未知的规则组: {escape(', '.join(unknown))}。"
                f"可选规则组: {escape(', '.join(ALL_RULE_GROUPS))}[/red]"
            )
            raise typer.Exit(1)

    drc_err = 0
    drc_warn = 0
    overlaps_cnt = 0
    drc_summary: dict[str, Any] = {}
    board_name = ""
    pages_scanned: list[str] = []
    other_schematics: list[str] = []
    l1_loaded = False
    is_local_eprj3 = False
    source_path: Path | None = project_path
    proj_dir: Path | None = None
    use_attach = attach or bool(session_id)
    attached_non_local_note = False

    if not use_attach and project_path is None:
        console.print("[red]错误：请传入 .eprj3 工程路径，或使用 `--attach` 直接体检当前已打开的嘉立创 EDA 窗口。[/red]")
        raise typer.Exit(1)

    if use_attach:
        client = EdaClient()
        try:
            with client.attached_session(
                session_id=session_id,
                project_path=project_path,
                board_name=board,
                all_schematics=all_schematics,
            ) as handle:
                proj_dir = handle.project_dir
                source_path = handle.source_path
                is_local_eprj3 = handle.is_local_eprj3
                board_name = handle.identity.board_name
                pages_scanned = [p.page_name for p in handle.pages] or [handle.identity.page_name]
                other_schematics = [] if all_schematics else handle.other_schematics
                netlist, drc, overlaps = client.collect_baseline(
                    handle,
                    all_pages_overlaps=not no_page_switch,
                )
                drc_err = drc.error_count
                drc_warn = drc.warn_count
                drc_summary = drc.summary_by_rule(page_uuid_to_name=handle.page_uuid_map)
                overlaps_cnt = overlaps.overlap_count
                overlays = load_esch2_overlays(handle.project_dir) if handle.project_dir is not None else []
                l1_loaded = bool(overlays)
                attached_non_local_note = not handle.is_local_eprj3
                ir = build_ir_from_netlist(
                    netlist,
                    project_name=handle.display_name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=overlays,
                )
        except EdaCliError as exc:
            _print_cli_error(exc)
            raise typer.Exit(2) from exc
    elif project_path is not None and project_path.is_file() and project_path.suffix.lower() == ".json":
        nl = json.loads(project_path.read_text(encoding="utf-8"))
        ir = build_ir_from_netlist(nl, project_name=project_path.stem)
        pages_scanned = [ir.page_name]
    elif netlist_file is not None and project_path is not None:
        idx = resolve_project_index(project_path)
        proj_dir = idx.parent
        source_path = idx
        is_local_eprj3 = True
        nl = json.loads(netlist_file.read_text(encoding="utf-8"))
        overlays = load_esch2_overlays(idx.parent)
        l1_loaded = bool(overlays)
        ir = build_ir_from_netlist(nl, project_name=idx.parent.name, esch2_overlays=overlays)
        pages_scanned = [ir.page_name]
    elif offline and project_path is not None:
        proj_dir = project_path.parent if project_path.is_file() else project_path
        is_local_eprj3 = True
        l1_loaded = True
        ir = build_ir_from_eprj3_offline(project_path)
        pages_scanned = [ir.page_name]
    else:
        assert project_path is not None
        for w in check_path_safety(project_path):
            if not as_json:
                console.print(f"[yellow]⚠ {w}[/yellow]")
        client = EdaClient()
        with client.session(
            project_path,
            headless=headless,
            board_name=board,
            all_schematics=all_schematics,
        ) as handle:
            proj_dir = handle.project_dir
            source_path = handle.source_path
            is_local_eprj3 = handle.is_local_eprj3
            board_name = handle.identity.board_name
            pages_scanned = [p.page_name for p in handle.pages] or [handle.identity.page_name]
            other_schematics = [] if all_schematics else handle.other_schematics
            netlist, drc, overlaps = client.collect_baseline(
                handle,
                all_pages_overlaps=not no_page_switch,
            )
            drc_err = drc.error_count
            drc_warn = drc.warn_count
            drc_summary = drc.summary_by_rule(page_uuid_to_name=handle.page_uuid_map)
            overlaps_cnt = overlaps.overlap_count
            overlays = load_esch2_overlays(handle.project_dir) if handle.project_dir is not None else []
            l1_loaded = bool(overlays)
            ir = build_ir_from_netlist(
                netlist,
                project_name=handle.display_name,
                schematic_name=handle.identity.schematic_name,
                page_name=handle.identity.page_name,
                esch2_overlays=overlays,
            )

    coverage_notes = _build_coverage_notes(
        is_local_eprj3=is_local_eprj3,
        l1_metadata_loaded=l1_loaded,
        other_schematics=other_schematics,
        board_name=board_name,
        schematic_name=ir.schematic_name,
        pages_scanned=pages_scanned,
        no_page_switch=no_page_switch,
        source_path=source_path,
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
        board_name=board_name,
        pages_scanned=pages_scanned,
        other_schematics_in_project=other_schematics,
        l1_metadata_loaded=l1_loaded,
        coverage_notes=coverage_notes,
        drc_summary=drc_summary,
    )
    compiled_ops = compile_eco_plan(report) if with_plan else None

    if out_file is not None:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    if as_json:
        if with_plan and compiled_ops is not None:
            payload = {
                "audit": report.model_dump(),
                "candidate_eco_ops": [
                    {**op.model_dump(), "fingerprint": op.fingerprint, "ref_id": op.ref_id} for op in compiled_ops
                ],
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
                ptable.add_row(op.ref_id, op.rule_id, op.action_type, op.target_designator or op.target_net, op.reason)
            console.print(ptable)


@app.command()
def context(
    project_path: Path | None = typer.Argument(
        None,
        exists=True,
        help=".eprj3 工程目录、索引文件或 JLCEDA 网表 JSON（使用 --attach 时可省略）",
    ),
    attach: bool = typer.Option(
        False,
        "--attach",
        "-a",
        help="直接附着到已打开的嘉立创 EDA 窗口导出当前板子的紧凑拓扑上下文包（不关窗口）",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session",
        help="指定附着的会话 ID 或前缀（隐含 --attach）",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        help="显式指定板子名（如 v7）或原理图名；默认自动锁定当前激活板子",
    ),
    all_schematics: bool = typer.Option(
        False,
        "--all-schematics",
        help="导出工程内全部原理图（默认仅当前板子）",
    ),
    no_page_switch: bool = typer.Option(
        False,
        "--no-page-switch",
        help="禁止切页（仅采集当前激活页的重叠与文本注释，网表与 DRC 仍覆盖当前板子全页）",
    ),
    fetch_datasheets: bool = typer.Option(
        False,
        "--fetch-datasheets",
        help="自动从立创/原厂按需下载缺失的关键芯片数据手册并写入本地全局缓存",
    ),
    datasheet_cache_dir: Path | None = typer.Option(
        None,
        "--datasheet-cache-dir",
        help="自定义芯片数据手册全局缓存目录（默认 ~/.cache/schguard/datasheets）",
    ),
    headless: bool = typer.Option(True, "--headless/--gui", help="非 --attach 时是否无头模式打开工程"),
    out_file: Path | None = typer.Option(None, "--out", help="将上下文包 JSON 写入指定文件"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出至标准输出"),
) -> None:
    """导出面向宿主大模型深度硬件审查的紧凑电路拓扑包（供电树、串联载流器件、有源/无源网表、文本注释与本地手册）。"""
    use_attach = attach or bool(session_id)
    if not use_attach and project_path is None:
        console.print("[red]错误：请传入 .eprj3 / 网表 JSON 路径，或使用 `--attach` 附着已打开的嘉立创 EDA 窗口。[/red]")
        raise typer.Exit(1)

    drc = None
    overlaps = None
    page_annotations: dict[str, list[str]] = {}
    component_pages: dict[str, str] = {}
    pages_scanned: list[str] = []
    other_schematics: list[str] = []
    all_boards: list[str] = []
    page_uuid_map: dict[str, str] = {}
    datasheet_url_hints: dict[str, str] = {}
    board_name = ""
    is_local_eprj3 = False
    l1_loaded = False
    source_path: Path | None = project_path

    if use_attach:
        client = EdaClient()
        try:
            with client.attached_session(
                session_id=session_id,
                project_path=project_path,
                board_name=board,
                all_schematics=all_schematics,
            ) as handle:
                source_path = handle.source_path
                is_local_eprj3 = handle.is_local_eprj3
                board_name = handle.identity.board_name
                pages_scanned = [p.page_name for p in handle.pages] or [handle.identity.page_name]
                other_schematics = [] if all_schematics else handle.other_schematics
                all_boards = list(handle.all_boards)
                page_uuid_map = handle.page_uuid_map
                netlist, drc, overlaps, page_ctx = client.collect_context_bundle(
                    handle,
                    switch_pages=not no_page_switch,
                )
                page_annotations = page_ctx.get("page_annotations") or {}
                component_pages = page_ctx.get("component_pages") or {}
                overlays = load_esch2_overlays(handle.project_dir) if handle.project_dir is not None else []
                l1_loaded = bool(overlays)
                ir = build_ir_from_netlist(
                    netlist,
                    project_name=handle.display_name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=overlays,
                )
                if fetch_datasheets:
                    local_found = discover_nearby_datasheets(source_path)
                    missing_ids = [
                        t.lcsc_id
                        for t in collect_datasheet_targets(ir, ic_only=True, component_pages=component_pages)
                        if not t.direct_url_hint
                        and match_local_datasheet(lcsc_id=t.lcsc_id, mpn=t.mpn, local_paths=local_found) is None
                        and find_cached_datasheet(t.lcsc_id, cache_dir=datasheet_cache_dir) is None
                    ]
                    if missing_ids:
                        datasheet_url_hints = client.get_datasheet_urls_by_lcsc(handle, missing_ids)
        except EdaCliError as exc:
            _print_cli_error(exc)
            raise typer.Exit(2) from exc
    elif project_path is not None and project_path.is_file() and project_path.suffix.lower() == ".json":
        nl = json.loads(project_path.read_text(encoding="utf-8"))
        ir = build_ir_from_netlist(nl, project_name=project_path.stem)
        pages_scanned = [ir.page_name]
    else:
        assert project_path is not None
        client = EdaClient()
        try:
            with client.session(
                project_path,
                headless=headless,
                board_name=board,
                all_schematics=all_schematics,
            ) as handle:
                source_path = handle.source_path
                is_local_eprj3 = handle.is_local_eprj3
                board_name = handle.identity.board_name
                pages_scanned = [p.page_name for p in handle.pages] or [handle.identity.page_name]
                other_schematics = [] if all_schematics else handle.other_schematics
                all_boards = list(handle.all_boards)
                page_uuid_map = handle.page_uuid_map
                netlist, drc, overlaps, page_ctx = client.collect_context_bundle(
                    handle,
                    switch_pages=not no_page_switch,
                )
                page_annotations = page_ctx.get("page_annotations") or {}
                component_pages = page_ctx.get("component_pages") or {}
                overlays = load_esch2_overlays(handle.project_dir) if handle.project_dir is not None else []
                l1_loaded = bool(overlays)
                ir = build_ir_from_netlist(
                    netlist,
                    project_name=handle.display_name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=overlays,
                )
                if fetch_datasheets:
                    local_found = discover_nearby_datasheets(source_path)
                    missing_ids = [
                        t.lcsc_id
                        for t in collect_datasheet_targets(ir, ic_only=True, component_pages=component_pages)
                        if not t.direct_url_hint
                        and match_local_datasheet(lcsc_id=t.lcsc_id, mpn=t.mpn, local_paths=local_found) is None
                        and find_cached_datasheet(t.lcsc_id, cache_dir=datasheet_cache_dir) is None
                    ]
                    if missing_ids:
                        datasheet_url_hints = client.get_datasheet_urls_by_lcsc(handle, missing_ids)
        except EdaCliError as exc:
            _print_cli_error(exc)
            raise typer.Exit(2) from exc

    coverage_notes = _build_coverage_notes(
        is_local_eprj3=is_local_eprj3,
        l1_metadata_loaded=l1_loaded,
        other_schematics=other_schematics,
        board_name=board_name,
        schematic_name=ir.schematic_name,
        pages_scanned=pages_scanned,
        no_page_switch=no_page_switch,
        source_path=source_path,
    )

    pack = build_schematic_context(
        ir,
        board_name=board_name,
        drc_report=drc,
        overlaps=overlaps,
        page_annotations=page_annotations,
        component_pages=component_pages,
        pages_scanned=pages_scanned,
        other_schematics=other_schematics,
        all_boards=all_boards,
        is_local_eprj3=is_local_eprj3,
        source_path=source_path,
        l1_metadata_loaded=l1_loaded,
        coverage_notes=coverage_notes,
        page_uuid_to_name=page_uuid_map,
        datasheet_cache_dir=datasheet_cache_dir,
        fetch_datasheets=fetch_datasheets,
        datasheet_url_hints=datasheet_url_hints,
    )
    rendered_json = pack.model_dump_json(indent=2)

    if out_file is not None:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(rendered_json, encoding="utf-8")

    if as_json:
        typer.echo(rendered_json)
    else:
        table = Table(title=f"SchGuard-AI 电路深度审查上下文包 · {ir.project_name or 'Schematic'}")
        table.add_column("模块", style="cyan")
        table.add_column("统计 / 内容", style="white")
        board_prefix = f"{board_name} / " if board_name else ""
        table.add_row("板子 / 原理图 / 图页", f"{board_prefix}{ir.schematic_name} ({', '.join(pages_scanned)})")
        if other_schematics:
            table.add_row("已跳过其他原理图", ", ".join(other_schematics))
        table.add_row("电源/地轨数量", str(len(pack.power_rails)))
        table.add_row("电源干路串联器件", str(len(pack.power_path_series_elements)))
        table.add_row("有源/非阻容器件", str(len(pack.active_components)))
        table.add_row("阻容连接表项", str(len(pack.passive_connections)))
        table.add_row("单引脚悬空网", str(len(pack.single_pin_nets)))
        table.add_row("页内文本注释页数", str(len(pack.page_annotations)))
        table.add_row("本地自动发现手册", str(len(pack.local_datasheets)))
        table.add_row("全局缓存命中手册", str(len(pack.cached_datasheets)))
        table.add_row("缺失关键 IC 手册", str(len(pack.missing_ic_datasheets)))
        table.add_row("JSON 紧凑体积", f"{len(rendered_json.encode('utf-8')) / 1024:.1f} KB")
        console.print(table)
        if pack.missing_ic_datasheets and not fetch_datasheets:
            sample_ids = " ".join(item["lcsc_id"] for item in pack.missing_ic_datasheets[:4] if item.get("lcsc_id"))
            console.print(
                f"[dim]提示：如需按需拉取缺失芯片手册，可运行 `schguard datasheet fetch {sample_ids}` 或加 `--fetch-datasheets`。[/dim]"
            )
        if out_file is not None:
            console.print(f"[green]✓ 上下文包已写入：{out_file}[/green]")
        else:
            console.print("[dim]提示：添加 `--json` 或 `--out context.json` 导出完整拓扑包供深度电路审查。[/dim]")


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

    if rep.window_state_stale:
        console.print(Panel(escape(WINDOW_STALE_WARNING), title="[bold red]窗口与磁盘不一致[/bold red]", border_style="red"))

    if rep.gates:
        gtable = Table(title="四重确定性质量闸门")
        gtable.add_column("闸门", style="magenta")
        gtable.add_column("状态", no_wrap=True)
        gtable.add_column("详情")
        for g in rep.gates:
            gtable.add_row(g.gate_id, "[green]PASS[/green]" if g.passed else "[red]FAIL[/red]", g.detail)
        console.print(gtable)


_FixBaseline = tuple[SchematicIR, AuditReport, DrcReport, OverlapReport]


def _audit_for_approval(
    eda: EdaClient,
    handle: SessionHandle,
    project_dir: Path,
    *,
    project_name: str,
    locked_components: list[str],
    locked_nets: list[str],
    store: ChipKnowledgeStore,
) -> _FixBaseline:
    """Collect the baseline and audit that `--approve-op` selection is matched against."""
    nl, drc, ov = eda.collect_baseline(handle)
    overlays = load_esch2_overlays(project_dir)
    ir = build_ir_from_netlist(
        nl,
        project_name=project_name,
        schematic_name=handle.identity.schematic_name,
        page_name=handle.identity.page_name,
        esch2_overlays=overlays,
    )
    audit = run_audit(
        ir,
        locked_components=locked_components,
        locked_nets=locked_nets,
        knowledge_store=store,
        drc_errors=drc.error_count,
        drc_warnings=drc.warn_count,
        overlap_count=ov.overlap_count,
    )
    return ir, audit, drc, ov


_APPROVE_OP_FORMS = "`ECO-01@1a2b3c4d`（编号加指纹）、`1a2b3c4d`（仅指纹）或 `ECO-01`（仅编号）"
_OP_NUMBER_RE = re.compile(r"^ECO-\d+$")
_OP_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{8}$")


def _parse_approve_op(raw: str) -> tuple[str, str] | None:
    """Split an `--approve-op` token into `(number, fingerprint)`.

    One half may be omitted (`ECO-01` or `1a2b3c4d`), but when `@` is present both are required: a token
    with a missing half is most likely an ID that got truncated on the way in, so it is rejected.

    Returns None when the token is not one of the accepted forms.
    """
    number, separator, fingerprint = (part.strip() for part in raw.strip().partition("@"))
    if not separator:
        # Without `@` the token is on its own: a plan number or a fingerprint, whichever shape it has.
        if _OP_NUMBER_RE.fullmatch(number.upper()):
            return number.upper(), ""
        return ("", number.lower()) if _OP_FINGERPRINT_RE.fullmatch(number.lower()) else None
    number, fingerprint = number.upper(), fingerprint.lower()
    if not (number and fingerprint):
        return None
    if not (_OP_NUMBER_RE.fullmatch(number) and _OP_FINGERPRINT_RE.fullmatch(fingerprint)):
        return None
    return number, fingerprint


def _describe_approve_op_mismatch(ops: list[EcoOperation], number: str, fingerprint: str) -> str:
    """Explain why a well-formed token matched nothing in the current plan."""
    if number:
        current = next((op for op in ops if op.op_id == number), None)
        if current is None:
            return f"当前计划中没有 {number}。"
        return f"{number} 的内容与批准时不一致（当前为 {current.ref_id}），工程可能在 check 之后被改动过。"
    return f"当前计划中没有指纹为 {fingerprint} 的操作。"


def _print_approve_op_plan(ops: list[EcoOperation], *, as_json: bool) -> None:
    """List the IDs that could be approved right now, so the caller can pick a valid one."""
    out = Console(stderr=True) if as_json else console
    if not ops:
        out.print("当前计划没有可自动执行的操作。")
        return
    out.print("当前计划可审批的操作 ID（由 `schguard check <工程> --with-plan` 输出）：")
    for op in ops:
        target = op.target_designator or op.target_net or "-"
        out.print(f"  - {escape(op.ref_id)}  {escape(op.rule_id)}  {escape(op.action_type)}  {escape(target)}")


def _check_approve_op_syntax(approve_op: list[str], *, as_json: bool) -> None:
    """Reject malformed `--approve-op` tokens before any EDA session is opened."""
    malformed = [token for token in approve_op if token.strip() and _parse_approve_op(token) is None]
    if not malformed:
        return
    out = Console(stderr=True) if as_json else console
    out.print("[red]错误：以下 --approve-op 的格式无效：[/red]")
    for token in malformed:
        out.print(f"  - {escape(token)}")
    out.print(f"[red]可接受的写法：{_APPROVE_OP_FORMS}。[/red]")
    raise typer.Exit(1)


def _select_approved_ops(ops: list[EcoOperation], approve_op: list[str], *, as_json: bool) -> list[EcoOperation]:
    """Resolve `--approve-op` tokens against the plan compiled from the project as it is right now.

    - `ECO-01@1a2b3c4d`: number and fingerprint must both match.
    - `1a2b3c4d`: selects every operation with that content.
    - `ECO-01`: accepted outside `--json` with a warning; `--json` consumers cannot read the warning,
      so for them it counts as unmatched.
    If any token matches nothing, nothing is selected and the command exits with code 1.
    """
    selected: set[int] = set()
    problems: list[str] = []
    bare_numbers: list[str] = []
    for raw in approve_op:
        token = raw.strip()
        if not token:
            continue
        parsed = _parse_approve_op(token)
        if parsed is None:
            problems.append(f"`{token}` 不是有效的操作 ID，应为 {_APPROVE_OP_FORMS}。")
            continue
        number, fingerprint = parsed
        hits = [
            index
            for index, op in enumerate(ops)
            if (not number or op.op_id == number) and (not fingerprint or op.fingerprint == fingerprint)
        ]
        if not hits:
            problems.append(f"`{token}`：{_describe_approve_op_mismatch(ops, number, fingerprint)}")
        elif number and not fingerprint and as_json:
            problems.append(f"`{token}`：--json 模式要求带内容指纹的 ID（当前为 {ops[hits[0]].ref_id}）。")
        else:
            if number and not fingerprint:
                bare_numbers.append(number)
            selected.update(hits)

    if problems:
        out = Console(stderr=True) if as_json else console
        out.print("[yellow]✗ 以下 --approve-op 没有匹配到当前计划的操作，未执行任何改版：[/yellow]")
        for problem in problems:
            out.print(f"  - {escape(problem)}")
        _print_approve_op_plan(ops, as_json=as_json)
        raise typer.Exit(1)

    if bare_numbers:
        console.print(
            "[yellow]⚠ --approve-op "
            + escape(", ".join(bare_numbers))
            + " 未带内容指纹：如果工程在 check 之后有改动，执行的可能是另一项操作。"
            "请改用 `ECO-01@<指纹>` 形式的 ID。[/yellow]"
        )
    return [ops[index] for index in sorted(selected)]


def _run_fix(
    eda: EdaClient,
    target_idx: Path,
    *,
    approve_op: list[str],
    lock_component: list[str],
    lock_net: list[str],
    report_dir: Path | None,
    headless: bool,
    screenshots: bool,
    simulate_fault: bool,
    live_handle: SessionHandle | None = None,
    as_json: bool = False,
) -> tuple[EcoExecutionReport, Path]:
    """Run exactly one ECO transaction on `target_idx` and return `(report, report_dir)`.

    All `fix` modes converge here:
    - `live_handle` set: modify the attached window's project in place and reuse that window's session.
    - `approve_op` set without `live_handle`: open a CLI session on the target, audit it, and run only the approved operations.
    - otherwise: let the executor open (and close) its own session.
    """
    proj_dir = target_idx.parent
    out_dir = report_dir or (proj_dir.parent / f".schguard_reports_{proj_dir.name}")
    store = _build_knowledge_store(proj_dir)

    baseline: _FixBaseline | None = None
    session_ctx: AbstractContextManager[SessionHandle | None] = nullcontext(None)
    run_headless = headless
    if live_handle is not None:
        run_headless = live_handle.headless
        if approve_op:
            # Flush pending canvas edits before reading the baseline the approval is matched against.
            eda.save_and_sync(live_handle)
    elif approve_op:
        session_ctx = eda.session(target_idx, headless=headless)

    with session_ctx as cli_handle:
        selected_ops: list[EcoOperation] | None = None
        if approve_op:
            assert (live_handle or cli_handle) is not None
            baseline = _audit_for_approval(
                eda,
                live_handle or cli_handle,  # type: ignore[arg-type]
                proj_dir,
                project_name=live_handle.display_name if live_handle is not None else proj_dir.name,
                locked_components=lock_component,
                locked_nets=lock_net,
                store=store,
            )
            # Selection happens against the project as it is now, so a stale approval cannot match.
            selected_ops = _select_approved_ops(compile_eco_plan(baseline[1]), approve_op, as_json=as_json)
        result = execute_eco_transaction(
            target_idx,
            operations=selected_ops,
            locked_components=lock_component,
            locked_nets=lock_net,
            knowledge_store=store,
            headless=run_headless,
            export_screenshots=screenshots,
            report_dir=out_dir,
            simulate_fault=simulate_fault,
            client=eda,
            existing_handle=live_handle or cli_handle,
            precomputed_baseline=baseline,
        )
        return result, out_dir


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
        help=(
            "仅执行指定操作（推荐传入 `schguard check --with-plan` 输出的 `ECO-01@指纹`，可多次传入；"
            "只写 ECO-01 时会警告；ID 与当前计划不匹配时报错退出且不执行。省略则执行全部合规候选）"
        ),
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
    _check_approve_op_syntax(approve_op, as_json=as_json)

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
                    result, out_dir = _run_fix(
                        eda,
                        target_idx,
                        approve_op=approve_op,
                        lock_component=lock_component,
                        lock_net=lock_net,
                        report_dir=report_dir,
                        headless=headless,
                        screenshots=screenshots,
                        simulate_fault=simulate_fault,
                        as_json=as_json,
                    )
                else:
                    result, out_dir = _run_fix(
                        eda,
                        live_handle.project_index,  # type: ignore[arg-type]
                        approve_op=approve_op,
                        lock_component=lock_component,
                        lock_net=lock_net,
                        report_dir=report_dir,
                        headless=headless,
                        screenshots=screenshots,
                        simulate_fault=simulate_fault,
                        live_handle=live_handle,
                        as_json=as_json,
                    )
        except EdaCliError as exc:
            _print_cli_error(exc)
            raise typer.Exit(2) from exc
    else:
        assert project_path is not None
        target_idx = _prepare_target_project(project_path, output_dir)
        result, out_dir = _run_fix(
            eda,
            target_idx,
            approve_op=approve_op,
            lock_component=lock_component,
            lock_net=lock_net,
            report_dir=report_dir,
            headless=headless,
            screenshots=screenshots,
            simulate_fault=simulate_fault,
            as_json=as_json,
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
    try:
        with LlmClient(cfg) as llm:
            card, resp = learn_chip_spec_card(comp, datasheet_path, llm, cache_dir=cache_dir)
    except ValueError as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(card.model_dump_json(indent=2))
        return
    table = Table(title=f"ChipSpecCard 抽取结果 · {card.mpn} ({resp.model_reported})")
    table.add_column("字段", style="cyan")
    table.add_column("数值 / 证据")
    table.add_row("基准电压 Vref", f"{card.vref_v} V" if card.vref_v is not None else "-")
    table.add_row("反馈公式", escape(card.vref_formula) or "-")
    table.add_row("供电范围", f"{card.vin_min_v}V ~ {card.vin_max_v}V" if card.vin_min_v or card.vin_max_v else "-")
    table.add_row("最小压差 Dropout", f"{card.dropout_v} V" if card.dropout_v is not None else "-")
    table.add_row("5V 耐压 IO", str(card.io_5v_tolerant) if card.io_5v_tolerant is not None else "-")
    table.add_row("BOOT 引脚", ", ".join(card.boot_pins) or "-")
    for idx, ev in enumerate(card.evidence, start=1):
        how = _EVIDENCE_MATCH_LABELS.get(ev.match or "", "")
        table.add_row(
            f"原文引证 #{idx}",
            f"[Page {ev.page or '?'}] {escape(ev.quote)}" + (f" [dim]({how})[/dim]" if how else ""),
        )
    for note in card.verification_notes:
        console.print(f"[yellow]注意：{escape(note)}[/yellow]")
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
    fetch_datasheets: bool = typer.Option(
        False,
        "--fetch-datasheets",
        help="遇到未知关键芯片且本地/缓存无手册时，自动从立创/原厂按需下载 PDF 供现场学习",
    ),
    datasheet_cache_dir: Path | None = typer.Option(
        None,
        "--datasheet-cache-dir",
        help="自定义芯片数据手册全局缓存目录（默认 ~/.cache/schguard/datasheets）",
    ),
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
                fetch_datasheets=fetch_datasheets,
                datasheet_cache_dir=datasheet_cache_dir,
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
                fetch_datasheets=fetch_datasheets,
                datasheet_cache_dir=datasheet_cache_dir,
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
                fetch_datasheets=fetch_datasheets,
                datasheet_cache_dir=datasheet_cache_dir,
                headless=headless,
                export_screenshots=screenshots,
                report_dir=report_dir,
                simulate_fault=simulate_fault,
                dry_run_override=dry_run,
            )
    except EdaCliError as exc:
        _print_cli_error(exc)
        raise typer.Exit(2) from exc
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
    if res.eco_report is not None and res.eco_report.window_state_stale:
        console.print(Panel(escape(WINDOW_STALE_WARNING), title="[bold red]窗口与磁盘不一致[/bold red]", border_style="red"))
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
        help="额外纳入 case05_unknown_ic_datasheet 及其反事实变体 case05_counterfactual（验证模型按需读手册，而不是照搬记忆中的数值）",
    ),
    skip_missing_keys: bool = typer.Option(
        True,
        "--skip-missing-keys/--fail-missing-keys",
        help="跳过未配置环境变量 API Key 的厂商",
    ),
    screenshots: bool = typer.Option(False, "--screenshots/--no-screenshots", help="矩阵评测时是否导出前后 PNG 截图"),
) -> None:
    """使用同一代码版本与同一组测试样例，批量实测多厂商模型兼容性并生成赛事标准报告。"""
    from schguard.bench import (
        ALL_BENCH_CASES,
        CASE05_COUNTERFACTUAL_BENCH_CASE,
        CASE05_DATASHEET_BENCH_CASE,
        CASE06_DATASHEET_BENCH_CASE,
        DEFAULT_BENCH_CASES,
        load_providers_from_yaml,
        render_compatibility_markdown,
        run_benchmark_matrix,
    )

    _load_dotenv_if_present()
    provider_list = load_providers_from_yaml(config)
    if only_vendor:
        wanted = {v.strip().lower() for v in only_vendor}
        provider_list = [p for p in provider_list if p.vendor.lower() in wanted]

    cases = list(DEFAULT_BENCH_CASES)
    if include_datasheet_case:
        cases.extend([CASE05_DATASHEET_BENCH_CASE, CASE05_COUNTERFACTUAL_BENCH_CASE, CASE06_DATASHEET_BENCH_CASE])
    if only_case:
        wanted_c = {c.strip() for c in only_case}
        cases = [c for c in ALL_BENCH_CASES.values() if c.case_id in wanted_c]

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


@datasheet_app.command("fetch")
def datasheet_fetch(
    lcsc_ids: list[str] | None = typer.Argument(
        None,
        help="要拉取的立创编号列表（如 C511310 C19271988）；使用 --attach 或 --project 时可省略",
    ),
    project_path: Path | None = typer.Option(
        None,
        "--project",
        "-p",
        exists=True,
        help="从本地 .eprj3 工程或网表 JSON 自动提取器件并拉取缺失手册",
    ),
    attach: bool = typer.Option(
        False,
        "--attach",
        "-a",
        help="附着已打开的嘉立创 EDA 窗口，提取当前板子关键 IC 并按需补全缺失手册（零切页、不关窗口）",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session",
        help="指定附着的会话 ID 或前缀（隐含 --attach）",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        help="显式指定板子名（如 v7）或原理图名；默认锁定当前激活板子",
    ),
    all_schematics: bool = typer.Option(
        False,
        "--all-schematics",
        help="跨整个工程提取全部原理图器件（默认仅当前板子）",
    ),
    ic_only: bool = typer.Option(
        True,
        "--ic-only/--all-parts",
        help="从工程/窗口提取时仅拉取关键芯片（IC/MCU/稳压/运放/充电/光耦），跳过阻容接插件",
    ),
    cache_dir: Path | None = typer.Option(
        None,
        "--cache-dir",
        help="自定义全局数据手册缓存目录（默认 ~/.cache/schguard/datasheets）",
    ),
    out_dir: Path | None = typer.Option(
        None,
        "--out-dir",
        "-o",
        help="同时将命中的 PDF 复制到指定目录（例如 ./datasheets）",
    ),
    force: bool = typer.Option(False, "--force", help="忽略本地与全局缓存，强制重新从远端下载"),
    offline: bool = typer.Option(False, "--offline", help="仅检查本地与全局缓存，不发起任何远端请求"),
    headless: bool = typer.Option(True, "--headless/--gui", help="从本地 .eprj3 提取时是否使用无头模式"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """按立创编号或当前原理图板级器件，执行三级解析（本地目录 -> 全局缓存 -> 原厂/LCSC 直链 PDF）。"""
    use_attach = attach or bool(session_id)
    explicit_ids = [raw.strip() for raw in (lcsc_ids or []) if raw.strip()]
    if not explicit_ids and not use_attach and project_path is None:
        console.print(
            "[red]错误：请传入至少一个立创编号（如 `schguard datasheet fetch C511310`），"
            "或使用 `--attach` / `--project` 从当前原理图自动提取关键芯片。[/red]"
        )
        raise typer.Exit(1)

    targets: list[DatasheetTarget] = []
    local_paths: list[str] = []
    effective_cache = cache_dir if cache_dir is not None else default_datasheet_cache_dir()

    if use_attach or project_path is not None:
        source_path: Path | None = project_path
        url_hints: dict[str, str] = {}
        ir = None
        if use_attach:
            client = EdaClient()
            try:
                with client.attached_session(
                    session_id=session_id,
                    project_path=project_path,
                    board_name=board,
                    all_schematics=all_schematics,
                ) as handle:
                    source_path = handle.source_path
                    local_paths = discover_nearby_datasheets(source_path)
                    nl = client.get_netlist(handle)
                    overlays = load_esch2_overlays(handle.project_dir) if handle.project_dir is not None else []
                    ir = build_ir_from_netlist(
                        nl,
                        project_name=handle.display_name,
                        schematic_name=handle.identity.schematic_name,
                        page_name=handle.identity.page_name,
                        esch2_overlays=overlays,
                    )
                    board_targets = collect_datasheet_targets(ir, ic_only=ic_only)
                    if explicit_ids:
                        wanted_set = {normalize_lcsc_id(x) or x.upper() for x in explicit_ids}
                        by_id = {t.lcsc_id: t for t in board_targets}
                        targets = [by_id.get(cid, DatasheetTarget(lcsc_id=cid)) for cid in wanted_set]
                    else:
                        targets = board_targets
                    if not offline:
                        need_hints = [
                            t.lcsc_id
                            for t in targets
                            if normalize_lcsc_id(t.lcsc_id)
                            and not t.direct_url_hint
                            and (
                                force
                                or (
                                    match_local_datasheet(lcsc_id=t.lcsc_id, mpn=t.mpn, local_paths=local_paths) is None
                                    and find_cached_datasheet(t.lcsc_id, cache_dir=effective_cache) is None
                                )
                            )
                        ]
                        if need_hints:
                            url_hints = client.get_datasheet_urls_by_lcsc(handle, need_hints)
            except EdaCliError as exc:
                _print_cli_error(exc)
                raise typer.Exit(2) from exc
        else:
            assert project_path is not None
            local_paths = discover_nearby_datasheets(project_path)
            if project_path.is_file() and project_path.suffix.lower() == ".json":
                nl = json.loads(project_path.read_text(encoding="utf-8"))
                ir = build_ir_from_netlist(nl, project_name=project_path.stem)
            else:
                ir = build_ir_from_eprj3_offline(project_path)
            board_targets = collect_datasheet_targets(ir, ic_only=ic_only)
            if explicit_ids:
                wanted_set = {normalize_lcsc_id(x) or x.upper() for x in explicit_ids}
                by_id = {t.lcsc_id: t for t in board_targets}
                targets = [by_id.get(cid, DatasheetTarget(lcsc_id=cid)) for cid in wanted_set]
            else:
                targets = board_targets

        for tgt in targets:
            cid = normalize_lcsc_id(tgt.lcsc_id)
            if cid and not tgt.direct_url_hint and cid in url_hints:
                tgt.direct_url_hint = url_hints[cid]
    else:
        targets = [DatasheetTarget(lcsc_id=raw) for raw in explicit_ids]

    results = fetch_datasheets_batch(
        targets,
        local_paths=local_paths,
        cache_dir=effective_cache,
        out_dir=out_dir,
        force=force,
        offline=offline,
    )

    if as_json:
        payload = {
            "cache_dir": str(effective_cache),
            "count": len(results),
            "downloaded": sum(1 for r in results if r.status == "downloaded"),
            "cache_hit": sum(1 for r in results if r.status == "cache_hit"),
            "local_hit": sum(1 for r in results if r.status == "local_hit"),
            "failed": sum(1 for r in results if r.status in {"failed", "invalid_id", "missing_offline"}),
            "results": [r.model_dump() for r in results],
        }
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not results:
        console.print("[yellow]未发现需要拉取的关键芯片 LCSC 编号（可加 `--all-parts` 放宽过滤范围）。[/yellow]")
        return

    table = Table(title=f"SchGuard-AI 芯片数据手册三级解析结果 · 缓存目录 {effective_cache}")
    table.add_column("LCSC", style="cyan", no_wrap=True)
    table.add_column("位号", overflow="fold")
    table.add_column("型号", overflow="fold")
    table.add_column("状态", no_wrap=True)
    table.add_column("体积", justify="right", no_wrap=True)
    table.add_column("路径 / 说明", overflow="fold")

    status_fmt = {
        "local_hit": "[green]本地命中[/green]",
        "cache_hit": "[cyan]缓存命中[/cyan]",
        "downloaded": "[bold green]已下载[/bold green]",
        "missing_offline": "[yellow]离线缺失[/yellow]",
        "invalid_id": "[red]编号无效[/red]",
        "failed": "[red]获取失败[/red]",
    }
    for r in results:
        size_str = f"{r.size_bytes / 1024:.0f} KB" if r.size_bytes > 0 else "-"
        detail = r.path if r.path else r.error
        table.add_row(
            r.lcsc_id,
            ",".join(r.designators) or "-",
            r.mpn or "-",
            status_fmt.get(r.status, r.status),
            size_str,
            detail,
        )
    console.print(table)


@datasheet_app.command("cache")
def datasheet_cache(
    cache_dir: Path | None = typer.Option(
        None,
        "--cache-dir",
        help="自定义全局数据手册缓存目录（默认 ~/.cache/schguard/datasheets）",
    ),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """查看本地全局芯片数据手册缓存清单与占用空间。"""
    effective_cache = cache_dir if cache_dir is not None else default_datasheet_cache_dir()
    items = list_cached_datasheets(effective_cache)
    total_bytes = sum(int(item.get("size_bytes") or 0) for item in items)

    if as_json:
        payload = {
            "cache_dir": str(effective_cache),
            "exists": effective_cache.is_dir(),
            "count": len(items),
            "total_bytes": total_bytes,
            "items": items,
        }
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not items:
        console.print(f"[yellow]全局数据手册缓存目录暂无有效 PDF：{effective_cache}[/yellow]")
        console.print("[dim]提示：运行 `schguard datasheet fetch C511310` 或 `schguard datasheet fetch --attach` 即可按需下载并缓存。[/dim]")
        return

    table = Table(
        title=f"SchGuard-AI 全局数据手册缓存 ({len(items)} 份, {total_bytes / (1024 * 1024):.2f} MB) · {effective_cache}"
    )
    table.add_column("LCSC", style="cyan", no_wrap=True)
    table.add_column("型号", style="white", overflow="fold")
    table.add_column("体积", justify="right", no_wrap=True)
    table.add_column("本地路径", style="dim", overflow="fold")
    for item in items:
        size_kb = int(item.get("size_bytes") or 0) / 1024
        table.add_row(
            str(item.get("lcsc_id") or "-"),
            str(item.get("mpn") or "-"),
            f"{size_kb:.0f} KB",
            str(item.get("path") or ""),
        )
    console.print(table)


def _print_clarify_draft(step: Any, session: Any) -> None:
    """Render the current understood requirements + candidate component choices."""
    from schguard.synth import summarize_spec_selection

    understood = list(step.turn.understood or session.understood or [])
    assumptions = list(step.turn.assumptions or [])
    if understood or assumptions:
        lines: list[str] = []
        if understood:
            lines.append("[bold]已理解需求[/bold]")
            lines.extend(f"  • {escape(str(x))}" for x in understood[:6])
        if assumptions:
            lines.append("[bold]当前默认假设[/bold]")
            lines.extend(f"  • {escape(str(x))}" for x in assumptions[:8])
        console.print(
            Panel(
                "\n".join(lines),
                title=f"SchGuard-AI 需求澄清 · 第 {step.round_index} 轮",
                border_style="cyan",
            )
        )
    selection = list(step.turn.selection or [])
    if not selection and step.spec is not None:
        selection = summarize_spec_selection(step.spec)
    if selection:
        tbl = Table(title="当前候选选型")
        tbl.add_column("模块", style="cyan", no_wrap=True)
        tbl.add_column("功能块", overflow="fold")
        tbl.add_column("主器件", overflow="fold")
        tbl.add_column("说明", overflow="fold")
        for row in selection:
            part = row.primary_lcsc or ""
            if row.mpn:
                part = f"{part} ({row.mpn})" if part else row.mpn
            if row.part_query and row.part_query not in part:
                part = f"{part} / {row.part_query}" if part else row.part_query
            tbl.add_row(row.block_id or "-", row.kind or "-", part or "-", row.reason or "-")
        console.print(tbl)


def _ask_clarify_questions(step: Any, session: Any, llm_client: LlmClient) -> Any:
    """Interactively ask one question batch; returns the next ClarifyStep."""
    from schguard.synth import resolve_answer_choice

    answers: list[Any] = []
    use_defaults = False
    for idx, question in enumerate(step.questions, 1):
        title = f"问题 {idx}/{len(step.questions)} · {question.header or '选型决策'} · {question.id}"
        console.print(Panel(escape(question.question or question.header or question.id), title=escape(title), border_style="blue"))
        if question.options:
            opt_tbl = Table(show_header=True, header_style="bold")
            opt_tbl.add_column("#", justify="right", no_wrap=True)
            opt_tbl.add_column("选项", overflow="fold")
            opt_tbl.add_column("推荐", no_wrap=True)
            opt_tbl.add_column("影响/说明", overflow="fold")
            for oi, opt in enumerate(question.options, 1):
                opt_tbl.add_row(
                    str(oi),
                    escape(opt.label),
                    "[bold green]推荐[/bold green]" if opt.recommended else "",
                    escape(opt.impact or "-"),
                )
            console.print(opt_tbl)
        try:
            raw = typer.prompt(
                "请输入编号/自定义回答（直接回车采用推荐，输入 d 表示其余全部按推荐默认）",
                default="",
                show_default=False,
            )
        except (EOFError, KeyboardInterrupt, typer.Abort):
            console.print("[yellow]未读取到输入，剩余问题自动采用推荐默认方案。[/yellow]")
            use_defaults = True
            break
        if raw.strip().lower() in {"d", "default", "默认", "全部默认", "全部按推荐", "全部按默认"}:
            use_defaults = True
            break
        answers.append(resolve_answer_choice(question, raw))
    if use_defaults:
        if answers:
            session.record_answers(answers)
        return session.accept_defaults(llm_client)
    return session.submit_answers(llm_client, answers)


def _print_clarify_confirmation(step: Any, session: Any) -> None:
    """Render the final selection confirmation sheet and assumptions."""
    from schguard.synth import summarize_spec_selection

    selection = list(step.turn.selection or [])
    if step.spec is not None:
        # Always show what will actually be compiled (spec is the source of truth).
        canonical = summarize_spec_selection(step.spec)
        if canonical:
            selection = canonical
    tbl = Table(title="选型确认单（确认后将按此无坐标方案生成/校验原理图）")
    tbl.add_column("模块", style="cyan", no_wrap=True)
    tbl.add_column("功能块", overflow="fold")
    tbl.add_column("主器件", overflow="fold")
    tbl.add_column("关键参数", overflow="fold")
    for row in selection:
        part = row.primary_lcsc or ""
        if row.mpn:
            part = f"{part} ({row.mpn})" if part and row.mpn != row.primary_lcsc else (row.mpn or part)
        if row.part_query and row.part_query not in part:
            part = f"{part} / {row.part_query}" if part else row.part_query
        params_txt = ", ".join(
            f"{k}={v}" for k, v in row.key_params.items() if v not in ("", None, [], {}, False)
        )
        tbl.add_row(row.block_id or "-", row.kind or "-", part or "-", params_txt or "-")
    console.print(tbl)

    assumptions = list(session.assumptions or (step.turn.assumptions if step.turn else []) or [])
    if assumptions:
        console.print(
            Panel(
                "\n".join(f"• {escape(str(a))}" for a in assumptions),
                title="采用的推荐默认/假设（未逐项询问）",
                border_style="yellow",
            )
        )
    if step.preflight is not None and step.preflight.auto_completions:
        console.print(
            Panel(
                "\n".join(f"• {escape(str(a))}" for a in step.preflight.auto_completions),
                title="离线预检自动补全决策",
                border_style="dim",
            )
        )
    for note in step.notes:
        console.print(f"[dim]{escape(note)}[/dim]")


def _run_synth_clarify(
    prompt: str,
    llm_client: LlmClient,
    *,
    existing_ir: SchematicIR | None,
    project_name: str,
    target_page: str,
    max_rounds: int,
    interactive: bool,
    auto_defaults: bool,
    quiet: bool = False,
) -> Any:
    """Run the bounded wish clarification loop and return the confirmed BoardSynthesisSpec."""
    from schguard.synth import (
        WishInterviewSession,
        default_answer_for_question,
    )

    session = WishInterviewSession(
        prompt,
        project_name=project_name,
        target_page=target_page,
        existing_ir=existing_ir,
        max_rounds=max_rounds,
    )
    if auto_defaults:
        step = session.converge_with_defaults(llm_client)
    else:
        step = session.start(llm_client)

    max_loops = max(3, max_rounds + 4)
    for _ in range(max_loops):
        if step.phase == "questions":
            if interactive:
                if not quiet:
                    _print_clarify_draft(step, session)
                step = _ask_clarify_questions(step, session, llm_client)
            else:
                answers = [default_answer_for_question(q) for q in step.questions]
                step = session.submit_answers(llm_client, answers)
            continue
        if step.phase == "confirm":
            if not quiet:
                _print_clarify_confirmation(step, session)
            if not interactive:
                spec = step.spec or session.draft_spec
                if spec is None:
                    raise EdaCliError("澄清会话未生成可编译方案。", code="SYNTH_CLARIFY_NO_SPEC")
                return spec
            try:
                confirmed = typer.confirm("确认按以上选型方案生成原理图吗？", default=True)
            except (EOFError, KeyboardInterrupt, typer.Abort):
                confirmed = True
            if confirmed:
                spec = step.spec or session.draft_spec
                if spec is None:
                    raise EdaCliError("澄清会话未生成可编译方案。", code="SYNTH_CLARIFY_NO_SPEC")
                return spec
            try:
                feedback = typer.prompt("请输入修改意见（例如：MCU 换成 STM32F103）", default="", show_default=False)
            except (EOFError, KeyboardInterrupt, typer.Abort):
                spec = step.spec or session.draft_spec
                if spec is None:
                    raise EdaCliError(
                        "澄清会话未生成可编译方案。", code="SYNTH_CLARIFY_NO_SPEC"
                    ) from None
                return spec
            if not feedback.strip():
                continue
            step = session.revise(llm_client, feedback)
            continue
        # phase == "refused": fall through with the last candidate spec so offline preflight reports reasons
        spec = step.spec or session.draft_spec
        if spec is None:
            raise EdaCliError("澄清会话未能收敛出可行方案且没有候选摘要。", code="SYNTH_CLARIFY_REFUSED")
        return spec
    raise EdaCliError("多轮需求澄清超过安全轮数上限仍未收敛，已停止。", code="SYNTH_CLARIFY_MAX_LOOPS")


@app.command()
def synth(
    spec_file: Path | None = typer.Option(
        None,
        "--spec",
        help="声明式无坐标 BoardSynthesisSpec (.json/.yaml) 文件路径（免额外 API Key 确定性编译）",
    ),
    prompt: str = typer.Option(
        "",
        "--prompt",
        "-p",
        help="自然语言许愿需求（由 LLM 规划为无坐标 DSL 再交由确定性编译器合成与 5 重闸门验真）",
    ),
    interview: bool = typer.Option(
        False,
        "--interview",
        help="使用多轮问答澄清模糊需求并收敛元件选型（TTY 下 --prompt 默认自动开启）",
    ),
    no_interview: bool = typer.Option(
        False,
        "--no-interview",
        help="禁用多轮需求澄清问答，保持一次性规划生成",
    ),
    max_rounds: int = typer.Option(
        4,
        "--max-rounds",
        min=1,
        max=10,
        help="多轮需求澄清最多提问轮数（到达上限自动采用推荐默认值收敛）",
    ),
    accept_defaults: bool = typer.Option(
        False,
        "--accept-defaults",
        help="不进行人工问答，直接要求模型采用推荐默认器件/参数收敛选型",
    ),
    output_dir: Path | None = typer.Option(
        None,
        "--output-dir",
        "-o",
        help="从零创建新 .eprj3 工程的输出目录（安全空目录或 SchGuard 已有输出目录）",
    ),
    project: Path | None = typer.Option(
        None,
        "--project",
        help="增量合成目标本地 .eprj3 工程路径（配合 --output-dir 可先克隆副本再合成）",
    ),
    attach: bool = typer.Option(
        False,
        "--attach",
        help="附着当前打开的嘉立创 EDA 本地 .eprj3 窗口增量合成新功能模块/图页",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session",
        help="配合 --attach 指定目标窗口 sessionId（支持前缀匹配）",
    ),
    board_name: str | None = typer.Option(
        None,
        "--board",
        help="多板工程下指定目标板子或原理图名称",
    ),
    new_page: str | None = typer.Option(
        None,
        "--new-page",
        help="在增量工程中新建并命名原理图页用于存放合成模块（如 3.3V电源模块）；从零合成时按页内容自动生成中文页名",
    ),
    project_name: str = typer.Option(
        "schguard_board",
        "--name",
        help="使用 --prompt 从零合成时的默认工程名称",
    ),
    vendor: str = typer.Option("deepseek", "--vendor", help="自然语言 --prompt / 手册学习模型厂商"),
    model: str | None = typer.Option(None, "--model", help="自定义模型名称"),
    base_url: str | None = typer.Option(None, "--base-url", help="自定义 OpenAI 兼容端点 URL"),
    api_key_env: str | None = typer.Option(None, "--api-key-env", help="自定义 API Key 环境变量名"),
    datasheet_path: list[Path] | None = typer.Option(
        None,
        "--datasheet",
        help="附加本地芯片数据手册 PDF/TXT/MD 文件或目录（可多次传入）",
    ),
    offline_datasheets: bool = typer.Option(
        False,
        "--offline-datasheets",
        help="仅使用本地与全局缓存数据手册，禁止联网从 LCSC 拉取 PDF",
    ),
    auto_heal: bool = typer.Option(
        True,
        "--auto-heal/--no-auto-heal",
        help="Gate 5 体检发现可自动修复项时是否自动串联 ECO 闭环自愈（默认开启）",
    ),
    export_pngs: bool = typer.Option(
        True,
        "--png/--no-png",
        help="通过 5 重闸门后是否导出每页高清 PNG 预览图（默认开启）",
    ),
    visible: bool = typer.Option(False, "--visible", help="使用可见 EDA 窗口而非无头模式"),
    simulate_fault: bool = typer.Option(
        False,
        "--simulate-fault",
        help="注入器件重叠故障以验证 5 重闸门拦截与 SHA-256 原子回滚",
    ),
    save_spec: Path | None = typer.Option(
        None,
        "--save-spec",
        help="将最终编译使用的无坐标 BoardSynthesisSpec JSON 落盘保存以便复现",
    ),
    preflight_only: bool = typer.Option(
        False,
        "--preflight-only",
        help="仅运行离线预检（零 EDA、零网络）：可行性/拒答原因/自动补全建议，不接触任何工程",
    ),
    list_blocks: bool = typer.Option(
        False,
        "--list-blocks",
        help="列出全部受支持的确定性功能块类型、默认器件与可配置参数",
    ),
    as_json: bool = typer.Option(False, "--json", help="以结构化 JSON 输出完整合成报告"),
) -> None:
    """编译级闭环「许愿式画原理图」：无坐标 DSL 规划 -> 真库/手册锚定 -> 网格对齐落图 -> 5 重闸门验真。"""
    from schguard.synth import (
        describe_supported_blocks,
        load_spec_file,
        plan_board_from_wish,
        run_preflight,
        synthesize_board,
    )

    if list_blocks:
        catalogue = describe_supported_blocks()
        if as_json:
            typer.echo(json.dumps(catalogue, ensure_ascii=False, indent=2, default=str))
            return
        tbl = Table(title="SchGuard-AI 受支持功能块 (Synth v2)")
        tbl.add_column("BlockKind", style="cyan", no_wrap=True)
        tbl.add_column("默认 LCSC", no_wrap=True)
        tbl.add_column("说明", overflow="fold")
        tbl.add_column("可选参数", overflow="fold")
        for item in catalogue:
            kind = item["kind"]
            tbl.add_row(
                getattr(kind, "value", str(kind)),
                item.get("default_lcsc") or "-",
                item.get("title", ""),
                ", ".join(item.get("optional_params", [])),
            )
        console.print(tbl)
        return

    _load_dotenv_if_present()
    if spec_file is None and not prompt.strip():
        Console(stderr=True).print("[red]请至少指定 `--spec <file.json|yaml>` 或 `--prompt \"<需求>\"`。[/red]")
        raise typer.Exit(2)
    if interview and no_interview:
        Console(stderr=True).print("[red]`--interview` 与 `--no-interview` 不能同时使用。[/red]")
        raise typer.Exit(2)
    prompt_mode = spec_file is None and bool(prompt.strip())
    if (interview or accept_defaults) and not prompt_mode:
        Console(stderr=True).print("[red]`--interview` / `--accept-defaults` 仅用于 `--prompt` 自然语言模式。[/red]")
        raise typer.Exit(2)
    if interview and as_json:
        Console(stderr=True).print(
            "[red]`--interview` 交互问答不能与 `--json` 同时使用；非交互 JSON 模式请改用 `--accept-defaults`。[/red]"
        )
        raise typer.Exit(2)
    use_auto_defaults = bool(accept_defaults and prompt_mode)
    use_interactive_clarify = bool(
        prompt_mode
        and not use_auto_defaults
        and not no_interview
        and (interview or (not as_json and sys.stdin.isatty() and sys.stdout.isatty()))
    )
    if not preflight_only and not attach and project is None and output_dir is None:
        Console(stderr=True).print("[red]从零合成模式请指定 `--output-dir <目标目录>`（或使用 `--attach` / `--project` 增量合成）。[/red]")
        raise typer.Exit(2)

    llm_client: LlmClient | None = None
    if prompt.strip():
        try:
            cfg = build_provider_config(
                vendor,
                model=model,
                base_url=base_url,
                api_key_env=api_key_env,
            )
            llm_client = LlmClient(cfg)
        except Exception as exc:
            Console(stderr=True).print(f"[red]初始化大模型客户端失败: {escape(str(exc))}[/red]")
            raise typer.Exit(2) from exc
    else:
        # Optional LLM client if an API key is already present (enables on-demand unknown-IC PDF learning)
        try:
            cfg = build_provider_config(vendor, model=model, base_url=base_url, api_key_env=api_key_env)
            if os.environ.get(cfg.api_key_env, "").strip():
                llm_client = LlmClient(cfg)
        except Exception:
            llm_client = None

    if preflight_only:
        try:
            if spec_file is not None:
                board_spec = load_spec_file(spec_file)
            else:
                assert llm_client is not None
                if use_interactive_clarify or use_auto_defaults:
                    board_spec = _run_synth_clarify(
                        prompt,
                        llm_client,
                        existing_ir=None,
                        project_name=project_name,
                        target_page=new_page or "",
                        max_rounds=max_rounds,
                        interactive=use_interactive_clarify,
                        auto_defaults=use_auto_defaults,
                        quiet=as_json,
                    )
                else:
                    board_spec, _plan_resp = plan_board_from_wish(
                        prompt,
                        llm_client,
                        existing_ir=None,
                        project_name=project_name,
                        target_page=new_page or "",
                    )
        except EdaCliError as exc:
            _print_cli_error(exc)
            raise typer.Exit(2) from exc
        report_pf = run_preflight(board_spec)
        if save_spec is not None:
            save_spec.parent.mkdir(parents=True, exist_ok=True)
            payload = report_pf.normalized_spec or board_spec
            save_spec.write_text(payload.model_dump_json(indent=2), encoding="utf-8")
        if llm_client is not None:
            llm_client.close()
        if as_json:
            typer.echo(report_pf.model_dump_json(indent=2))
        else:
            verdict = "[bold green]FEASIBLE[/bold green]" if report_pf.feasible else "[bold red]REFUSED[/bold red]"
            console.print(
                Panel(
                    f"[bold]工程[/bold]: {escape(board_spec.project_name)}\n"
                    f"[bold]功能块[/bold]: {len(board_spec.blocks)}  |  [bold]预检结论[/bold]: {verdict}\n"
                    f"[bold]自动补全[/bold]: {len(report_pf.auto_completions)} 项  |  "
                    f"[bold]拒答原因[/bold]: {len(report_pf.refusal_reasons)} 项",
                    title="SchGuard-AI 离线预检 (零 EDA 会话)",
                )
            )
            if report_pf.auto_completions:
                ptbl = Table(title="自动补全决策")
                ptbl.add_column("决策", overflow="fold")
                for decision in report_pf.auto_completions:
                    ptbl.add_row(decision)
                console.print(ptbl)
            if report_pf.refusal_reasons:
                rtbl = Table(title="结构化拒答原因")
                rtbl.add_column("代码", style="red", no_wrap=True)
                rtbl.add_column("原因", overflow="fold")
                rtbl.add_column("可行替代方案", overflow="fold")
                for reason in report_pf.refusal_reasons:
                    rtbl.add_row(reason.code, reason.detail, "\n".join(reason.alternatives) or "-")
                console.print(rtbl)
        if not report_pf.feasible:
            raise typer.Exit(1)
        return

    eda = EdaClient()
    attach_ctx: AbstractContextManager[SessionHandle | None] = (
        eda.attached_session(session_id=session_id, project_path=project, board_name=board_name)
        if attach
        else nullcontext(None)
    )

    try:
        with attach_ctx as attached_handle:
            target_existing: Path | None = None
            target_out: Path | None = output_dir
            existing_ir: SchematicIR | None = None

            if attached_handle is not None:
                if not attached_handle.is_local_eprj3 or attached_handle.project_index is None:
                    raise EdaCliError(
                        "当前附着窗口不是本地 `.eprj3` 工程，无法执行事务级增量合成。",
                        code="NON_LOCAL_EPRJ3_ATTACH",
                    )
                if output_dir is not None:
                    eda.save_and_sync(attached_handle)
                    target_existing = _prepare_target_project(attached_handle.project_index, output_dir)
                    attached_handle = None
                    target_out = None
                if prompt.strip() and attached_handle is not None:
                    nl = eda.get_netlist(attached_handle)
                    if nl:
                        existing_ir = build_ir_from_netlist(nl, project_name=attached_handle.display_name)
            elif project is not None:
                target_existing = _prepare_target_project(project, output_dir)
                target_out = None
                if prompt.strip():
                    try:
                        existing_ir = build_ir_from_eprj3_offline(target_existing)
                    except Exception:
                        existing_ir = None

            if spec_file is not None:
                board_spec = load_spec_file(spec_file)
            else:
                assert llm_client is not None
                if use_interactive_clarify or use_auto_defaults:
                    board_spec = _run_synth_clarify(
                        prompt,
                        llm_client,
                        existing_ir=existing_ir,
                        project_name=project_name,
                        target_page=new_page or "",
                        max_rounds=max_rounds,
                        interactive=use_interactive_clarify,
                        auto_defaults=use_auto_defaults,
                        quiet=as_json,
                    )
                else:
                    board_spec, _plan_resp = plan_board_from_wish(
                        prompt,
                        llm_client,
                        existing_ir=existing_ir,
                        project_name=project_name,
                        target_page=new_page or "",
                    )

            if save_spec is not None:
                save_spec.parent.mkdir(parents=True, exist_ok=True)
                save_spec.write_text(board_spec.model_dump_json(indent=2), encoding="utf-8")

            kb_dir = (attached_handle.project_dir if attached_handle else (target_existing.parent if target_existing else None))
            store = _build_knowledge_store(kb_dir)
            report = synthesize_board(
                board_spec,
                output_dir=target_out,
                existing_project=target_existing,
                existing_handle=attached_handle,
                new_page_name=new_page,
                headless=not visible,
                export_pngs=export_pngs,
                auto_heal=auto_heal,
                fetch_remote_datasheets=not offline_datasheets,
                local_datasheet_paths=datasheet_path or [],
                knowledge_store=store,
                llm_client=llm_client,
                client=eda,
                simulate_fault=simulate_fault,
            )
    except EdaCliError as exc:
        _print_cli_error(exc)
        raise typer.Exit(2) from exc
    except Exception as exc:
        Console(stderr=True).print(f"[red]✗ 原理图合成失败: {escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    finally:
        if llm_client is not None:
            llm_client.close()

    if as_json:
        typer.echo(report.model_dump_json(indent=2))
        if report.status != "COMMITTED":
            raise typer.Exit(1)
        return

    if report.status == "REFUSED":
        console.print(
            Panel(
                f"[bold]工程[/bold]: {escape(report.project_name)}\n"
                f"[bold]状态[/bold]: [bold red]REFUSED[/bold red]（离线预检拒绝，未打开任何 EDA 会话）\n"
                f"[bold]拒答原因[/bold]: {len(report.preflight_refusal_reasons)} 项",
                title="SchGuard-AI 离线预检拒答",
            )
        )
        for reason in report.preflight_refusal_reasons:
            console.print(f"[red]{escape(reason.code)}[/red]: {escape(reason.detail)}")
            for alt in reason.alternatives:
                console.print(f"  [green]→ {escape(alt)}[/green]")
        raise typer.Exit(1)

    status_badge = (
        "[bold green]COMMITTED[/bold green]"
        if report.status == "COMMITTED"
        else "[bold red]ROLLED_BACK[/bold red]"
    )
    console.print(
        Panel(
            f"[bold]工程[/bold]: {escape(report.project_name)}  ({escape(report.project_dir)})\n"
            f"[bold]模式[/bold]: {report.mode}  |  [bold]状态[/bold]: {status_badge}  |  [bold]图页[/bold]: {', '.join(report.pages_used) or '-'}\n"
            f"[bold]器件数[/bold]: {len(report.placed_components)}  |  "
            f"[bold]阻容基础库占比[/bold]: {report.basic_passive_ratio * 100:.1f}% ({report.basic_passive_count}/{report.basic_passive_count + report.extended_passive_count})\n"
            f"[bold]DRC[/bold]: err={report.drc_errors}, offgrid={report.offgrid_warnings}  |  "
            f"[bold]重叠[/bold]: {report.overlaps}  |  [bold]R1–R6 严重缺陷[/bold]: {report.audit_critical_or_error_count}",
            title="SchGuard-AI 编译级原理图合成报告",
        )
    )

    gtbl = Table(title="五重确定性合成质量闸门")
    gtbl.add_column("闸门 ID", style="cyan", no_wrap=True)
    gtbl.add_column("校验项", style="white")
    gtbl.add_column("结果", no_wrap=True)
    gtbl.add_column("详情", overflow="fold")
    for g in report.gates:
        gtbl.add_row(g.gate_id, g.name, "[green]PASS[/green]" if g.passed else "[red]FAIL[/red]", g.detail)
    console.print(gtbl)

    if report.png_paths:
        for pg, png in report.png_paths.items():
            console.print(f"[dim]预览图 ({pg}): {escape(png)}[/dim]")
    if report.preview_markdown_path:
        console.print(f"[dim]网表预览: {escape(report.preview_markdown_path)}[/dim]")
    if report.rollback_reason:
        console.print(f"[red]回滚原因: {escape(report.rollback_reason)}[/red]")
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
