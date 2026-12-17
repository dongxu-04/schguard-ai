"""Human-readable schematic preview renderer (Markdown netlist + placement summary).

The preview is intentionally written *outside* the `.eprj3` project directory so it never changes
the project digest that the ECO transaction and final verification depend on.
"""

from __future__ import annotations

from pathlib import Path

from .spec import (
    BoardSynthesisSpec,
    IntendedCircuitGraph,
    SynthesisGateResult,
)

PREVIEW_FILENAME = "schematic_preview.md"


def render_schematic_preview_markdown(
    *,
    spec: BoardSynthesisSpec,
    graph: IntendedCircuitGraph,
    status: str = "COMMITTED",
    gates: list[SynthesisGateResult] | None = None,
    notes: list[str] | None = None,
) -> str:
    """Render a deterministic Markdown preview of the intended schematic."""
    lines: list[str] = []
    lines.append(f"# 合成原理图预览: {spec.project_name}")
    lines.append("")
    lines.append(f"- 状态: **{status}**")
    lines.append(f"- 图纸: {spec.sheet_size} / 多页策略: {spec.multi_page_strategy}")
    if spec.description:
        lines.append(f"- 描述: {spec.description}")
    if spec.power_rails:
        rails = ", ".join(f"{k}={v:g}V" for k, v in sorted(spec.power_rails.items()))
        lines.append(f"- 电源轨: {rails}")
    lines.append(f"- 器件数: {len(graph.components)} | 预期连接数: {len(graph.bindings)} | 悬空声明: {len(graph.no_connect_bindings)}")
    lines.append("")

    block_page: dict[str, str] = {}
    for comp in graph.components:
        if comp.block_id and comp.block_id not in block_page:
            block_page[comp.block_id] = comp.page_name
    lines.append("## 功能块")
    lines.append("")
    lines.append("| block_id | 页面 | 类型 | 图框主标题 (中文) | 副标题 | 主器件 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for blk in spec.blocks:
        part = blk.primary_lcsc or blk.part_query or "(自动选型)"
        lines.append(
            f"| `{blk.block_id}` | {block_page.get(blk.block_id) or '-'} | {blk.kind.value} "
            f"| {blk.display_title} | {blk.display_subtitle or '-'} | {part} |"
        )
    lines.append("")

    lines.append("## 器件清单")
    lines.append("")
    lines.append("| 位号 | 类别 | 值 | MPN | LCSC | 页面 | 坐标 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for comp in sorted(graph.components, key=lambda c: c.designator):
        lines.append(
            f"| `{comp.designator}` | {comp.category or comp.role or '-'} "
            f"| {comp.display_value or '-'} | {comp.mpn or comp.name or '-'} "
            f"| {comp.lcsc_id or '-'} | {comp.page_name} | ({comp.x:g}, {comp.y:g}) |"
        )
    lines.append("")

    lines.append("## 网络连接 (Intended Netlist)")
    lines.append("")
    by_net: dict[str, list[str]] = {}
    for bind in graph.bindings:
        pin = f"{bind.designator}.{bind.pin_number}"
        if bind.pin_name:
            pin += f"({bind.pin_name})"
        by_net.setdefault(bind.expected_net, []).append(pin)
    for net in sorted(by_net):
        pins = ", ".join(sorted(by_net[net]))
        lines.append(f"- **{net}**: {pins}")
    if not by_net:
        lines.append("- (无)")
    lines.append("")

    if graph.no_connect_bindings:
        lines.append("## 有意悬空引脚 (No-Connect)")
        lines.append("")
        nc = ", ".join(
            f"{b.designator}.{b.pin_number}" + (f"({b.pin_name})" if b.pin_name else "")
            for b in graph.no_connect_bindings
        )
        lines.append(f"- {nc}")
        lines.append("")

    if graph.direct_wire_pins:
        total = max(1, len(graph.bindings))
        ratio = len(graph.direct_wire_pins) / total
        lines.append(f"## 直接连线比例: {ratio:.1%} ({len(graph.direct_wire_pins)}/{total} 引脚)")
        lines.append("")

    if gates:
        lines.append("## 质量闸门")
        lines.append("")
        lines.append("| Gate | 名称 | 结果 | 说明 |")
        lines.append("| --- | --- | --- | --- |")
        for gate in gates:
            verdict = "PASS" if gate.passed else "FAIL"
            detail = gate.detail.replace("|", "\\|")
            lines.append(f"| {gate.gate_id} | {gate.name} | {verdict} | {detail} |")
        lines.append("")

    if notes:
        lines.append("## 合成备注")
        lines.append("")
        for note in notes:
            lines.append(f"- {note}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_schematic_preview(
    preview_dir: Path,
    *,
    spec: BoardSynthesisSpec,
    graph: IntendedCircuitGraph,
    status: str = "COMMITTED",
    gates: list[SynthesisGateResult] | None = None,
    notes: list[str] | None = None,
) -> Path:
    """Write the Markdown preview into `preview_dir` and return its path."""
    preview_dir.mkdir(parents=True, exist_ok=True)
    out = preview_dir / PREVIEW_FILENAME
    out.write_text(
        render_schematic_preview_markdown(spec=spec, graph=graph, status=status, gates=gates, notes=notes),
        encoding="utf-8",
    )
    return out
