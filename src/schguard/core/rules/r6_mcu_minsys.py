"""R6: Common MCU minimum-system checks (reset pull-up/RC and floating BOOT strapping pins)."""

from __future__ import annotations

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.knowledge import ChipKnowledgeStore
from schguard.core.units import is_ground_net

_MCU_FAMILIES = ("ESP32-C3", "ESP32-S3", "ESP32-S2", "ESP32", "ESP8266", "STM32", "GD32", "RP2040", "NRF52", "CH32", "ATMEGA")
_RESET_PIN_NAMES = {"EN", "NRST", "NRESET", "RESET", "RST", "CHIP_PU", "CHIP_EN", "RUN"}
_DEFAULT_BOOT_PIN_NAMES = {"BOOT0", "BOOT", "IO0", "GPIO0", "BOOT_SEL"}


def _identify_mcu_family(comp: ComponentIR) -> str | None:
    if comp.category != "ic":
        return None
    text = f"{comp.name} {comp.mpn} {comp.value} {comp.description}".upper()
    for fam in _MCU_FAMILIES:
        if fam in text:
            return fam
    return None


def check_r6_mcu_minsys(ir: SchematicIR, knowledge: ChipKnowledgeStore | None = None) -> list[Finding]:
    """Audit common MCU reset pull-up/RC delay and floating boot-mode strapping pins."""
    store = knowledge or ChipKnowledgeStore()
    findings: list[Finding] = []
    gnd_net = ir.preferred_ground_net()

    for comp in ir.components:
        family = _identify_mcu_family(comp)
        spec = store.resolve_spec(comp)
        if not family and not spec.reset_pin and not spec.boot_pins:
            continue
        fam_label = family or comp.mpn or comp.name

        # --- 1. Reset / EN pin checks ---
        reset_names = {spec.reset_pin.upper()} if spec.reset_pin else _RESET_PIN_NAMES
        reset_pins = [p for p in comp.pins.values() if p.name.upper() in reset_names]

        need_pullup = (
            spec.reset_needs_external_pullup
            if spec.reset_needs_external_pullup is not None
            else (family in {"ESP32-C3", "ESP32-S3", "ESP32-S2", "ESP32", "ESP8266", "RP2040", "CH32", "ATMEGA"})
        )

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

            target_net = rnet_name or f"{comp.designator}_{rpin.name}"
            pin_missing_net = not bool(rnet_name)

            if need_pullup and (not rnet_name or not has_pullup):
                target_rail, _ = ir.preferred_power_rail(comp, fallback_voltage=3.3)
                findings.append(
                    Finding(
                        rule_id="R6_MCU_RESET_MISSING_PULLUP",
                        rule_group="R6_MCU",
                        severity=Severity.ERROR,
                        title=f"MCU {comp.designator} ({fam_label}) 复位脚 {rpin.name} 缺失上拉电阻",
                        description=(
                            f"{fam_label} 的 {rpin.name} 引脚若未接上拉电阻（典型 10kΩ + 0.1~1uF RC 延迟）"
                            "将长期处于低电平或不确定态，导致芯片无法可靠启动。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[target_net],
                        evidence={
                            "mcu": comp.designator,
                            "family": fam_label,
                            "pin": rpin.name,
                            "net": rnet_name,
                            "pin_missing_net": pin_missing_net,
                            "has_pullup": has_pullup,
                            "has_rc_cap": has_cap,
                        },
                        auto_fixable=True,
                        suggested_actions=[
                            EcoActionHint(
                                action_type="add_reset_rc",
                                target_designator=comp.designator,
                                target_net=target_net,
                                params={
                                    "pin_name": rpin.name,
                                    "pin_missing_net": pin_missing_net,
                                    "ohms": 10000.0,
                                    "rail": target_rail,
                                    "ground_net": gnd_net,
                                    "cap": "100nF",
                                    "preferred_res_lcsc": "C25804",
                                    "preferred_cap_lcsc": "C14663",
                                },
                                reason=f"为 {comp.designator}.{rpin.name} 补全 10kΩ 上拉电阻至 {target_rail} 及对 {gnd_net} 100nF 滤波电容。",
                            )
                        ],
                    )
                )
            elif not has_cap:
                # For MCUs with internal pull-up (e.g. STM32/GD32 NRST) or pull-up already present, only add filter cap
                findings.append(
                    Finding(
                        rule_id="R6_MCU_RESET_MISSING_CAP",
                        rule_group="R6_MCU",
                        severity=Severity.WARNING,
                        title=f"MCU {comp.designator} ({fam_label}) 复位脚 {rpin.name} 缺失对地 RC 滤波电容",
                        description=(
                            f"复位引脚 {comp.designator}.{rpin.name}（网络 {target_net}）缺少对 {gnd_net} 的 0.1uF 复位滤波电容，"
                            "上电时序抖动或 ESD 易引起误复位。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[target_net, gnd_net],
                        evidence={
                            "mcu": comp.designator,
                            "pin": rpin.name,
                            "net": rnet_name,
                            "pin_missing_net": pin_missing_net,
                        },
                        auto_fixable=True,
                        suggested_actions=[
                            EcoActionHint(
                                action_type="add_decoupling_cap",
                                target_designator=comp.designator,
                                target_net=target_net,
                                params={
                                    "pin_name": rpin.name,
                                    "pin_missing_net": pin_missing_net,
                                    "capacitance": "100nF",
                                    "footprint": "0603",
                                    "preferred_lcsc": "C14663",
                                    "rail": target_net,
                                    "ground_net": gnd_net,
                                },
                                reason=f"在 {target_net} 与 {gnd_net} 间补充 100nF 基础库复位滤波电容。",
                            )
                        ],
                    )
                )

        # --- 2. Floating BOOT strapping pin checks ---
        boot_names = {b.upper() for b in spec.boot_pins} if spec.boot_pins else _DEFAULT_BOOT_PIN_NAMES
        boot_pins = [p for p in comp.pins.values() if p.name.upper() in boot_names]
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
                        title=f"MCU {comp.designator} ({fam_label}) 启动引脚 {bpin.name} 悬空",
                        description=(
                            f"启动模式引脚 {bpin.name} 未通过电阻明确拉低/拉高或接按键，上电时受干扰可能随机进入 Bootloader 模式。"
                        ),
                        component_designators=[comp.designator],
                        net_names=[bnet_name] if bnet_name else [],
                        evidence={"mcu": comp.designator, "family": fam_label, "pin": bpin.name, "net": bnet_name},
                        auto_fixable=False,
                    )
                )

    return findings
