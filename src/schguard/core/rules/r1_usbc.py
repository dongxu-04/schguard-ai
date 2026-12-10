"""R1: USB Type-C interface checks (CC1/CC2 5.1k pull-down, DFP skip, shared-CC, VBUS protection)."""

from __future__ import annotations

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.knowledge import ChipKnowledgeStore
from schguard.core.units import format_ohms, is_ground_net

_PD_CONTROLLER_HINTS = ("CH224", "FUSB302", "TPS6598", "IP2721", "STUSB4500", "LDR6328", "CYPD", "TUSB320")
_PROTECTION_HINTS = ("TVS", "ESD", "SMBJ", "SMAJ", "PESD", "USBLC6", "SRV05", "FUSE", "PTC", "PPTC")


def _extract_cc_pins(comp: ComponentIR) -> tuple[tuple[str, str], tuple[str, str]] | None:
    """Return ((cc1_pin_name, cc1_net), (cc2_pin_name, cc2_net)) for named CC1/CC2 or physical A5/B5 Type-C symbols."""
    cc1_pins = comp.find_pins_matching("CC1")
    cc2_pins = comp.find_pins_matching("CC2")
    if cc1_pins and cc2_pins:
        return (cc1_pins[0].name or "CC1", cc1_pins[0].net), (cc2_pins[0].name or "CC2", cc2_pins[0].net)

    text = f"{comp.designator} {comp.name} {comp.mpn} {comp.description}".upper()
    if any(k in text for k in ("TYPE-C", "TYPEC", "USB-C", "USBC")):
        a5 = [p for p in comp.pins.values() if p.name.upper() == "A5" or p.number.upper() == "A5"]
        b5 = [p for p in comp.pins.values() if p.name.upper() == "B5" or p.number.upper() == "B5"]
        if a5 and b5:
            return (a5[0].name or "A5", a5[0].net), (b5[0].name or "B5", b5[0].net)
    return None


def _is_typec_connector(comp: ComponentIR) -> bool:
    text = f"{comp.designator} {comp.name} {comp.mpn} {comp.description}".upper()
    cc_pair = _extract_cc_pins(comp)
    if cc_pair is None:
        return False
    if any(k in text for k in ("TYPE-C", "TYPEC", "USB-C", "USBC", "USB", "RECEPTACLE")):
        return True
    if comp.category == "connector":
        return True
    return False


def _has_pd_controller_on_net(ir: SchematicIR, net_name: str) -> bool:
    for comp in ir.components_on_net(net_name):
        text = f"{comp.name} {comp.mpn} {comp.description}".upper()
        if any(k in text for k in _PD_CONTROLLER_HINTS):
            return True
    return False


def _has_dfp_pullup_on_net(ir: SchematicIR, net_name: str) -> bool:
    """Detect Host/DFP Rp pull-up resistor to positive power rail on CC pin."""
    for peer in ir.components_on_net(net_name):
        if peer.category != "resistor":
            continue
        other = ir.other_net_of_two_pin(peer, net_name)
        if not other:
            continue
        other_net = ir.nets.get(other)
        if other_net and other_net.is_power and not other_net.is_ground:
            return True
    return False


def check_r1_usbc(ir: SchematicIR, knowledge: ChipKnowledgeStore | None = None) -> list[Finding]:
    """Audit USB Type-C connectors for missing/invalid 5.1k CC pull-downs and VBUS protection."""
    del knowledge
    findings: list[Finding] = []
    gnd_net = ir.preferred_ground_net()

    for comp in ir.components:
        if not _is_typec_connector(comp):
            continue

        cc_pair = _extract_cc_pins(comp)
        if cc_pair is None:
            continue
        (cc1_pin_name, cc1_net), (cc2_pin_name, cc2_net) = cc_pair

        # Anti-pattern: CC1 and CC2 tied together to the same non-ground net
        if cc1_net and cc2_net and cc1_net == cc2_net and not is_ground_net(cc1_net):
            findings.append(
                Finding(
                    rule_id="R1_USBC_CC_SHORTED",
                    rule_group="R1_USBC",
                    severity=Severity.ERROR,
                    title=f"{comp.designator} 的 CC1 与 CC2 短接共用同一网络 ({cc1_net})",
                    description=(
                        "Type-C 规范要求 CC1 与 CC2 各自独立接 5.1kΩ 下拉电阻到 GND。"
                        "短接共用单电阻在接入带 E-Marker 芯片的 C-to-C 线缆时会被判定为音频附件模式导致拒绝供电。"
                    ),
                    component_designators=[comp.designator],
                    net_names=[cc1_net],
                    evidence={"connector": comp.designator, "cc1_net": cc1_net, "cc2_net": cc2_net},
                    auto_fixable=False,
                    blocked_reason="需拆分 CC1/CC2 原有短接导线并分别为两脚独立布置 5.1kΩ 下拉电阻。",
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_designator=comp.designator,
                            target_net=cc1_net,
                            reason="拆分 CC1/CC2 短接线，各自独立下拉 5.1kΩ (±1%) 至 GND。",
                        )
                    ],
                )
            )
            continue

        # Check each CC pin independently
        for cc_label, cc_pin_name, cc_net in (("CC1", cc1_pin_name, cc1_net), ("CC2", cc2_pin_name, cc2_net)):
            if not cc_net:
                target_net = f"USB_{cc_label}"
                findings.append(
                    Finding(
                        rule_id="R1_USBC_CC_MISSING_PULLDOWN",
                        rule_group="R1_USBC",
                        severity=Severity.CRITICAL,
                        title=f"{comp.designator} 的 {cc_label} 引脚悬空，缺失 5.1kΩ 下拉电阻",
                        description=(
                            f"Type-C 器件 {comp.designator} 的 {cc_label} ({cc_pin_name}) 引脚完全悬空未接 5.1kΩ 下拉电阻到 {gnd_net}，"
                            "使用双头 Type-C (C-to-C) 供电线时充电头无法识别受电设备（UFP），将完全无 5V VBUS 输出。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[target_net],
                        evidence={"connector": comp.designator, "pin": cc_pin_name, "net": "", "pin_missing_net": True},
                        auto_fixable=True,
                        suggested_actions=[
                            EcoActionHint(
                                action_type="add_pull_resistor",
                                target_designator=comp.designator,
                                target_net=target_net,
                                params={
                                    "pin_name": cc_pin_name,
                                    "pin_missing_net": True,
                                    "ohms": 5100.0,
                                    "rail": gnd_net,
                                    "footprint": "0603",
                                    "preferred_lcsc": "C23186",
                                },
                                reason=f"从 {comp.designator}.{cc_pin_name} 引出网络 {target_net} 并补全 5.1kΩ 基础库下拉电阻至 {gnd_net}。",
                            )
                        ],
                    )
                )
                continue

            if _has_pd_controller_on_net(ir, cc_net):
                continue

            # Skip UFP pull-down requirement if this port is configured as a DFP/Source with Rp pull-up
            if _has_dfp_pullup_on_net(ir, cc_net):
                continue

            gnd_resistors: list[ComponentIR] = []
            for peer in ir.components_on_net(cc_net):
                if peer.category != "resistor":
                    continue
                other = ir.other_net_of_two_pin(peer, cc_net)
                if other and is_ground_net(other):
                    gnd_resistors.append(peer)

            if not gnd_resistors:
                findings.append(
                    Finding(
                        rule_id="R1_USBC_CC_MISSING_PULLDOWN",
                        rule_group="R1_USBC",
                        severity=Severity.CRITICAL,
                        title=f"{comp.designator} 的 {cc_label} 网络 ({cc_net}) 缺失 5.1kΩ 下拉电阻",
                        description=(
                            f"网络 {cc_net} 未检测到接至 {gnd_net} 的 5.1kΩ 下拉电阻，使用 C-to-C 充电线将无法触发供电。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[cc_net],
                        evidence={"connector": comp.designator, "pin": cc_label, "net": cc_net},
                        auto_fixable=True,
                        suggested_actions=[
                            EcoActionHint(
                                action_type="add_pull_resistor",
                                target_designator=comp.designator,
                                target_net=cc_net,
                                params={
                                    "pin_name": cc_label,
                                    "pin_missing_net": False,
                                    "ohms": 5100.0,
                                    "rail": gnd_net,
                                    "footprint": "0603",
                                    "preferred_lcsc": "C23186",
                                },
                                reason=f"在 {cc_net} 与 {gnd_net} 间补全 5.1kΩ (C23186) 下拉电阻。",
                            )
                        ],
                    )
                )
            else:
                res = gnd_resistors[0]
                ohms = res.resistance_ohms
                if ohms is not None and not (4590.0 <= ohms <= 5610.0):
                    findings.append(
                        Finding(
                            rule_id="R1_USBC_CC_WRONG_VALUE",
                            rule_group="R1_USBC",
                            severity=Severity.ERROR,
                            title=f"{comp.designator} {cc_label} 下拉电阻 {res.designator} 阻值错误 ({format_ohms(ohms)})",
                            description=(
                                f"Type-C UFP 规范要求 Rd = 5.1kΩ (±10%)，当前 {res.designator} 为 {format_ohms(ohms)}，"
                                "可能导致部分电源适配器识别异常。"
                            ),
                            component_designators=[comp.designator, res.designator],
                            net_names=[cc_net],
                            evidence={
                                "connector": comp.designator,
                                "resistor": res.designator,
                                "actual_ohms": ohms,
                                "expected_ohms": 5100.0,
                            },
                            auto_fixable=True,
                            suggested_actions=[
                                EcoActionHint(
                                    action_type="update_resistor_value",
                                    target_designator=res.designator,
                                    target_net=cc_net,
                                    params={
                                        "target_ohms": 5100.0,
                                        "footprint": res.normalized_footprint or "0603",
                                        "preferred_lcsc": "C23186",
                                    },
                                    reason=f"将 {res.designator} 原地替换为 5.1kΩ 基础库电阻。",
                                )
                            ],
                        )
                    )

        # VBUS protection hint
        vbus_pins = comp.find_pins_matching("VBUS")
        vbus_nets = {p.net for p in vbus_pins if p.net}
        for vnet in sorted(vbus_nets):
            has_prot = any(
                peer.category == "diode"
                or any(h in f"{peer.designator} {peer.name} {peer.description}".upper() for h in _PROTECTION_HINTS)
                for peer in ir.components_on_net(vnet)
            )
            if not has_prot:
                findings.append(
                    Finding(
                        rule_id="R1_USBC_VBUS_NO_PROTECTION",
                        rule_group="R1_USBC",
                        severity=Severity.INFO,
                        title=f"{comp.designator} 的 VBUS 网络 ({vnet}) 未检测到 ESD/TVS 或过流保护器件",
                        description=(
                            f"外部 USB 接口 {vnet} 直接接入后级电路，建议根据产品可靠性要求增加 5V TVS 管或自恢复保险丝。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[vnet],
                        evidence={"connector": comp.designator, "vbus_net": vnet},
                        auto_fixable=False,
                    )
                )

    return findings
