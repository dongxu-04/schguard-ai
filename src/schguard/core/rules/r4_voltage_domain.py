"""R4: Cross-voltage-domain direct connection conflict checks (intentional manual tradeoff boundary)."""

from __future__ import annotations

import re

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.knowledge import ChipKnowledgeStore
from schguard.core.units import format_ohms, is_ground_net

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


# Pin name patterns that are strictly high-impedance inputs (unlikely to actively drive HV into an LV net)
_STRICT_INPUT_PIN_RE = re.compile(
    r"^(?:IN[A-D]?[+-]?|\d+IN[+-]|V?FB|COMP|CII|EN|CE|SHDN|SHUTDOWN|NRST|RST|RESET|CLK|SCLK|SCL|CS|CSN|NSS|ADDR|REF|VREF|AIN\d+|ADC\d+)$",
    re.IGNORECASE,
)


def _signal_domain_ics_on_net(
    ir: SchematicIR,
    net_name: str,
    store: ChipKnowledgeStore,
) -> tuple[list[tuple[ComponentIR, float, str]], bool]:
    """Return ([(comp, supply_v, pin_name), ...], has_level_shifter) for active ICs on net_name."""
    net = ir.nets.get(net_name)
    if not net:
        return [], False
    entries: list[tuple[ComponentIR, float, str]] = []
    for pref in net.pins:
        comp = ir.component_by_designator(pref.designator)
        if not comp or comp.category != "ic":
            continue
        text = f"{comp.name} {comp.mpn} {comp.description}".upper()
        if any(h in text for h in _LEVEL_SHIFTER_HINTS):
            return [], True
        if any(h in text for h in _PASSIVE_CLAMP_HINTS):
            continue
        spec = store.resolve_spec(comp)
        if spec.io_5v_tolerant is True or _TOLERANT_RE.search(text):
            continue
        v_sup = ir.component_supply_voltage(comp)
        if v_sup is not None and v_sup > 0:
            entries.append((comp, v_sup, pref.pin_name))
    return entries, False


def _net_has_clamp_or_divider(ir: SchematicIR, lv_net: str, exclude_res_des: str) -> bool:
    """Return True if lv_net has a shunt resistor to GND (voltage divider) or a clamp diode/TVS."""
    for peer in ir.components_on_net(lv_net):
        if peer.designator == exclude_res_des:
            continue
        if peer.category == "diode":
            return True
        text = f"{peer.name} {peer.mpn} {peer.description}".upper()
        if any(h in text for h in _PASSIVE_CLAMP_HINTS) or any(
            k in text for k in ("BAT54", "BAV99", "ZENER", "稳压管", "肖特基", "SCHOTTKY", "CLAMP", "钳位")
        ):
            return True
        if peer.category == "resistor" and peer.is_two_pin:
            other = ir.other_net_of_two_pin(peer, lv_net)
            if other and is_ground_net(other):
                return True
    return False


def _check_series_resistor_cross_domain(ir: SchematicIR, store: ChipKnowledgeStore) -> list[Finding]:
    """Detect 1-hop series-resistor cross-voltage links (HV driver -> R -> LV IC) lacking clamp/divider."""
    findings: list[Finding] = []
    seen_resistors: set[str] = set()

    for res in ir.components:
        if res.category != "resistor" or len(res.pins) != 2:
            continue
        ohms = res.resistance_ohms
        if ohms is None or not (50.0 <= ohms <= 100_000.0):
            continue
        pin_nets = [p.net for p in res.pins.values() if p.net]
        if len(pin_nets) != 2 or pin_nets[0] == pin_nets[1]:
            continue
        net_a_name, net_b_name = pin_nets[0], pin_nets[1]
        net_a = ir.nets.get(net_a_name)
        net_b = ir.nets.get(net_b_name)
        if not net_a or not net_b:
            continue
        # Exclude power-rail pull-ups, pull-downs, and power dividers
        if net_a.is_ground or net_b.is_ground or net_a.is_power or net_b.is_power:
            continue
        if _USB_DIFF_NET_RE.match(net_a_name.strip()) or _USB_DIFF_NET_RE.match(net_b_name.strip()):
            continue

        ics_a, ls_a = _signal_domain_ics_on_net(ir, net_a_name, store)
        ics_b, ls_b = _signal_domain_ics_on_net(ir, net_b_name, store)
        if ls_a or ls_b or not ics_a or not ics_b:
            continue

        # Exclude self-feedback loops across the same IC (e.g. op-amp OUT -> R -> IN-)
        des_a = {c.designator for c, _, _ in ics_a}
        des_b = {c.designator for c, _, _ in ics_b}
        if des_a & des_b:
            continue

        for hi_net, hi_ics, lo_net, lo_ics in (
            (net_a_name, ics_a, net_b_name, ics_b),
            (net_b_name, ics_b, net_a_name, ics_a),
        ):
            v_high = max(v for _, v, _ in hi_ics)
            v_low_max = max(v for _, v, _ in lo_ics)
            v_low = min(v for _, v, _ in lo_ics)
            if v_high - v_low < 1.2 or v_low_max >= v_high - 0.5:
                continue

            # Ensure at least one HV IC pin on hi_net is capable of driving (not strictly a passive input pin)
            hv_drivers = [
                (c, v, pn)
                for c, v, pn in hi_ics
                if v == v_high and not _STRICT_INPUT_PIN_RE.match(pn.strip())
            ]
            if not hv_drivers:
                continue

            if _net_has_clamp_or_divider(ir, lo_net, res.designator):
                continue

            if res.designator in seen_resistors:
                continue
            seen_resistors.add(res.designator)

            hi_labels = sorted({f"{c.designator}.{pn}({v:g}V)" for c, v, pn in hv_drivers})
            lo_labels = sorted({f"{c.designator}.{pn}({v:g}V)" for c, v, pn in lo_ics if v == v_low})
            est_inject_ma = round(((v_high - (v_low + 0.3)) / ohms) * 1000.0, 2) if v_high > v_low + 0.3 else 0.0
            des_list = sorted({res.designator, *(c.designator for c, _, _ in hv_drivers), *(c.designator for c, _, _ in lo_ics)})
            findings.append(
                Finding(
                    rule_id="R4_CROSS_VOLTAGE_SERIES_UNCLAMPED",
                    rule_group="R4_VOLTAGE_DOMAIN",
                    severity=Severity.WARNING,
                    title=(
                        f"跨电压域单电阻串联无钳位保护：{', '.join(hi_labels)} "
                        f"经 {res.designator}({format_ohms(ohms)}) 接 {', '.join(lo_labels)}"
                    ),
                    description=(
                        f"高压域驱动端 {', '.join(hi_labels)}（网络 {hi_net}）仅经单颗串联电阻 "
                        f"{res.designator}={format_ohms(ohms)} 接入低压域器件 {', '.join(lo_labels)}（网络 {lo_net}），"
                        f"且低压端 {lo_net} 未检测到分压接地电阻或肖特基/TVS 钳位保护。"
                        f"当高压端满摆幅输出 {v_high:g}V（或负压）时，将向低压端 ESD 保护二极管灌入约 {est_inject_ma:g}mA 电流，"
                        "可能导致 ADC 采样失真、供电轨抬升甚至长期损坏芯片。"
                    ),
                    component_designators=des_list,
                    net_names=[hi_net, lo_net],
                    evidence={
                        "resistor": res.designator,
                        "resistance_ohms": ohms,
                        "high_net": hi_net,
                        "low_net": lo_net,
                        "high_domain_v": v_high,
                        "low_domain_v": v_low,
                        "high_ics": hi_labels,
                        "low_ics": lo_labels,
                        "estimated_esd_inject_ma": est_inject_ma,
                    },
                    auto_fixable=False,
                    blocked_reason="增加钳位二极管或分压衰减网络涉及模拟/接口拓扑变更，已拦截自动修改。",
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_designator=res.designator,
                            target_net=lo_net,
                            reason=(
                                f"在 {res.designator} 后级网络 {lo_net} 增加双肖特基钳位二极管（如 BAT54S 钳位至 "
                                f"{v_low:g}V 轨与 GND），或增加对地分压电阻并核对串联限流值（使注入电流远低于芯片手册限值）。"
                            ),
                        )
                    ],
                )
            )
            break

    return findings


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

    findings.extend(_check_series_resistor_cross_domain(ir, store))
    return findings
