"""R5: JLCPCB SMT BOM cost optimization (Extended -> Basic Part) with precision-part protection gate."""

from __future__ import annotations

import re

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.knowledge import ChipKnowledgeStore
from schguard.core.units import format_ohms

_COMMON_SMD_FOOTPRINTS = {"0402", "0603", "0805", "1206"}
_STANDARD_SMD_POWER_W: dict[str, float] = {
    "0402": 0.0625,
    "0603": 0.1,
    "0805": 0.125,
    "1206": 0.25,
}
_NON_BOM_PAD_RE = re.compile(
    r"(?:TEST[\s_-]*POINT|TEST[\s_-]*PAD|TESTPOINT|TESTPAD|测试点|FIDUCIAL|MARK点|MOUNTING[\s_-]*HOLE|定位孔|安装孔|\bLOGO\b)",
    re.IGNORECASE,
)
_NON_BOM_DES_RE = re.compile(r"^(?:TP\d+|FID\d*|MH\d+)$", re.IGNORECASE)
_SPECIALTY_KEYWORDS = (
    "精密",
    "低温漂",
    "合金",
    "采样",
    "电流检测",
    "车规",
    "AEC-Q",
    "高压",
    "PRECISION",
    "CURRENT SENSE",
    "SHUNT",
    "THIN FILM",
    "薄膜",
    "C0G",
    "NP0",
)


def _precision_protection_reason(comp: ComponentIR) -> str | None:
    """Return a non-empty protection reason if this component must NEVER be downgraded to a generic Basic Part."""
    if comp.tolerance_pct is not None and comp.tolerance_pct <= 0.5:
        return f"高精度容差约束 ({comp.tolerance or f'±{comp.tolerance_pct}%'} <= 0.5%)"
    if comp.tempco_ppm is not None and comp.tempco_ppm <= 25.0:
        return f"低温漂约束 ({comp.tempco or f'±{comp.tempco_ppm:g}ppm'} <= 25ppm/℃)"
    if comp.category == "resistor":
        if comp.resistance_ohms is not None and 0.0 < comp.resistance_ohms <= 1.0:
            return f"低阻值采样/分流电阻保护 ({format_ohms(comp.resistance_ohms)} <= 1Ω)"
        fp = comp.normalized_footprint
        std_w = _STANDARD_SMD_POWER_W.get(fp)
        if std_w is not None and comp.power_rating_w is not None and comp.power_rating_w > std_w * 1.25:
            return (
                f"超封装常规功率约束 ({fp} {comp.power_rating_w * 1000:g}mW > "
                f"标准 {std_w * 1000:g}mW)"
            )
    text = f"{comp.name} {comp.mpn} {comp.description} {comp.value}".upper()
    for kw in _SPECIALTY_KEYWORDS:
        if kw.upper() in text:
            return f"特种/精密规格关键字命中 ({kw})"
    return None


def _find_board_basic_reuse(comp: ComponentIR, board_basics: list[ComponentIR]) -> ComponentIR | None:
    """Find an existing non-degrading JLCPCB Basic Part already used on this board to consolidate feeders."""
    fp = comp.normalized_footprint
    if not fp:
        return None
    target_val = comp.resistance_ohms if comp.category == "resistor" else comp.capacitance_farads
    if target_val is None or target_val <= 0:
        return None

    c_tol = comp.tolerance_pct
    c_volt = comp.voltage_rating_v
    c_pwr = comp.power_rating_w
    c_diel = comp.dielectric_rank[1] if comp.dielectric_rank else None

    matches: list[ComponentIR] = []
    for cand in board_basics:
        if cand.category != comp.category or cand.normalized_footprint != fp:
            continue
        if cand.lcsc_id == comp.lcsc_id:
            continue
        cand_val = cand.resistance_ohms if cand.category == "resistor" else cand.capacitance_farads
        if cand_val is None or cand_val <= 0:
            continue
        if abs(cand_val - target_val) / target_val > 0.02:
            continue
        # Fail-closed non-degradation checks when specs are known on both sides
        if c_tol is not None and cand.tolerance_pct is not None and cand.tolerance_pct > c_tol + 1e-6:
            continue
        if c_volt is not None and cand.voltage_rating_v is not None and cand.voltage_rating_v < c_volt - 1e-6:
            continue
        if c_pwr is not None and cand.power_rating_w is not None and cand.power_rating_w < c_pwr - 1e-6:
            continue
        if c_diel is not None and cand.dielectric_rank is not None and cand.dielectric_rank[1] < c_diel:
            continue
        matches.append(cand)

    if not matches:
        return None
    # Prefer the Basic LCSC part used most frequently on this board
    counts: dict[str, int] = {}
    for m in matches:
        counts[m.lcsc_id] = counts.get(m.lcsc_id, 0) + 1
    matches.sort(key=lambda m: (-counts[m.lcsc_id], m.lcsc_id, m.designator))
    return matches[0]


def _is_non_bom_mechanical_or_pad(comp: ComponentIR) -> bool:
    """Detect bare copper PCB test points, fiducials, and mounting holes that should not be in SMT BOM."""
    text = f"{comp.name} {comp.mpn} {comp.footprint} {comp.description}"
    if _NON_BOM_PAD_RE.search(text):
        return True
    if _NON_BOM_DES_RE.match(comp.designator.strip()) and comp.category == "other":
        return True
    return False


def check_r5_bom_jlc(ir: SchematicIR, knowledge: ChipKnowledgeStore | None = None) -> list[Finding]:
    """Scan BOM for missing LCSC IDs and replaceable JLCPCB Extended Parts while protecting precision specs."""
    del knowledge
    findings: list[Finding] = []
    seen_extended_lcsc: set[str] = set()
    board_basics = [
        c
        for c in ir.components
        if c.add_into_bom
        and c.is_basic_part
        and c.lcsc_id
        and c.category in {"resistor", "capacitor"}
        and c.is_two_pin
    ]

    for comp in ir.components:
        if not comp.add_into_bom:
            continue

        comp_nets = sorted(comp.pin_nets())

        if not comp.lcsc_id:
            if _is_non_bom_mechanical_or_pad(comp):
                findings.append(
                    Finding(
                        rule_id="R5_BOM_NON_PART_IN_BOM",
                        rule_group="R5_BOM_JLC",
                        severity=Severity.INFO,
                        title=f"测试点/机械焊盘 {comp.designator} ({comp.name or comp.footprint}) 勾选了加入 BOM",
                        description=(
                            f"{comp.designator} 为 PCB 裸铜测试点/机械辅助封装，无需立创 C 编号；"
                            "建议在属性中将「加入 BOM」设为否，避免导出贴片清单时提示未匹配物料。"
                        ),
                        component_designators=[comp.designator],
                        net_names=comp_nets,
                        evidence={"designator": comp.designator, "name": comp.name, "footprint": comp.footprint},
                        auto_fixable=False,
                    )
                )
            else:
                findings.append(
                    Finding(
                        rule_id="R5_BOM_MISSING_LCSC",
                        rule_group="R5_BOM_JLC",
                        severity=Severity.WARNING,
                        title=f"器件 {comp.designator} ({comp.name or comp.value}) 缺失立创商城编号 (LCSC Part)",
                        description=(
                            f"{comp.designator} 纳入了 BOM 但未填写 Supplier Part (C编号)，提交嘉立创 SMT 贴片时将无法自动匹配物料。"
                        ),
                        component_designators=[comp.designator],
                        net_names=comp_nets,
                        evidence={"designator": comp.designator, "name": comp.name, "footprint": comp.footprint},
                        auto_fixable=False,
                    )
                )
            continue

        if not comp.is_extended_part:
            continue

        if comp.category not in {"resistor", "capacitor"} or not comp.is_two_pin:
            continue

        fp = comp.normalized_footprint
        if fp not in _COMMON_SMD_FOOTPRINTS:
            continue

        prot_reason = _precision_protection_reason(comp)
        if prot_reason:
            findings.append(
                Finding(
                    rule_id="R5_BOM_PRECISION_PROTECTED",
                    rule_group="R5_BOM_JLC",
                    severity=Severity.INFO,
                    title=f"精密/特种扩展库器件 {comp.designator} ({comp.lcsc_id}) 已触发保护禁止降级替换",
                    description=(
                        f"{comp.designator} 为嘉立创扩展库物料，但命中保护规则【{prot_reason}】，"
                        "禁止自动降级替换为普通 1%/5% 基础库物料，以保障采样精度与温漂指标。"
                    ),
                    component_designators=[comp.designator],
                    net_names=comp_nets,
                    evidence={
                        "designator": comp.designator,
                        "lcsc_id": comp.lcsc_id,
                        "tolerance_pct": comp.tolerance_pct,
                        "tempco_ppm": comp.tempco_ppm,
                        "protection_reason": prot_reason,
                    },
                    auto_fixable=False,
                    blocked_reason=f"保护闸门拦截：{prot_reason}，严禁降级替换。",
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_designator=comp.designator,
                            reason=f"保留原精密规格 {comp.lcsc_id}，或人工确认电路精度可放宽后再替换。",
                        )
                    ],
                )
            )
            continue

        est_fee_saved = 20 if comp.lcsc_id not in seen_extended_lcsc else 0
        seen_extended_lcsc.add(comp.lcsc_id)

        val_label = (
            format_ohms(comp.resistance_ohms)
            if comp.category == "resistor" and comp.resistance_ohms
            else comp.value
        )
        search_wd = f"{val_label} {fp} basic".strip()
        diel = comp.dielectric_rank
        reuse_part = _find_board_basic_reuse(comp, board_basics)

        evidence_dict: dict[str, object] = {
            "designator": comp.designator,
            "lcsc_id": comp.lcsc_id,
            "category": comp.category,
            "value": val_label,
            "footprint": fp,
            "tolerance_pct": comp.tolerance_pct,
            "voltage_rating_v": comp.voltage_rating_v,
            "power_rating_w": comp.power_rating_w,
            "dielectric": diel[0] if diel else "",
            "connected_nets": comp_nets,
            "estimated_smt_fee_saved_cny": est_fee_saved,
        }
        action_params: dict[str, object] = {
            "search_wd": search_wd,
            "category": comp.category,
            "footprint": fp,
            "ohms": comp.resistance_ohms,
            "farads": comp.capacitance_farads,
            "min_tolerance_pct": comp.tolerance_pct,
            "min_voltage_v": comp.voltage_rating_v,
            "min_power_w": comp.power_rating_w,
            "min_dielectric_rank": diel[1] if diel else None,
            "connected_nets": comp_nets,
        }
        reuse_note = ""
        action_reason = f"检索 {search_wd} 电气不降级基础库物料并原地 replace {comp.designator}。"
        if reuse_part is not None:
            evidence_dict["preferred_lcsc"] = reuse_part.lcsc_id
            evidence_dict["reuses_existing_board_part"] = True
            evidence_dict["reused_from_designator"] = reuse_part.designator
            action_params["preferred_lcsc"] = reuse_part.lcsc_id
            action_params["reuses_existing_board_part"] = True
            reuse_note = (
                f" 检测到本板已使用同规格基础库料号 {reuse_part.lcsc_id}（如 {reuse_part.designator}），"
                "建议优先合并复用以减少贴片飞达种类。"
            )
            action_reason = (
                f"优先复用本板已有基础库料号 {reuse_part.lcsc_id}（见 {reuse_part.designator}）"
                f"原地 replace {comp.designator}。"
            )

        findings.append(
            Finding(
                rule_id="R5_BOM_EXTENDED_TO_BASIC",
                rule_group="R5_BOM_JLC",
                severity=Severity.WARNING,
                title=f"通用扩展库物料 {comp.designator} ({comp.lcsc_id}, {val_label} {fp}) 可等效替换为嘉立创基础库",
                description=(
                    f"{comp.designator} 当前为常规封装 {fp} 的扩展库通用{'电阻' if comp.category == 'resistor' else '电容'}，"
                    "在不降低阻容值、封装、精度、耐压、功率与介质规格前提下可原地替换为嘉立创基础库（Basic Part），节省 SMT 扩展库换料费。"
                    f"{reuse_note}"
                ),
                component_designators=[comp.designator],
                net_names=comp_nets,
                evidence=evidence_dict,
                auto_fixable=True,
                suggested_actions=[
                    EcoActionHint(
                        action_type="replace_component",
                        target_designator=comp.designator,
                        params=action_params,
                        reason=action_reason,
                    )
                ],
            )
        )

    return findings
