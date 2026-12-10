"""R4: Cross-voltage-domain direct connection conflict checks (intentional manual tradeoff boundary)."""

from __future__ import annotations

import re

from schguard.core.ir import EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.knowledge import ChipKnowledgeStore

# Specific translator/isolator families (deliberately excludes generic 'SN74' logic ICs!)
_LEVEL_SHIFTER_HINTS = (
    "TXS01",
    "TXB01",
    "SN74LVC1T45",
    "SN74LVC2T45",
    "SN74LVC8T245",
    "SN74AXC",
    "SN74AVC",
    "74LVC245",
    "PCA9306",
    "NVT200",
    "LEVEL SHIFTER",
    "LEVEL_SHIFTER",
    "电平转换",
    "ADUM",
    "ISO7",
    "MAX3232",
    "CH340",
)
_TOLERANT_RE = re.compile(r"(?:\b5V[\s_-]*TOLERANT\b|5V耐压|耐压5V)", re.IGNORECASE)
# Passive protection / connector parts whose VBUS clamp pin is 5V but do NOT actively drive 5V onto data lines
_PASSIVE_CLAMP_HINTS = (
    "USBLC6",
    "SRV05",
    "PRTR5V",
    "TPD2E",
    "TPD4E",
    "PESD",
    "ESD",
    "TVS",
    "TYPE-C",
    "USB-C",
)
# USB 2.0 differential data lines always use 3.3V differential signaling regardless of 5V VBUS
_USB_DIFF_NET_RE = re.compile(
    r"^(?:USB[_-]?D[PN+-]|USBD[PN+-]|USB[_-]?[PN]|D[+-]|USB[12]?[_-]?D[+-]|USB[12]?[_-]?D[PM])$",
    re.IGNORECASE,
)


def check_r4_voltage_domain(ir: SchematicIR, knowledge: ChipKnowledgeStore | None = None) -> list[Finding]:
    """Detect direct signal connections between ICs in incompatible supply voltage domains."""
    store = knowledge or ChipKnowledgeStore()
    findings: list[Finding] = []

    for net_name, net in sorted(ir.nets.items()):
        if net.is_ground or net.is_power:
            continue
        if _USB_DIFF_NET_RE.match(net_name.strip()):
            continue

        domain_entries: list[tuple[str, float, str]] = []
        has_level_shifter = False
        for pref in net.pins:
            comp = ir.component_by_designator(pref.designator)
            if not comp or comp.category != "ic":
                continue
            text = f"{comp.name} {comp.mpn} {comp.description}".upper()
            if any(h in text for h in _LEVEL_SHIFTER_HINTS):
                has_level_shifter = True
                break
            if any(h in text for h in _PASSIVE_CLAMP_HINTS):
                continue
            spec = store.resolve_spec(comp)
            if spec.io_5v_tolerant is True or _TOLERANT_RE.search(text):
                continue
            v_sup = ir.component_supply_voltage(comp)
            if v_sup is not None and v_sup > 0:
                domain_entries.append((comp.designator, v_sup, pref.pin_name))

        if has_level_shifter or len(domain_entries) < 2:
            continue

        voltages = [e[1] for e in domain_entries]
        v_max = max(voltages)
        v_min = min(voltages)

        if v_max - v_min >= 1.2:
            high_ics = sorted({f"{d}({v:g}V)" for d, v, _ in domain_entries if v == v_max})
            low_ics = sorted({f"{d}({v:g}V)" for d, v, _ in domain_entries if v == v_min})
            des_list = sorted({d for d, _, _ in domain_entries})
            findings.append(
                Finding(
                    rule_id="R4_CROSS_VOLTAGE_DOMAIN_DIRECT",
                    rule_group="R4_VOLTAGE_DOMAIN",
                    severity=Severity.ERROR,
                    title=f"跨电压域信号直连冲突：{net_name} ({v_max:g}V 域 <-> {v_min:g}V 域)",
                    description=(
                        f"信号网络 {net_name} 将高压域器件 {', '.join(high_ics)} 与低压域器件 {', '.join(low_ics)} 直接相连"
                        f"（压差 {v_max - v_min:.1f}V）。若低压器件 IO 未具备 {v_max:g}V 耐压，高电平输出将经保护二极管倒灌烧片。"
                    ),
                    component_designators=des_list,
                    net_names=[net_name],
                    evidence={
                        "net": net_name,
                        "high_domain_v": v_max,
                        "low_domain_v": v_min,
                        "high_ics": high_ics,
                        "low_ics": low_ics,
                    },
                    auto_fixable=False,
                    blocked_reason=(
                        "跨电压域冲突涉及电路拓扑变更（增加电平转换芯片/分压电路或更换同压域器件），"
                        "自动单器件替换无法安全消除风险，已拦截自动修改并输出工程权衡方案。"
                    ),
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_net=net_name,
                            params={
                                "option_a": f"在 {net_name} 间插入双向电平转换器（如 TXS0102 / N-MOS 电路）",
                                "option_b": f"将高压域器件更换为支持 {v_min:g}V 供电或开漏输出的等效型号",
                                "option_c": "单向高压→低压信号可评估串联电阻分压（仅限低速信号）",
                            },
                            reason="需要工程师根据信号方向、速率与 BOM 成本在三种方案间做权衡决策。",
                        )
                    ],
                )
            )

    return findings
