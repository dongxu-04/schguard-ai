"""R6: Common MCU minimum-system checks (ESP32/STM32 reset pull-up/RC and floating BOOT pins)."""

from __future__ import annotations

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.units import is_ground_net

_MCU_FAMILIES = ("ESP32", "ESP8266", "STM32", "GD32", "RP2040", "NRF52", "CH32", "ATMEGA")
_RESET_PIN_NAMES = {"EN", "NRST", "NRESET", "RESET", "RST", "CHIP_PU", "CHIP_EN", "RUN"}
_BOOT_PIN_NAMES = {"BOOT0", "BOOT", "IO0", "GPIO0", "BOOT_SEL"}


def _identify_mcu_family(comp: ComponentIR) -> str | None:
    if comp.category != "ic":
        return None
    text = f"{comp.name} {comp.mpn} {comp.value} {comp.description}".upper()
    for fam in _MCU_FAMILIES:
        if fam in text:
            return fam
    return None


def check_r6_mcu_minsys(ir: SchematicIR) -> list[Finding]:
    """Audit common MCU reset pull-up/RC delay and floating boot-mode strapping pins."""
    findings: list[Finding] = []

    for comp in ir.components:
        family = _identify_mcu_family(comp)
        if not family:
            continue

        # --- 1. Reset / EN pin checks ---
        reset_pins = [p for p in comp.pins.values() if p.name.upper() in _RESET_PIN_NAMES]
        for rpin in reset_pins:
            rnet_name = rpin.net
            has_pullup = False
            has_cap = False
            if rnet_name:
                for peer in ir.components_on_net(rnet_name):
                    other = ir.other_net_of_two_pin(peer, rnet_name)
                    if not other:
                        continue
                    other_net = ir.nets.get(other)
                    if peer.category == "resistor" and other_net and other_net.is_power:
                        has_pullup = True
                    if peer.category == "capacitor" and is_ground_net(other):
                        has_cap = True

            # ESP32 / ESP8266 strictly need pull-up + RC delay on EN/CHIP_PU; STM32 needs NRST filter cap
            need_pullup = family in {"ESP32", "ESP8266", "RP2040", "CH32", "ATMEGA"}
            if not rnet_name or (need_pullup and not has_pullup):
                target_rail = "3V3"
                v_sup = ir.component_supply_voltage(comp)
                if v_sup and 4.5 <= v_sup <= 5.5:
                    target_rail = "5V"
                findings.append(
                    Finding(
                        rule_id="R6_MCU_RESET_MISSING_PULLUP",
                        rule_group="R6_MCU",
                        severity=Severity.ERROR,
                        title=f"MCU {comp.designator} ({family}) 复位脚 {rpin.name} 缺失上拉电阻",
                        description=(
                            f"{family} 的 {rpin.name} 引脚若未接上拉电阻（典型 10kΩ + 0.1~1uF RC 延迟）将长期处于低电平或不确定态，导致芯片无法可靠启动。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[rnet_name] if rnet_name else [f"{comp.designator}_{rpin.name}"],
                        evidence={
                            "mcu": comp.designator,
                            "family": family,
                            "pin": rpin.name,
                            "net": rnet_name,
                            "has_pullup": has_pullup,
                            "has_rc_cap": has_cap,
                        },
                        auto_fixable=True,
                        suggested_actions=[
                            EcoActionHint(
                                action_type="add_reset_rc",
                                target_designator=comp.designator,
                                target_net=rnet_name or f"{comp.designator}_{rpin.name}",
                                params={
                                    "pin_name": rpin.name,
                                    "ohms": 10000.0,
                                    "rail": target_rail,
                                    "cap": "100nF",
                                    "preferred_res_lcsc": "C25804",
                                    "preferred_cap_lcsc": "C14663",
                                },
                                reason=f"为 {comp.designator}.{rpin.name} 补全 10kΩ 上拉电阻至 {target_rail}（及复位去耦电容）。",
                            )
                        ],
                    )
                )
            elif not has_cap:
                findings.append(
                    Finding(
                        rule_id="R6_MCU_RESET_MISSING_CAP",
                        rule_group="R6_MCU",
                        severity=Severity.WARNING,
                        title=f"MCU {comp.designator} ({family}) 复位脚 {rpin.name} 缺失对地 RC 滤波电容",
                        description=(
                            f"网络 {rnet_name} 缺少对 GND 的 0.1uF~1uF 复位延迟/抗干扰电容，上电时序抖动或 ESD 易引起误复位。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[rnet_name, "GND"],
                        evidence={"mcu": comp.designator, "pin": rpin.name, "net": rnet_name},
                        auto_fixable=True,
                        suggested_actions=[
                            EcoActionHint(
                                action_type="add_decoupling_cap",
                                target_designator=comp.designator,
                                target_net=rnet_name,
                                params={
                                    "capacitance": "100nF",
                                    "footprint": "0603",
                                    "preferred_lcsc": "C14663",
                                    "rail": rnet_name,
                                },
                                reason=f"在 {rnet_name} 与 GND 间补充 100nF 基础库复位滤波电容。",
                            )
                        ],
                    )
                )

        # --- 2. Floating BOOT pin checks ---
        boot_pins = [p for p in comp.pins.values() if p.name.upper() in _BOOT_PIN_NAMES]
        for bpin in boot_pins:
            bnet_name = bpin.net
            bnet = ir.nets.get(bnet_name) if bnet_name else None
            is_floating = (not bnet_name) or (bnet is not None and len(bnet.pins) <= 1)
            if is_floating:
                findings.append(
                    Finding(
                        rule_id="R6_MCU_BOOT_FLOATING",
                        rule_group="R6_MCU",
                        severity=Severity.WARNING,
                        title=f"MCU {comp.designator} ({family}) 启动引脚 {bpin.name} 悬空",
                        description=(
                            f"启动模式引脚 {bpin.name} 未通过电阻明确拉低/拉高或接按键，上电时受干扰可能随机进入 Bootloader 模式。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[bnet_name] if bnet_name else [],
                        evidence={"mcu": comp.designator, "family": family, "pin": bpin.name, "net": bnet_name},
                        auto_fixable=False,
                    )
                )

    return findings
