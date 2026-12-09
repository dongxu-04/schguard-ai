"""R2: I2C open-drain pull-up checks and UART TX/RX miswire detection."""

from __future__ import annotations

import re

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, NetIR, SchematicIR, Severity
from schguard.core.knowledge import ChipKnowledgeStore
from schguard.core.units import format_ohms

_I2C_NET_RE = re.compile(r"(?:^|[_\-/])(I2C\d*|IIC\d*|SDA\d*|SCL\d*)(?:$|[_\-/])", re.IGNORECASE)
_UART_TX_RE = re.compile(r"(?:^|[_\-/])(TXD?\d*|UART\d*_TX)(?:$|[_\-/])", re.IGNORECASE)
_UART_RX_RE = re.compile(r"(?:^|[_\-/])(RXD?\d*|UART\d*_RX)(?:$|[_\-/])", re.IGNORECASE)


def _is_i2c_net(net: NetIR) -> bool:
    if net.is_ground or net.is_power:
        return False
    if _I2C_NET_RE.search(net.name):
        return True
    for pref in net.pins:
        pname = pref.pin_name.upper()
        if any(tok in pname for tok in ("SDA", "SCL")):
            return True
    return False


def _pick_target_logic_rail(ir: SchematicIR, net: NetIR) -> tuple[str, float | None]:
    """Choose the lowest positive supply rail among ICs attached to this I2C net."""
    candidates: list[tuple[float, str]] = []
    for comp in ir.components_on_net(net.name):
        if comp.category != "ic":
            continue
        for pin in comp.pins.values():
            pnet = ir.nets.get(pin.net)
            if pnet and pnet.is_power and pnet.inferred_voltage is not None and pnet.inferred_voltage > 0:
                candidates.append((pnet.inferred_voltage, pnet.name))
    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1], candidates[0][0]
    return ir.preferred_power_rail(fallback_voltage=3.3)


def check_r2_bus(ir: SchematicIR, knowledge: ChipKnowledgeStore | None = None) -> list[Finding]:
    """Audit I2C pull-up presence/range/domain and detect UART TX-TX / RX-RX direct miswires."""
    del knowledge
    findings: list[Finding] = []

    for net_name, net in sorted(ir.nets.items()):
        # --- I2C checks ---
        if _is_i2c_net(net):
            pullups: list[tuple[ComponentIR, NetIR]] = []
            for peer in ir.components_on_net(net_name):
                if peer.category != "resistor":
                    continue
                other_name = ir.other_net_of_two_pin(peer, net_name)
                if not other_name:
                    continue
                other_net = ir.nets.get(other_name)
                if other_net and other_net.is_power:
                    pullups.append((peer, other_net))

            target_rail, target_v = _pick_target_logic_rail(ir, net)

            if not pullups:
                ic_des = [c.designator for c in ir.components_on_net(net_name) if c.category == "ic"]
                findings.append(
                    Finding(
                        rule_id="R2_I2C_MISSING_PULLUP",
                        rule_group="R2_BUS",
                        severity=Severity.ERROR,
                        title=f"I2C 总线网络 {net_name} 缺失上拉电阻",
                        description=(
                            f"I2C 为开漏总线，网络 {net_name} 未检测到上拉至正电源轨的电阻，将导致总线无法拉高、通信完全失败。"
                        ),
                        component_designators=ic_des,
                        net_names=[net_name, target_rail],
                        evidence={"net": net_name, "recommended_rail": target_rail, "recommended_ohms": 4700.0},
                        auto_fixable=True,
                        suggested_actions=[
                            EcoActionHint(
                                action_type="add_pull_resistor",
                                target_net=net_name,
                                params={
                                    "ohms": 4700.0,
                                    "rail": target_rail,
                                    "footprint": "0603",
                                    "preferred_lcsc": "C23162",
                                },
                                reason=f"为 I2C 网络 {net_name} 补全 4.7kΩ 基础库上拉电阻至 {target_rail}。",
                            )
                        ],
                    )
                )
            else:
                res, rail_net = pullups[0]
                ohms = res.resistance_ohms
                if ohms is not None and (ohms < 1000.0 or ohms > 20000.0):
                    findings.append(
                        Finding(
                            rule_id="R2_I2C_PULLUP_OUT_OF_RANGE",
                            rule_group="R2_BUS",
                            severity=Severity.WARNING,
                            title=f"I2C 上拉电阻 {res.designator} 阻值越界 ({format_ohms(ohms)})",
                            description=(
                                f"网络 {net_name} 上拉电阻 {res.designator} 为 {format_ohms(ohms)}，"
                                "常规 I2C 推荐 2.2kΩ~10kΩ（典型 4.7kΩ）；过小增加灌电流，过大导致上升沿畸变。"
                            ),
                            component_designators=[res.designator],
                            net_names=[net_name, rail_net.name],
                            evidence={"resistor": res.designator, "actual_ohms": ohms, "recommended_ohms": 4700.0},
                            auto_fixable=True,
                            suggested_actions=[
                                EcoActionHint(
                                    action_type="update_resistor_value",
                                    target_designator=res.designator,
                                    target_net=net_name,
                                    params={
                                        "target_ohms": 4700.0,
                                        "footprint": res.normalized_footprint or "0603",
                                        "preferred_lcsc": "C23162",
                                    },
                                    reason=f"将 {res.designator} 调整为标准 4.7kΩ 基础库电阻。",
                                )
                            ],
                        )
                    )

                if rail_net.inferred_voltage is not None and target_v is not None:
                    if rail_net.inferred_voltage > target_v + 0.4:
                        findings.append(
                            Finding(
                                rule_id="R2_I2C_PULLUP_DOMAIN_MISMATCH",
                                rule_group="R2_BUS",
                                severity=Severity.CRITICAL,
                                title=f"I2C 网络 {net_name} 上拉电源域过高 ({rail_net.name}={rail_net.inferred_voltage}V > {target_v}V)",
                                description=(
                                    f"上拉电阻 {res.designator} 接至 {rail_net.name} ({rail_net.inferred_voltage}V)，"
                                    f"高于该总线上器件供电轨 ({target_rail}={target_v}V)，存在经 ESD 钳位二极管倒灌烧片风险。"
                                ),
                                component_designators=[res.designator],
                                net_names=[net_name, rail_net.name, target_rail],
                                evidence={
                                    "resistor": res.designator,
                                    "pullup_rail": rail_net.name,
                                    "pullup_v": rail_net.inferred_voltage,
                                    "ic_min_v": target_v,
                                },
                                auto_fixable=False,
                                blocked_reason="修改上拉电源轨前需确认总线上是否另有高压器件要求双向电平转换。",
                                suggested_actions=[
                                    EcoActionHint(
                                        action_type="manual_tradeoff",
                                        target_designator=res.designator,
                                        target_net=net_name,
                                        reason=f"若全总线兼容 {target_v}V 则改上拉至 {target_rail}；否则增加 MOSFET 双向电平转换电路。",
                                    )
                                ],
                            )
                        )

        # --- UART TX-TX / RX-RX miswire detection (honest manual tradeoff) ---
        if net.is_ground or net.is_power:
            continue
        tx_ics: list[str] = []
        rx_ics: list[str] = []
        for pref in net.pins:
            comp = ir.component_by_designator(pref.designator)
            if not comp or comp.category != "ic":
                continue
            pname = pref.pin_name.upper()
            if _UART_TX_RE.search(pname):
                tx_ics.append(f"{comp.designator}.{pref.pin_name}")
            elif _UART_RX_RE.search(pname):
                rx_ics.append(f"{comp.designator}.{pref.pin_name}")

        if len(tx_ics) >= 2 and not rx_ics:
            des_list = sorted({item.split(".")[0] for item in tx_ics})
            findings.append(
                Finding(
                    rule_id="R2_UART_TX_TO_TX",
                    rule_group="R2_BUS",
                    severity=Severity.ERROR,
                    title=f"UART 疑似直连冲突：网络 {net_name} 同时连接多个 TX 引脚 ({', '.join(tx_ics)})",
                    description=(
                        f"网络 {net_name} 连接了 {', '.join(tx_ics)} 两个发送引脚而无接收引脚，"
                        "不仅无法通信，且两路推挽输出电平冲突可能损坏 IO 口。"
                    ),
                    component_designators=des_list,
                    net_names=[net_name],
                    evidence={"net": net_name, "tx_pins": tx_ics},
                    auto_fixable=False,
                    blocked_reason="UART 交叉互换需工程师确认哪一端命名基准正确及对应 RX 网络位置，严禁盲目重命名网络。",
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_net=net_name,
                            params={"pins": tx_ics},
                            reason="核对芯片引脚定义，将一端 UART TX 与对应 RX 网络标签交叉互换。",
                        )
                    ],
                )
            )
        elif len(rx_ics) >= 2 and not tx_ics:
            des_list = sorted({item.split(".")[0] for item in rx_ics})
            findings.append(
                Finding(
                    rule_id="R2_UART_RX_TO_RX",
                    rule_group="R2_BUS",
                    severity=Severity.ERROR,
                    title=f"UART 疑似直连冲突：网络 {net_name} 同时连接多个 RX 引脚 ({', '.join(rx_ics)})",
                    description=(
                        f"网络 {net_name} 仅连接了 {', '.join(rx_ics)} 两个接收引脚而无发送端驱动，UART 链路无法收到数据。"
                    ),
                    component_designators=des_list,
                    net_names=[net_name],
                    evidence={"net": net_name, "rx_pins": rx_ics},
                    auto_fixable=False,
                    blocked_reason="UART 交叉互换需工程师确认哪一端命名基准正确及对应 TX 网络位置，严禁盲目重命名网络。",
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_net=net_name,
                            params={"pins": rx_ics},
                            reason="核对芯片引脚定义，将一端 UART RX 与对应 TX 网络标签交叉互换。",
                        )
                    ],
                )
            )

    return findings
