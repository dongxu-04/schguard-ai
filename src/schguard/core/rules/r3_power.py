"""R3: Power-tree checks (DCDC FB divider math, LDO dropout margin, and decoupling capacitors)."""

from __future__ import annotations

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, SchematicIR, Severity
from schguard.core.units import format_ohms, is_ground_net, solve_feedback_divider

# Well-known regulator feedback reference voltages (Vref in Volts)
KNOWN_DCDC_VREF: dict[str, float] = {
    "SY8089": 0.6,
    "SY8088": 0.6,
    "SY8113": 0.6,
    "SY8120": 0.6,
    "MT3608": 0.6,
    "MT2492": 0.6,
    "TLV62569": 0.6,
    "TPS54302": 0.6,
    "RY8411": 0.6,
    "ETA1471": 0.6,
    "JW5026": 0.6,
    "JW5068": 0.6,
    "TPS562201": 0.768,
    "TPS563201": 0.768,
    "TPS563200": 0.765,
    "MP2359": 0.81,
    "MP1584": 0.8,
    "MP2307": 0.925,
    "MP2315": 0.8,
    "MP1470": 0.8,
    "TPS54331": 0.8,
    "TPS5430": 1.221,
    "LM2596": 1.23,
    "LM2576": 1.23,
    "XL1509": 1.23,
    "XL4015": 1.25,
    "AMS1117-ADJ": 1.25,
    "LM317": 1.25,
}

# Minimum dropout voltage (Volts) for common linear regulators
KNOWN_LDO_DROPOUT: dict[str, float] = {
    "AMS1117": 1.1,
    "LM1117": 1.1,
    "7805": 2.0,
    "LM7805": 2.0,
    "L7805": 2.0,
    "LM317": 1.7,
    "ME6211": 0.3,
    "XC6206": 0.35,
    "RT9013": 0.3,
    "AP2112": 0.3,
    "TPS736": 0.2,
}


def _lookup_vref(comp: ComponentIR) -> float | None:
    # Explicit override via component attribute if provided
    for key in ("Vref", "VREF", "FB_Vref"):
        raw = comp.raw_props.get(key)
        if raw is not None:
            try:
                return float(str(raw).upper().replace("V", "").strip())
            except ValueError:
                pass
    text = f"{comp.name} {comp.mpn} {comp.value} {comp.description}".upper()
    for model, vref in KNOWN_DCDC_VREF.items():
        if model in text:
            return vref
    # Generic fallback for adjustable switching regulators with FB pin
    if any(k in text for k in ("BUCK", "DCDC", "DC-DC", "降压", "升压", "SWITCH")):
        return 0.6
    return None


def _lookup_ldo_dropout(comp: ComponentIR) -> tuple[str, float] | None:
    text = f"{comp.name} {comp.mpn} {comp.value} {comp.description}".upper()
    for model, drop in KNOWN_LDO_DROPOUT.items():
        if model in text:
            return model, drop
    return None


def _has_decoupling_cap(ir: SchematicIR, rail_net_name: str) -> bool:
    for peer in ir.components_on_net(rail_net_name):
        if peer.category != "capacitor":
            continue
        other = ir.other_net_of_two_pin(peer, rail_net_name)
        if other and is_ground_net(other):
            return True
    return False


def check_r3_power(ir: SchematicIR) -> list[Finding]:
    """Audit DCDC FB feedback divider math, LDO dropout margin, and rail decoupling capacitors."""
    findings: list[Finding] = []
    checked_decouple_rails: set[str] = set()

    for comp in ir.components:
        if comp.category != "ic":
            continue

        # --- 1. DCDC / Regulator FB feedback divider math ---
        fb_pins = [p for p in comp.pins.values() if p.name.upper() in {"FB", "VFB", "ADJ", "FEEDBACK"}]
        if fb_pins and fb_pins[0].net:
            fb_net = fb_pins[0].net
            vref = _lookup_vref(comp)
            r_top: ComponentIR | None = None
            r_bot: ComponentIR | None = None
            vout_net_name = ""

            for peer in ir.components_on_net(fb_net):
                if peer.category != "resistor":
                    continue
                other = ir.other_net_of_two_pin(peer, fb_net)
                if not other:
                    continue
                if is_ground_net(other):
                    r_bot = peer
                else:
                    other_net = ir.nets.get(other)
                    if other_net and (other_net.is_power or other_net.inferred_voltage is not None):
                        r_top = peer
                        vout_net_name = other

            if vref and r_top and r_bot and r_top.resistance_ohms and r_bot.resistance_ohms and vout_net_name:
                vout_net = ir.nets.get(vout_net_name)
                vtarget = vout_net.inferred_voltage if vout_net else None
                if vtarget and vtarget > vref:
                    vcalc = vref * (1.0 + r_top.resistance_ohms / r_bot.resistance_ohms)
                    rel_err = (vcalc - vtarget) / vtarget
                    if abs(rel_err) > 0.05:
                        rec_rtop, rec_rbot, rec_vout = solve_feedback_divider(
                            vref, vtarget, r_bot_fixed=r_bot.resistance_ohms
                        )
                        rec_err_pct = round(((rec_vout - vtarget) / vtarget) * 100.0, 2)
                        findings.append(
                            Finding(
                                rule_id="R3_DCDC_FB_DIVIDER_ERROR",
                                rule_group="R3_POWER",
                                severity=Severity.CRITICAL,
                                title=(
                                    f"{comp.designator} 反馈分压电压严重偏差："
                                    f"标称 {vout_net_name} ({vtarget:.2f}V)，实算 {vcalc:.2f}V ({rel_err * 100:+.1f}%)"
                                ),
                                description=(
                                    f"根据 Vout = Vref × (1 + R_top / R_bot)，"
                                    f"取 Vref={vref}V、{r_top.designator}={format_ohms(r_top.resistance_ohms)}、"
                                    f"{r_bot.designator}={format_ohms(r_bot.resistance_ohms)}，"
                                    f"理论输出为 {vcalc:.3f}V，相对目标 {vtarget:.2f}V 偏差 {rel_err * 100:+.1f}%（超 ±5% 阈值），"
                                    f"将导致后级器件过压烧毁或欠压无法启动。"
                                ),
                                component_designators=[comp.designator, r_top.designator, r_bot.designator],
                                net_names=[vout_net_name, fb_net],
                                evidence={
                                    "regulator": comp.designator,
                                    "vref": vref,
                                    "r_top_designator": r_top.designator,
                                    "r_top_ohms": r_top.resistance_ohms,
                                    "r_bot_designator": r_bot.designator,
                                    "r_bot_ohms": r_bot.resistance_ohms,
                                    "vout_target": vtarget,
                                    "vout_calculated": round(vcalc, 4),
                                    "error_pct": round(rel_err * 100.0, 2),
                                    "recommended_r_top_ohms": rec_rtop,
                                    "recommended_vout": rec_vout,
                                    "recommended_error_pct": rec_err_pct,
                                },
                                auto_fixable=True,
                                suggested_actions=[
                                    EcoActionHint(
                                        action_type="update_resistor_value",
                                        target_designator=r_top.designator,
                                        target_net=fb_net,
                                        params={
                                            "target_ohms": rec_rtop,
                                            "footprint": r_top.normalized_footprint or "0603",
                                            "expected_vout": rec_vout,
                                        },
                                        reason=(
                                            f"保持 {r_bot.designator}={format_ohms(rec_rbot)} 不变，"
                                            f"将上分压电阻 {r_top.designator} 修正为 {format_ohms(rec_rtop)}，"
                                            f"输出收敛至 {rec_vout:.3f}V ({rec_err_pct:+.2f}%)。"
                                        ),
                                    )
                                ],
                            )
                        )

                    # Also verify output decoupling cap on this regulator rail
                    if vout_net_name not in checked_decouple_rails:
                        checked_decouple_rails.add(vout_net_name)
                        if not _has_decoupling_cap(ir, vout_net_name):
                            findings.append(
                                Finding(
                                    rule_id="R3_POWER_MISSING_DECOUPLING",
                                    rule_group="R3_POWER",
                                    severity=Severity.WARNING,
                                    title=f"电源输出轨 {vout_net_name} 缺失输出滤波/去耦电容",
                                    description=(
                                        f"稳压器 {comp.designator} 输出网络 {vout_net_name} 未检测到对 GND 的滤波/去耦电容，"
                                        "会导致开关纹波暴增或环路振荡不稳定。"
                                    ),
                                    component_designators=[comp.designator],
                                    net_names=[vout_net_name, "GND"],
                                    evidence={"regulator": comp.designator, "rail": vout_net_name},
                                    auto_fixable=True,
                                    suggested_actions=[
                                        EcoActionHint(
                                            action_type="add_decoupling_cap",
                                            target_designator=comp.designator,
                                            target_net=vout_net_name,
                                            params={
                                                "capacitance": "10uF",
                                                "footprint": "0603",
                                                "preferred_lcsc": "C19702",
                                                "rail": vout_net_name,
                                            },
                                            reason=f"在 {vout_net_name} 与 GND 间补充基础库滤波电容。",
                                        )
                                    ],
                                )
                            )

        # --- 2. LDO dropout margin check ---
        ldo_info = _lookup_ldo_dropout(comp)
        if ldo_info:
            ldo_model, min_drop = ldo_info
            in_pins = [p for p in comp.pins.values() if p.name.upper() in {"IN", "VIN", "VI", "INPUT"}]
            out_pins = [p for p in comp.pins.values() if p.name.upper() in {"OUT", "VOUT", "VO", "OUTPUT"}]
            if in_pins and out_pins and in_pins[0].net and out_pins[0].net:
                in_net = ir.nets.get(in_pins[0].net)
                out_net = ir.nets.get(out_pins[0].net)
                if (
                    in_net
                    and out_net
                    and in_net.inferred_voltage is not None
                    and out_net.inferred_voltage is not None
                ):
                    headroom = round(in_net.inferred_voltage - out_net.inferred_voltage, 3)
                    if headroom < min_drop:
                        findings.append(
                            Finding(
                                rule_id="R3_LDO_DROPOUT_INSUFFICIENT",
                                rule_group="R3_POWER",
                                severity=Severity.CRITICAL,
                                title=(
                                    f"LDO {comp.designator} ({ldo_model}) 压差裕量不足："
                                    f"{in_net.name}({in_net.inferred_voltage}V) -> {out_net.name}({out_net.inferred_voltage}V)"
                                ),
                                description=(
                                    f"{ldo_model} 典型最小压差约 {min_drop}V，当前输入输出压差仅 {headroom}V，"
                                    "满载时输出电压将无法稳压而跌落。"
                                ),
                                component_designators=[comp.designator],
                                net_names=[in_net.name, out_net.name],
                                evidence={
                                    "ldo": comp.designator,
                                    "model": ldo_model,
                                    "vin": in_net.inferred_voltage,
                                    "vout": out_net.inferred_voltage,
                                    "headroom": headroom,
                                    "min_dropout": min_drop,
                                },
                                auto_fixable=False,
                                blocked_reason="解决 LDO 压差不足需更换低压差型号（如 ME6211/AP2112，引脚可能不同）或提高输入电压。",
                                suggested_actions=[
                                    EcoActionHint(
                                        action_type="manual_tradeoff",
                                        target_designator=comp.designator,
                                        reason="更换为超低压差 LDO（Dropout <= 0.3V）或提高上级供电电压。",
                                    )
                                ],
                            )
                        )
                    if out_net.name not in checked_decouple_rails:
                        checked_decouple_rails.add(out_net.name)
                        if not _has_decoupling_cap(ir, out_net.name):
                            findings.append(
                                Finding(
                                    rule_id="R3_POWER_MISSING_DECOUPLING",
                                    rule_group="R3_POWER",
                                    severity=Severity.WARNING,
                                    title=f"LDO 输出轨 {out_net.name} 缺失去耦电容",
                                    description=f"LDO {comp.designator} 输出 {out_net.name} 未检测到对 GND 的去耦电容。",
                                    component_designators=[comp.designator],
                                    net_names=[out_net.name, "GND"],
                                    evidence={"regulator": comp.designator, "rail": out_net.name},
                                    auto_fixable=True,
                                    suggested_actions=[
                                        EcoActionHint(
                                            action_type="add_decoupling_cap",
                                            target_designator=comp.designator,
                                            target_net=out_net.name,
                                            params={
                                                "capacitance": "100nF",
                                                "footprint": "0603",
                                                "preferred_lcsc": "C14663",
                                                "rail": out_net.name,
                                            },
                                            reason=f"为 {out_net.name} 补充 100nF 基础库去耦电容。",
                                        )
                                    ],
                                )
                            )

    return findings
