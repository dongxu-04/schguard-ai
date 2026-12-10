"""R5: JLCPCB SMT BOM cost optimization (Extended -> Basic Part) with precision-part protection gate."""

from __future__ import annotations

import re

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.knowledge import ChipKnowledgeStore
from schguard.core.units import format_ohms

_COMMON_SMD_FOOTPRINTS = {"0402", "0603", "0805", "1206"}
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
    text = f"{comp.name} {comp.mpn} {comp.description} {comp.value}".upper()
    for kw in _SPECIALTY_KEYWORDS:
        if kw.upper() in text:
            return f"特种/精密规格关键字命中 ({kw})"
    return None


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
        findings.append(
            Finding(
                rule_id="R5_BOM_EXTENDED_TO_BASIC",
                rule_group="R5_BOM_JLC",
                severity=Severity.WARNING,
                title=f"通用扩展库物料 {comp.designator} ({comp.lcsc_id}, {val_label} {fp}) 可等效替换为嘉立创基础库",
                description=(
                    f"{comp.designator} 当前为常规封装 {fp} 的扩展库通用{'电阻' if comp.category == 'resistor' else '电容'}，"
                    "在不降低阻容值、封装、精度、耐压、功率与介质规格前提下可原地替换为嘉立创基础库（Basic Part），节省 SMT 扩展库换料费。"
                ),
                component_designators=[comp.designator],
                net_names=comp_nets,
                evidence={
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
                },
                auto_fixable=True,
                suggested_actions=[
                    EcoActionHint(
                        action_type="replace_component",
                        target_designator=comp.designator,
                        params={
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
                        },
                        reason=f"检索 {search_wd} 电气不降级基础库物料并原地 replace {comp.designator}。",
                    )
                ],
            )
        )

    return findings
