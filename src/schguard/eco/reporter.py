"""Quantified before/after ECO comparison report renderer (Markdown & standalone HTML)."""

from __future__ import annotations

import base64
import html
from pathlib import Path

from .executor import WINDOW_STALE_WARNING, EcoExecutionReport


def render_markdown_report(rep: EcoExecutionReport) -> str:
    """Render a crisp Markdown ECO comparison report suitable for GitHub and judge review."""
    after = rep.audit_after or rep.audit_before
    lines = [
        f"# SchGuard-AI 工程改版（ECO）量化对照报告 · `{rep.project_name}`",
        "",
        f"- **事务状态**：`{rep.status}`",
        f"- **基线快照 SHA-256**：`{rep.baseline_digest[:16]}...`",
        f"- **最终状态 SHA-256**：`{rep.final_digest[:16]}...`",
    ]
    if rep.locked_components or rep.locked_nets:
        lines.append(
            f"- **锁定约束**：器件 `{rep.locked_components or '-'}` | 网络 `{rep.locked_nets or '-'}`"
        )
    if rep.rollback_reason:
        lines.append(f"- **回滚原因**：{rep.rollback_reason}")
    if rep.window_state_stale:
        lines.append(f"- **窗口与磁盘不一致**：{WINDOW_STALE_WARNING}")

    lines.extend(
        [
            "",
            "## 一、改版前后量化指标对比",
            "",
            "| 指标 | 改版前 (Before) | 改版后 (After) | 变化 |",
            "| :--- | :---: | :---: | :---: |",
            f"| 严重 / 错误缺陷数 | {rep.audit_before.critical_or_error_count} | {after.critical_or_error_count} | {after.critical_or_error_count - rep.audit_before.critical_or_error_count:+d} |",
            f"| 警告项数量 | {rep.audit_before.warning_count} | {after.warning_count} | {after.warning_count - rep.audit_before.warning_count:+d} |",
            f"| 可自动修复残留项 | {rep.audit_before.auto_fixable_count} | {after.auto_fixable_count} | {after.auto_fixable_count - rep.audit_before.auto_fixable_count:+d} |",
            f"| 嘉立创扩展库通用阻容种数 | {rep.extended_parts_before} | {rep.extended_parts_after} | {rep.extended_parts_after - rep.extended_parts_before:+d} |",
            f"| 预估节省 SMT 扩展库换料费 | ¥0 | **¥{rep.estimated_smt_fee_saved_cny}** | +¥{rep.estimated_smt_fee_saved_cny} |",
            f"| 原生 DRC ERROR | {rep.drc_errors_before} | {rep.drc_errors_after} | {rep.drc_errors_after - rep.drc_errors_before:+d} |",
            f"| 疑似重叠器件数 | {rep.overlaps_before} | {rep.overlaps_after} | {rep.overlaps_after - rep.overlaps_before:+d} |",
            "",
            "## 二、四重确定性质量闸门复验",
            "",
            "| 闸门 | 检验项 | 状态 | 详细证据 |",
            "| :--- | :--- | :---: | :--- |",
        ]
    )
    for g in rep.gates:
        lines.append(f"| `{g.gate_id}` | {g.name} | {'PASS' if g.passed else 'FAIL'} | {g.detail} |")

    lines.extend(
        [
            "",
            "## 三、ECO 工程变更明细",
            "",
            "| 编号 | 触发规则 | 动作类型 | 目标 | 状态 | 变更详情 |",
            "| :--- | :--- | :--- | :--- | :---: | :--- |",
        ]
    )
    for op in rep.operations:
        lines.append(
            f"| `{op.op_id}` | `{op.rule_id}` | `{op.action_type}` | `{op.target}` | **{op.status}** | {op.detail} |"
        )

    if after.findings:
        lines.extend(
            [
                "",
                "## 四、保留项与人工权衡建议",
                "",
            ]
        )
        for f in after.findings:
            tag = "🔒 已锁定" if f.locked else ("⚖️ 人工权衡" if not f.auto_fixable else "⚠ 待处理")
            lines.append(f"- **[{f.severity.value.upper()}] {tag} `{f.rule_id}`**：{f.title}")
            if f.blocked_reason:
                lines.append(f"  - 拦截说明：{f.blocked_reason}")

    return "\n".join(lines) + "\n"


def _embed_png_data_uri(path_str: str) -> str:
    if not path_str:
        return ""
    p = Path(path_str)
    if not p.is_file():
        return ""
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def render_html_report(rep: EcoExecutionReport) -> str:
    """Render a self-contained HTML comparison report with embedded before/after PNG snapshots."""
    after = rep.audit_after or rep.audit_before
    badge_color = "#16a34a" if rep.status == "COMMITTED" else ("#dc2626" if rep.status == "ROLLED_BACK" else "#64748b")
    before_uri = _embed_png_data_uri(rep.before_png)
    after_uri = _embed_png_data_uri(rep.after_png)

    gate_rows = "\n".join(
        f"<tr><td><code>{html.escape(g.gate_id)}</code></td><td>{html.escape(g.name)}</td>"
        f"<td style='color:{'#16a34a' if g.passed else '#dc2626'};font-weight:700'>"
        f"{'PASS' if g.passed else 'FAIL'}</td><td>{html.escape(g.detail)}</td></tr>"
        for g in rep.gates
    )
    op_rows = "\n".join(
        f"<tr><td><code>{html.escape(o.op_id)}</code></td><td><code>{html.escape(o.rule_id)}</code></td>"
        f"<td><code>{html.escape(o.action_type)}</code></td><td><code>{html.escape(o.target)}</code></td>"
        f"<td><strong>{html.escape(o.status)}</strong></td><td>{html.escape(o.detail)}</td></tr>"
        for o in rep.operations
    )

    img_section = ""
    if before_uri or after_uri:
        img_section = f"""
        <h2>四、原理图改版前后可视化对照</h2>
        <div class="grid2">
          <div class="card"><h3>改版前 (Before)</h3>{"<img src='" + before_uri + "'/>" if before_uri else "<p>无截图</p>"}</div>
          <div class="card"><h3>改版后 (After)</h3>{"<img src='" + after_uri + "'/>" if after_uri else "<p>无截图</p>"}</div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>SchGuard-AI ECO 报告 · {html.escape(rep.project_name)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 28px auto; max-width: 1120px; color: #0f172a; line-height: 1.55; padding: 0 20px; }}
  .badge {{ display:inline-block; padding:4px 12px; border-radius:999px; color:#fff; background:{badge_color}; font-weight:700; font-size:13px; }}
  .kpi {{ display:grid; grid-template-columns: repeat(4, 1fr); gap:14px; margin:18px 0 24px; }}
  .card {{ border:1px solid #e2e8f0; border-radius:10px; padding:14px 16px; background:#f8fafc; }}
  .card h4 {{ margin:0 0 6px; font-size:13px; color:#475569; }}
  .card .val {{ font-size:22px; font-weight:700; color:#0f172a; }}
  table {{ width:100%; border-collapse:collapse; margin:12px 0 24px; font-size:14px; }}
  th, td {{ border:1px solid #e2e8f0; padding:8px 10px; text-align:left; vertical-align:top; }}
  th {{ background:#f1f5f9; }}
  code {{ background:#e2e8f0; padding:1px 5px; border-radius:4px; font-size:12.5px; }}
  .grid2 {{ display:grid; grid-template-columns: 1fr 1fr; gap:16px; }}
  img {{ max-width:100%; border:1px solid #cbd5e1; border-radius:6px; background:#fff; }}
</style>
</head>
<body>
  <h1>SchGuard-AI 工程改版（ECO）量化对照报告 · {html.escape(rep.project_name)} <span class="badge">{html.escape(rep.status)}</span></h1>
  <p>基线 SHA-256: <code>{html.escape(rep.baseline_digest)}</code><br/>最终 SHA-256: <code>{html.escape(rep.final_digest)}</code></p>
  {"<p style='color:#dc2626'><strong>回滚原因：</strong>" + html.escape(rep.rollback_reason) + "</p>" if rep.rollback_reason else ""}
  {"<p style='color:#dc2626'><strong>窗口与磁盘不一致：</strong>" + html.escape(WINDOW_STALE_WARNING) + "</p>" if rep.window_state_stale else ""}
  <div class="kpi">
    <div class="card"><h4>严重/错误缺陷</h4><div class="val">{rep.audit_before.critical_or_error_count} &rarr; {after.critical_or_error_count}</div></div>
    <div class="card"><h4>扩展库阻容种数</h4><div class="val">{rep.extended_parts_before} &rarr; {rep.extended_parts_after}</div></div>
    <div class="card"><h4>预估节省 SMT 费用</h4><div class="val">&yen;{rep.estimated_smt_fee_saved_cny}</div></div>
    <div class="card"><h4>原生 DRC / 重叠</h4><div class="val">{rep.drc_errors_after} / {rep.overlaps_after}</div></div>
  </div>
  <h2>二、四重确定性质量闸门</h2>
  <table><thead><tr><th>闸门</th><th>检验项</th><th>状态</th><th>证据</th></tr></thead><tbody>{gate_rows}</tbody></table>
  <h2>三、ECO 工程变更明细</h2>
  <table><thead><tr><th>编号</th><th>规则</th><th>动作</th><th>目标</th><th>状态</th><th>详情</th></tr></thead><tbody>{op_rows}</tbody></table>
  {img_section}
</body>
</html>
"""


def write_eco_reports(rep: EcoExecutionReport, out_dir: Path) -> tuple[Path, Path, Path]:
    """Write Markdown, HTML, and JSON reports to out_dir and return their paths."""
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "eco_report.md"
    html_path = out_dir / "eco_report.html"
    json_path = out_dir / "eco_report.json"
    md_path.write_text(render_markdown_report(rep), encoding="utf-8")
    html_path.write_text(render_html_report(rep), encoding="utf-8")
    json_path.write_text(rep.model_dump_json(indent=2), encoding="utf-8")
    return md_path, html_path, json_path
