"""R3: Power-tree checks (datasheet/L1-grounded DCDC FB math, LDO dropout, IC supply range, decoupling)."""

from __future__ import annotations

from schguard.core.ir import ComponentIR, EcoActionHint, Finding, NetIR, PinConnection, SchematicIR, Severity
from schguard.core.knowledge import (
    CURATED_DCDC_VREF,
    CURATED_LDO_DROPOUT,
    ChipKnowledgeStore,
    describe_source,
)
from schguard.core.units import format_ohms, is_ground_net, solve_optimal_feedback_fix

# Backward-compatible aliases
KNOWN_DCDC_VREF = {k: v[0] for k, v in CURATED_DCDC_VREF.items()}
KNOWN_LDO_DROPOUT = dict(CURATED_LDO_DROPOUT)

_POWER_IC_HINTS = (
    "TP405",
    "LP406",
    "ETA600",
    "BQ24",
    "BQ25",
    "MCP738",
    "RT90",
    "RT91",
    "AMS1117",
    "ME62",
    "XC62",
    "AP2112",
    "HT73",
    "LM1117",
    "SY80",
    "MP1584",
    "MP23",
    "TPS54",
    "TPS62",
    "TPS63",
    "MT3608",
    "XL40",
    "LM2596",
    "LDO",
    "BUCK",
    "BOOST",
    "CHARGER",
    "充电",
    "稳压",
    "DCDC",
    "DC-DC",
)
_POWER_IN_PIN_NAMES = {"IN", "VIN", "VI", "VCC", "VBUS", "INPUT"}
_DEDICATED_POWER_OUT_PIN_NAMES = {"VOUT", "VO", "BAT", "VBAT", "VREG", "VSYS", "LDO_OUT"}
_SWITCHING_PIN_NAMES = {"SW", "LX", "SWC", "SWE", "SWITCH"}
_SWITCHING_IC_HINTS = (
    "MT3608",
    "MC34063",
    "SY80",
    "SY81",
    "MP1584",
    "MP23",
    "TPS54",
    "TPS56",
    "TPS62",
    "TPS63",
    "XL40",
    "XL1509",
    "LM2596",
    "LM2576",
    "BUCK",
    "BOOST",
    "升压",
    "降压",
)
_MAIN_POWER_NET_HINTS = ("BAT", "VBAT", "VBUS", "VIN", "VSYS", "VCC", "5V", "12V", "24V")


def _is_power_delivery_ic(comp: ComponentIR, store: ChipKnowledgeStore) -> bool:
    """Return True if this IC is a regulator, DCDC converter, or battery charger."""
    spec = store.resolve_spec(comp)
    text_upper = f"{comp.name} {comp.mpn} {comp.description}".upper()
    if (
        spec.dropout_v is not None
        or spec.vref_v is not None
        or spec.output_voltage_v is not None
        or any(h in text_upper for h in _POWER_IC_HINTS)
    ):
        return True
    has_in = any(p.name.upper() in _POWER_IN_PIN_NAMES for p in comp.pins.values())
    has_out = any(p.name.upper() in _DEDICATED_POWER_OUT_PIN_NAMES for p in comp.pins.values())
    return has_in and has_out


def _find_similar_named_nets(ir: SchematicIR, target_net: str) -> list[str]:
    """Find other named non-ground nets sharing a base power prefix (e.g. VBAT_SW <-> VBAT)."""
    up = target_net.strip().upper()
    if not up or up.startswith("$"):
        return []
    tokens = [t for t in up.replace("-", "_").split("_") if len(t) >= 3]
    matches: list[str] = []
    for name, net in sorted(ir.nets.items()):
        if name == target_net or net.is_ground or name.startswith("$"):
            continue
        other_up = name.strip().upper()
        if len(other_up) < 3:
            continue
        if (
            other_up in up
            or up in other_up
            or (tokens and any(other_up.startswith(tok) or tok.startswith(other_up) for tok in tokens))
        ):
            matches.append(name)
    return matches[:3]


def _ground_caps_on_rail(ir: SchematicIR, rail_net_name: str) -> list[ComponentIR]:
    caps: list[ComponentIR] = []
    for peer in ir.components_on_net(rail_net_name):
        if peer.category != "capacitor":
            continue
        other = ir.other_net_of_two_pin(peer, rail_net_name)
        if other and is_ground_net(other):
            caps.append(peer)
    return caps


def _has_decoupling_cap(ir: SchematicIR, rail_net_name: str) -> bool:
    return bool(_ground_caps_on_rail(ir, rail_net_name))


def _is_switching_regulator(comp: ComponentIR) -> bool:
    if comp.category != "ic":
        return False
    if any(p.name.strip().upper() in _SWITCHING_PIN_NAMES for p in comp.pins.values()):
        return True
    text_upper = f"{comp.name} {comp.mpn} {comp.description}".upper()
    return any(h in text_upper for h in _SWITCHING_IC_HINTS)


def _is_inverting_topology(comp: ComponentIR, vout_net_name: str) -> bool:
    if vout_net_name.strip().startswith("-"):
        return True
    for pin in comp.pins.values():
        if pin.name.strip().upper() in {"GND", "VSS"} and pin.net and not is_ground_net(pin.net):
            return True
    return False


def _collect_switching_output_rails(ir: SchematicIR, comp: ComponentIR, fb_vout_net: str = "") -> list[str]:
    """Identify DC output rails directly rectified/fed by a switching regulator."""
    rails: list[str] = []
    if fb_vout_net and not is_ground_net(fb_vout_net):
        rails.append(fb_vout_net)
    for pin in comp.pins.values():
        if pin.name.strip().upper() not in _SWITCHING_PIN_NAMES or not pin.net or is_ground_net(pin.net):
            continue
        for peer in ir.components_on_net(pin.net):
            if peer.category != "diode":
                continue
            other = ir.other_net_of_two_pin(peer, pin.net)
            if not other or is_ground_net(other):
                continue
            other_net = ir.nets.get(other)
            if other_net and (other_net.is_power or other_net.inferred_voltage is not None or not other.startswith("$")):
                if other not in rails:
                    rails.append(other)
    return rails


def _is_fuse_component(comp: ComponentIR) -> bool:
    des = comp.designator.strip().upper()
    if des.startswith("F") and not des.startswith("FB"):
        return True
    desc = f"{comp.name} {comp.mpn} {comp.description}".lower()
    return any(k in desc for k in ("保险丝", "fuse", "pptc", "自恢复"))


def _is_mechanical_switch(comp: ComponentIR) -> bool:
    if comp.category in {"ic", "resistor", "capacitor", "inductor", "diode", "led", "transistor"}:
        return False
    des = comp.designator.strip().upper()
    if des.startswith(("SW", "K", "S")) and not des.startswith(("SD", "SIM", "SMA")):
        if des.startswith("SW"):
            return True
    desc = f"{comp.name} {comp.mpn} {comp.description}".lower()
    return any(k in desc for k in ("拨动开关", "滑块开关", "船型开关", "翘板开关", "slide switch", "toggle switch", "双刀双掷", "单刀双掷", "电源开关"))


def _check_power_series_current_bottlenecks(ir: SchematicIR, store: ChipKnowledgeStore) -> list[Finding]:
    """Detect series mechanical switches on power/battery paths severely undersized relative to fuses or rails."""
    findings: list[Finding] = []
    for comp in ir.components:
        if not _is_mechanical_switch(comp):
            continue
        sw_amps = comp.current_rating_a
        if sw_amps is None or sw_amps <= 0:
            continue

        sw_nets = sorted(n for n in comp.pin_nets() if n and not is_ground_net(n))
        # Must sit in series between at least 2 distinct non-ground nets (excludes button-to-GND reset switches)
        if len(sw_nets) < 2:
            continue

        # 1. Check direct series fuse on any connected net
        series_fuses: list[tuple[ComponentIR, float, str]] = []
        touched_power_rails: list[str] = []
        for net_name in sw_nets:
            net_obj = ir.nets.get(net_name)
            net_up = net_name.strip().upper()
            if (net_obj and net_obj.is_power) or any(
                net_up == h or net_up.startswith(f"{h}_") or net_up.startswith(f"+{h}") or net_up.startswith(f"{h}1")
                for h in _MAIN_POWER_NET_HINTS
            ):
                touched_power_rails.append(net_name)

            for peer in ir.components_on_net(net_name):
                if peer.designator == comp.designator:
                    continue
                if _is_fuse_component(peer):
                    f_amps = peer.current_rating_a
                    if f_amps is not None and f_amps > 0:
                        series_fuses.append((peer, f_amps, net_name))
                    # Also look 1 hop past the fuse for the power rail name
                    other_f = ir.other_net_of_two_pin(peer, net_name)
                    if other_f and not is_ground_net(other_f):
                        other_up = other_f.strip().upper()
                        other_obj = ir.nets.get(other_f)
                        if (other_obj and other_obj.is_power) or any(
                            other_up == h or other_up.startswith(f"{h}_") or other_up.startswith(f"{h}1")
                            for h in _MAIN_POWER_NET_HINTS
                        ):
                            touched_power_rails.append(other_f)
                elif peer.category == "ic" and _is_power_delivery_ic(peer, store):
                    touched_power_rails.append(net_name)

        touched_power_rails = sorted(set(touched_power_rails))

        # Trigger A: series fuse has significantly higher rated hold current than the switch
        undersized_fuses = [(f, fa, n) for f, fa, n in series_fuses if sw_amps < fa * 0.8]
        if undersized_fuses:
            fuse_comp, fuse_amps, bridge_net = max(undersized_fuses, key=lambda x: x[1])
            ratio = round(fuse_amps / sw_amps, 1)
            findings.append(
                Finding(
                    rule_id="R3_POWER_SERIES_CURRENT_BOTTLENECK",
                    rule_group="R3_POWER",
                    severity=Severity.CRITICAL,
                    title=(
                        f"电源主干串联开关载流严重不足：{comp.designator} ({sw_amps * 1000:g}mA) "
                        f"串联 {fuse_comp.designator} ({fuse_amps:g}A)"
                    ),
                    description=(
                        f"机械开关 {comp.designator} ({comp.mpn or comp.name}，额定电流 {sw_amps * 1000:g}mA) "
                        f"经网络 {bridge_net} 直接串联在保险丝 {fuse_comp.designator} ({fuse_comp.mpn or fuse_comp.name}，"
                        f"保持电流 {fuse_amps:g}A) 所在的供电干路上，开关载流能力仅为同路径保险丝的 1/{ratio}。"
                        "在充电、升压启动或大电流负载脉冲下，开关触点会严重发热、压降过大甚至粘连烧毁。"
                    ),
                    component_designators=[comp.designator, fuse_comp.designator],
                    net_names=sorted(set(sw_nets + touched_power_rails)),
                    evidence={
                        "switch": comp.designator,
                        "switch_mpn": comp.mpn or comp.name,
                        "switch_lcsc": comp.lcsc_id,
                        "switch_current_a": sw_amps,
                        "fuse": fuse_comp.designator,
                        "fuse_current_a": fuse_amps,
                        "ratio_fuse_to_switch": ratio,
                        "bridge_net": bridge_net,
                        "power_rails": touched_power_rails,
                    },
                    auto_fixable=False,
                    blocked_reason="更换大电流电源开关或改用 P-MOS 软开关涉及封装与拓扑变更，已拦截自动修改。",
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_designator=comp.designator,
                            target_net=bridge_net,
                            reason=(
                                f"将 {comp.designator} 替换为额定电流 >= {fuse_amps:g}A（建议 >= 2A~3A）的电源拨动/船型开关，"
                                "或改用低内阻 P-MOSFET 主开关并由小开关仅控制栅极。"
                            ),
                        )
                    ],
                )
            )
            continue

        # Trigger B: directly on a main power rail feeding power/charger circuitry with <= 250mA switch rating
        if touched_power_rails and sw_amps <= 0.25:
            findings.append(
                Finding(
                    rule_id="R3_POWER_SERIES_CURRENT_BOTTLENECK",
                    rule_group="R3_POWER",
                    severity=Severity.CRITICAL,
                    title=(
                        f"电源主干串联开关载流偏低：{comp.designator} ({sw_amps * 1000:g}mA) 位于 {', '.join(touched_power_rails)}"
                    ),
                    description=(
                        f"开关 {comp.designator} ({comp.mpn or comp.name}) 串接在主供电路径 ({', '.join(touched_power_rails)})，"
                        f"但其额定电流仅 {sw_amps * 1000:g}mA（<= 250mA），存在触点过流发热或烧毁风险。"
                    ),
                    component_designators=[comp.designator],
                    net_names=sorted(set(sw_nets + touched_power_rails)),
                    evidence={
                        "switch": comp.designator,
                        "switch_mpn": comp.mpn or comp.name,
                        "switch_lcsc": comp.lcsc_id,
                        "switch_current_a": sw_amps,
                        "power_rails": touched_power_rails,
                    },
                    auto_fixable=False,
                    blocked_reason="更换大电流电源开关或改用 P-MOS 软开关涉及封装与拓扑变更，已拦截自动修改。",
                    suggested_actions=[
                        EcoActionHint(
                            action_type="manual_tradeoff",
                            target_designator=comp.designator,
                            target_net=touched_power_rails[0],
                            reason="核对整板最大峰值电流，更换匹配额定电流的电源开关或采用 MOSFET 功率通断方案。",
                        )
                    ],
                )
            )
    return findings


def check_r3_power(ir: SchematicIR, knowledge: ChipKnowledgeStore | None = None) -> list[Finding]:
    """Audit DCDC FB divider math, LDO dropout margin, IC supply limits, decoupling, bulk cap, and series bottlenecks."""
    store = knowledge or ChipKnowledgeStore()
    findings: list[Finding] = []
    checked_decouple_rails: set[str] = set()
    checked_bulk_cap_rails: set[str] = set()
    gnd_net = ir.preferred_ground_net()

    for comp in ir.components:
        if comp.category != "ic":
            continue

        spec = store.resolve_spec(comp)
        comp_text_upper = f"{comp.name} {comp.mpn} {comp.description}".upper()
        fb_vout_net = ""

        # --- 1. DCDC / Regulator FB feedback divider math (zero blind Vref guessing) ---
        fb_pin_names = {"FB", "VFB", "ADJ", "FEEDBACK", "VSENSE"}
        if "MC34063" in comp_text_upper:
            fb_pin_names = fb_pin_names | {"CII", "COMP"}
        fb_pins = [p for p in comp.pins.values() if p.name.upper() in fb_pin_names]
        if fb_pins and fb_pins[0].net:
            fb_net = fb_pins[0].net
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

            if vout_net_name:
                fb_vout_net = vout_net_name

            if (
                r_top
                and r_bot
                and r_top.resistance_ohms
                and r_bot.resistance_ohms
                and vout_net_name
                and not _is_inverting_topology(comp, vout_net_name)
            ):
                vout_net = ir.nets.get(vout_net_name)
                vtarget = vout_net.inferred_voltage if vout_net else None

                if spec.vref_v is None:
                    # NEVER blindly guess Vref = 0.6V! Request datasheet learning or user confirmation.
                    findings.append(
                        Finding(
                            rule_id="R3_DCDC_VREF_UNKNOWN",
                            rule_group="R3_POWER",
                            severity=Severity.INFO,
                            title=(
                                f"稳压器 {comp.designator} ({comp.mpn or comp.name}) 未收录基准电压 Vref，"
                                "需学习芯片数据手册后核算分压"
                            ),
                            description=(
                                f"检测到 {comp.designator} 存在反馈分压网络 ({r_top.designator}={format_ohms(r_top.resistance_ohms)}, "
                                f"{r_bot.designator}={format_ohms(r_bot.resistance_ohms)}, 目标轨 {vout_net_name})，"
                                "但内置知识库及 .esch2 属性均未收录其官方 Vref。为杜绝盲猜参数改坏电源，"
                                "请将芯片数据手册 PDF/文本放入工程 datasheets/ 目录并运行 schguard agent 自动学习。"
                            ),
                            component_designators=[comp.designator, r_top.designator, r_bot.designator],
                            net_names=[vout_net_name, fb_net],
                            evidence={
                                "regulator": comp.designator,
                                "mpn": comp.mpn or comp.name,
                                "lcsc_id": comp.lcsc_id,
                                "datasheet_url": comp.datasheet_url,
                                "r_top_designator": r_top.designator,
                                "r_top_ohms": r_top.resistance_ohms,
                                "r_bot_designator": r_bot.designator,
                                "r_bot_ohms": r_bot.resistance_ohms,
                                "vout_target": vtarget,
                                "needs_datasheet": True,
                            },
                            auto_fixable=False,
                            blocked_reason="缺失官方 Vref 基准参数，严禁盲猜自动改阻；提供数据手册后即可自动学习并精确修复。",
                        )
                    )
                elif vtarget and vtarget > spec.vref_v:
                    vref = spec.vref_v
                    vcalc = vref * (1.0 + r_top.resistance_ohms / r_bot.resistance_ohms)
                    rel_err = (vcalc - vtarget) / vtarget
                    if abs(rel_err) > 0.05:
                        fix_plan = solve_optimal_feedback_fix(
                            vref,
                            vtarget,
                            r_top_cur=r_top.resistance_ohms,
                            r_bot_cur=r_bot.resistance_ohms,
                        )
                        if fix_plan.target_role == "top":
                            target_res = r_top
                            target_ohms = fix_plan.r_top_ohms
                            kept_desc = f"{r_bot.designator}={format_ohms(fix_plan.r_bot_ohms)}"
                            role_cn = "上分压电阻"
                        else:
                            target_res = r_bot
                            target_ohms = fix_plan.r_bot_ohms
                            kept_desc = f"{r_top.designator}={format_ohms(fix_plan.r_top_ohms)}"
                            role_cn = "下分压电阻"

                        vref_ev = [
                            {"source": e.source, "page": e.page, "quote": e.quote}
                            for e in spec.evidence
                            if e.quote
                        ]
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
                                    f"依据规格 Vref={vref}V、{r_top.designator}={format_ohms(r_top.resistance_ohms)}、"
                                    f"{r_bot.designator}={format_ohms(r_bot.resistance_ohms)}，"
                                    f"理论输出为 {vcalc:.3f}V，相对目标 {vtarget:.2f}V 偏差 {rel_err * 100:+.1f}%（超 ±5% 阈值），"
                                    f"将导致后级器件过压烧毁或欠压无法启动。"
                                ),
                                component_designators=[comp.designator, r_top.designator, r_bot.designator],
                                net_names=[vout_net_name, fb_net],
                                evidence={
                                    "regulator": comp.designator,
                                    "vref": vref,
                                    "vref_source": spec.source_for("vref_v"),
                                    "vref_evidence": vref_ev[:2],
                                    "r_top_designator": r_top.designator,
                                    "r_top_ohms": r_top.resistance_ohms,
                                    "r_bot_designator": r_bot.designator,
                                    "r_bot_ohms": r_bot.resistance_ohms,
                                    "vout_target": vtarget,
                                    "vout_calculated": round(vcalc, 4),
                                    "error_pct": round(rel_err * 100.0, 2),
                                    "recommended_target_role": fix_plan.target_role,
                                    "recommended_target_designator": target_res.designator,
                                    "recommended_target_ohms": target_ohms,
                                    "recommended_r_top_ohms": fix_plan.r_top_ohms,
                                    "recommended_r_bot_ohms": fix_plan.r_bot_ohms,
                                    "recommended_vout": fix_plan.vout_calc,
                                    "recommended_error_pct": fix_plan.rel_err_pct,
                                },
                                auto_fixable=True,
                                suggested_actions=[
                                    EcoActionHint(
                                        action_type="update_resistor_value",
                                        target_designator=target_res.designator,
                                        target_net=fb_net,
                                        params={
                                            "target_ohms": target_ohms,
                                            "footprint": target_res.normalized_footprint or "0603",
                                            "expected_vout": fix_plan.vout_calc,
                                        },
                                        reason=(
                                            f"保持 {kept_desc} 不变，"
                                            f"将{role_cn} {target_res.designator} 修正为 {format_ohms(target_ohms)}，"
                                            f"输出收敛至 {fix_plan.vout_calc:.3f}V ({fix_plan.rel_err_pct:+.2f}%)。"
                                        ),
                                    )
                                ],
                            )
                        )

                # Verify output decoupling cap on this regulator rail regardless of Vref lookup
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
                                    f"稳压器 {comp.designator} 输出网络 {vout_net_name} 未检测到对 {gnd_net} 的滤波/去耦电容，"
                                    "会导致开关纹波暴增或环路振荡不稳定。"
                                ),
                                component_designators=[comp.designator],
                                net_names=[vout_net_name, gnd_net],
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
                                            "ground_net": gnd_net,
                                        },
                                        reason=f"在 {vout_net_name} 与 {gnd_net} 间补充基础库滤波电容。",
                                    )
                                ],
                            )
                        )

        # --- 1b. Switching regulator output bulk capacitance check (< 1uF warning) ---
        if _is_switching_regulator(comp):
            for sw_rail in _collect_switching_output_rails(ir, comp, fb_vout_net=fb_vout_net):
                if sw_rail in checked_bulk_cap_rails:
                    continue
                checked_bulk_cap_rails.add(sw_rail)
                g_caps = _ground_caps_on_rail(ir, sw_rail)
                if not g_caps:
                    continue
                cap_vals = [c.capacitance_farads for c in g_caps if c.capacitance_farads is not None]
                if not cap_vals:
                    continue
                max_cap_f = max(cap_vals)
                total_cap_f = sum(cap_vals)
                if max_cap_f < 1e-6 and total_cap_f < 1e-6:
                    cap_labels = [f"{c.designator}({c.value or '?'})" for c in g_caps]
                    series_inds = [
                        p.designator
                        for p in ir.components_on_net(sw_rail)
                        if p.category == "inductor"
                    ]
                    ind_hint = (
                        f" 检测到该节点后串接滤波电感 ({', '.join(sorted(series_inds))})，"
                        "将大容量电解/陶瓷储能电容放在后级电感之后会导致开关整流环路缺少紧邻的低 ESR 储能电容，"
                        "引起剧烈纹波、过冲及反馈采样失真。"
                        if series_inds
                        else " 开关电源输出端仅挂小容量高频旁路电容无法吸收开关脉冲电流，会导致输出纹波过大或环路振荡。"
                    )
                    findings.append(
                        Finding(
                            rule_id="R3_SWITCHING_OUTPUT_LOW_BULK_CAP",
                            rule_group="R3_POWER",
                            severity=Severity.WARNING,
                            title=(
                                f"开关电源 {comp.designator} 输出节点 {sw_rail} 缺少大容量储能电容 "
                                f"(当前总容值仅 {total_cap_f * 1e9:g}nF < 1uF)"
                            ),
                            description=(
                                f"开关稳压器 {comp.designator} ({comp.mpn or comp.name}) 的整流/反馈输出节点 {sw_rail} "
                                f"对地仅检测到 {', '.join(cap_labels)}（单颗最大 {max_cap_f * 1e6:g}uF，合计 {total_cap_f * 1e6:g}uF）。"
                                f"{ind_hint}"
                            ),
                            component_designators=[comp.designator, *[c.designator for c in g_caps]],
                            net_names=[sw_rail, gnd_net],
                            evidence={
                                "regulator": comp.designator,
                                "rail": sw_rail,
                                "caps": cap_labels,
                                "max_cap_uf": round(max_cap_f * 1e6, 4),
                                "total_cap_uf": round(total_cap_f * 1e6, 4),
                                "series_inductors": sorted(series_inds),
                            },
                            auto_fixable=False,
                            blocked_reason="补充开关电源主储能电容需结合纹波电流、耐压与环路补偿选型，已拦截自动修改。",
                            suggested_actions=[
                                EcoActionHint(
                                    action_type="manual_tradeoff",
                                    target_designator=comp.designator,
                                    target_net=sw_rail,
                                    reason=(
                                        f"在 {sw_rail} 与 {gnd_net} 间紧邻整流二极管增加至少 22uF~220uF 低 ESR 储能电容"
                                        "（如在 Pi 型 LC 滤波电感之前加主滤波电容）。"
                                    ),
                                )
                            ],
                        )
                    )

        # --- 2. LDO dropout margin check (L1 .esch2 'Voltage Dropout' + L2/L3 spec + curated) ---
        if spec.dropout_v is not None and spec.dropout_v > 0:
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
                    min_drop = spec.dropout_v
                    # On a negative rail the output is the pin closer to zero (−12 V in, −5 V out), so the
                    # two are subtracted the other way round. Positive rails keep in − out, which stays
                    # negative when an output rail sits above its input and must still be reported.
                    both_negative = in_net.inferred_voltage < 0 and out_net.inferred_voltage < 0
                    headroom = round(out_net.inferred_voltage - in_net.inferred_voltage if both_negative else in_net.inferred_voltage - out_net.inferred_voltage, 3)
                    if headroom < min_drop:
                        findings.append(
                            Finding(
                                rule_id="R3_LDO_DROPOUT_INSUFFICIENT",
                                rule_group="R3_POWER",
                                severity=Severity.CRITICAL,
                                title=(
                                    f"LDO {comp.designator} ({comp.mpn or comp.name}) 压差裕量不足："
                                    f"{in_net.name}({in_net.inferred_voltage}V) -> {out_net.name}({out_net.inferred_voltage}V)"
                                ),
                                description=(
                                    f"{comp.mpn or comp.name} 典型最小压差约 {min_drop}V（来源：{describe_source(spec.source_for('dropout_v'))}），"
                                    f"当前输入输出压差仅 {headroom}V，满载时输出电压将无法稳压而跌落。"
                                ),
                                component_designators=[comp.designator],
                                net_names=[in_net.name, out_net.name],
                                evidence={
                                    "ldo": comp.designator,
                                    "model": comp.mpn or comp.name,
                                    "vin": in_net.inferred_voltage,
                                    "vout": out_net.inferred_voltage,
                                    "headroom": headroom,
                                    "min_dropout": min_drop,
                                    "source": spec.source_for("dropout_v"),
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
                                    description=f"LDO {comp.designator} 输出 {out_net.name} 未检测到对 {gnd_net} 的去耦电容。",
                                    component_designators=[comp.designator],
                                    net_names=[out_net.name, gnd_net],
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
                                                "ground_net": gnd_net,
                                            },
                                            reason=f"为 {out_net.name} 补充 100nF 基础库去耦电容至 {gnd_net}。",
                                        )
                                    ],
                                )
                            )

        # --- 3. L1 IC Operating Supply Voltage Range check (uses embedded LCSC Voltage - Supply) ---
        if spec.vin_min_v is not None or spec.vin_max_v is not None:
            _neg_pin_names = {"VEE", "VNEG", "V-", "VCC-", "VDD-", "AVEE", "VS-"}
            pos_supplies: list[tuple[PinConnection, NetIR, float]] = []
            neg_supplies: list[tuple[PinConnection, NetIR, float]] = []
            for p in comp.pins.values():
                if not p.net:
                    continue
                pname = p.name.upper().strip()
                snet = ir.nets.get(p.net)
                if not snet or not snet.is_power or snet.inferred_voltage is None:
                    continue
                is_neg_pin = pname in _neg_pin_names or (
                    pname.endswith("-") and any(k in pname for k in ("VCC", "VDD", "VS", "V"))
                )
                is_pos_pin = (not is_neg_pin) and (
                    pname in {"IN", "VIN", "VI", "VCC", "VDD", "VSYS", "VDD3P3", "V+", "VS+"}
                    or "VCC" in pname
                    or "VDD" in pname
                )
                if is_neg_pin and snet.inferred_voltage < 0:
                    neg_supplies.append((p, snet, snet.inferred_voltage))
                elif is_pos_pin and snet.inferred_voltage > 0:
                    pos_supplies.append((p, snet, snet.inferred_voltage))

            # Dual-supply analog ICs (e.g. TL072 on +6V / -6V -> 12V total span) are checked by V+ - V-.
            if pos_supplies and neg_supplies:
                p_pos, net_pos, v_pos = max(pos_supplies, key=lambda item: item[2])
                p_neg, net_neg, v_neg = min(neg_supplies, key=lambda item: item[2])
                v_span = round(v_pos - v_neg, 3)
                if spec.vin_max_v is not None and v_span > spec.vin_max_v + 0.15:
                    findings.append(
                        Finding(
                            rule_id="R3_IC_SUPPLY_OUT_OF_RANGE",
                            rule_group="R3_POWER",
                            severity=Severity.CRITICAL,
                            title=(
                                f"器件 {comp.designator} ({comp.mpn or comp.name}) 双电源总压差过压："
                                f"{net_pos.name}({v_pos}V) - {net_neg.name}({v_neg}V) = {v_span}V > 上限 {spec.vin_max_v}V"
                            ),
                            description=(
                                f"双电源器件 {comp.designator} 正负供电跨度 {v_span}V"
                                f"（{p_pos.name}={net_pos.name}, {p_neg.name}={net_neg.name}）超过最大允许工作电压 "
                                f"{spec.vin_max_v}V（来源：{describe_source(spec.source_for('vin_max_v'))}），上电将直接损坏芯片。"
                            ),
                            component_designators=[comp.designator],
                            net_names=[net_pos.name, net_neg.name],
                            evidence={
                                "ic": comp.designator,
                                "pin": f"{p_pos.name}/{p_neg.name}",
                                "rail": f"{net_pos.name}/{net_neg.name}",
                                "actual_v": v_span,
                                "vin_min_v": spec.vin_min_v,
                                "vin_max_v": spec.vin_max_v,
                            },
                            auto_fixable=False,
                            blocked_reason="供电轨超压需调整供电树或更换耐压更高器件，已拦截自动修改。",
                        )
                    )
                elif spec.vin_min_v is not None and v_span < spec.vin_min_v - 0.15:
                    findings.append(
                        Finding(
                            rule_id="R3_IC_SUPPLY_OUT_OF_RANGE",
                            rule_group="R3_POWER",
                            severity=Severity.ERROR,
                            title=(
                                f"器件 {comp.designator} ({comp.mpn or comp.name}) 双电源总压差欠压："
                                f"{net_pos.name}({v_pos}V) - {net_neg.name}({v_neg}V) = {v_span}V < 下限 {spec.vin_min_v}V"
                            ),
                            description=(
                                f"双电源器件 {comp.designator} 正负供电跨度 {v_span}V"
                                f"（{p_pos.name}={net_pos.name}, {p_neg.name}={net_neg.name}）低于器件最低工作电压 "
                                f"{spec.vin_min_v}V（来源：{describe_source(spec.source_for('vin_min_v'))}），芯片将无法启动。"
                            ),
                            component_designators=[comp.designator],
                            net_names=[net_pos.name, net_neg.name],
                            evidence={
                                "ic": comp.designator,
                                "pin": f"{p_pos.name}/{p_neg.name}",
                                "rail": f"{net_pos.name}/{net_neg.name}",
                                "actual_v": v_span,
                                "vin_min_v": spec.vin_min_v,
                                "vin_max_v": spec.vin_max_v,
                            },
                            auto_fixable=False,
                            blocked_reason="供电轨欠压需调整上级电源或更换宽压器件，已拦截自动修改。",
                        )
                    )
            else:
                for spin, snet, v_actual in pos_supplies:
                    if spec.vin_max_v is not None and v_actual > spec.vin_max_v + 0.15:
                        findings.append(
                            Finding(
                                rule_id="R3_IC_SUPPLY_OUT_OF_RANGE",
                                rule_group="R3_POWER",
                                severity=Severity.CRITICAL,
                                title=f"器件 {comp.designator} ({comp.mpn or comp.name}) 供电过压：{snet.name}({v_actual}V) > 上限 {spec.vin_max_v}V",
                                description=(
                                    f"器件引脚 {comp.designator}.{spin.name} 接入 {snet.name} ({v_actual}V)，"
                                    f"超过器件允许最大工作电压 {spec.vin_max_v}V（来源：{describe_source(spec.source_for('vin_max_v'))}），上电将直接损坏芯片。"
                                ),
                                component_designators=[comp.designator],
                                net_names=[snet.name],
                                evidence={
                                    "ic": comp.designator,
                                    "pin": spin.name,
                                    "rail": snet.name,
                                    "actual_v": v_actual,
                                    "vin_min_v": spec.vin_min_v,
                                    "vin_max_v": spec.vin_max_v,
                                },
                                auto_fixable=False,
                                blocked_reason="供电轨超压需调整供电树或更换耐压更高器件，已拦截自动修改。",
                            )
                        )
                        break
                    if spec.vin_min_v is not None and v_actual < spec.vin_min_v - 0.15:
                        findings.append(
                            Finding(
                                rule_id="R3_IC_SUPPLY_OUT_OF_RANGE",
                                rule_group="R3_POWER",
                                severity=Severity.ERROR,
                                title=f"器件 {comp.designator} ({comp.mpn or comp.name}) 供电欠压：{snet.name}({v_actual}V) < 下限 {spec.vin_min_v}V",
                                description=(
                                    f"器件引脚 {comp.designator}.{spin.name} 接入 {snet.name} ({v_actual}V)，"
                                    f"低于器件最低工作电压 {spec.vin_min_v}V（来源：{describe_source(spec.source_for('vin_min_v'))}），芯片将无法启动。"
                                ),
                                component_designators=[comp.designator],
                                net_names=[snet.name],
                                evidence={
                                    "ic": comp.designator,
                                    "pin": spin.name,
                                    "rail": snet.name,
                                    "actual_v": v_actual,
                                    "vin_min_v": spec.vin_min_v,
                                    "vin_max_v": spec.vin_max_v,
                                },
                                auto_fixable=False,
                                blocked_reason="供电轨欠压需调整上级电源或更换宽压器件，已拦截自动修改。",
                            )
                        )
                        break

        # --- 4. Power / Charger Output Island check (output rail has NO load, switch, or connector) ---
        # Only run on system boards that contain at least one non-power load IC (skip standalone power-stage test sheets).
        is_known_power_ic = _is_power_delivery_ic(comp, store)
        has_system_load_ics = any(
            c.category == "ic" and c.designator != comp.designator and not _is_power_delivery_ic(c, store)
            for c in ir.components
        )
        if is_known_power_ic and has_system_load_ics:
            text_upper = f"{comp.name} {comp.mpn} {comp.description}".upper()
            allow_bare_out = (
                spec.dropout_v is not None
                or spec.output_voltage_v is not None
                or any(h in text_upper for h in _POWER_IC_HINTS)
            )
            allowed_out_names = (
                _DEDICATED_POWER_OUT_PIN_NAMES | {"OUT"}
                if allow_bare_out
                else _DEDICATED_POWER_OUT_PIN_NAMES
            )
            checked_island_nets: set[str] = set()
            for opin in comp.pins.values():
                if opin.name.upper() not in allowed_out_names or not opin.net or is_ground_net(opin.net):
                    continue
                out_net_name = opin.net
                if out_net_name in checked_island_nets:
                    continue
                checked_island_nets.add(out_net_name)
                peers = [p for p in ir.components_on_net(out_net_name) if p.designator != comp.designator]
                non_cap_peers = [p for p in peers if p.category != "capacitor"]
                if non_cap_peers:
                    continue
                cap_list = sorted(p.designator for p in peers if p.category == "capacitor")
                similar_nets = _find_similar_named_nets(ir, out_net_name)
                sim_hint = (
                    f" 检测到相似网络名 {', '.join(similar_nets)}，极可能是网络标号拼写不一致或漏画开关/连接器导致彻底断路！"
                    if similar_nets
                    else " 请核对是否漏连负载/电池接口或网络标号命名不一致。"
                )
                cap_note = f"仅连接去耦电容 ({', '.join(cap_list)})" if cap_list else "未连接任何其他器件"
                findings.append(
                    Finding(
                        rule_id="R3_POWER_OUTPUT_ISLAND",
                        rule_group="R3_POWER",
                        severity=Severity.CRITICAL,
                        title=(
                            f"电源/充电输出孤岛：{comp.designator}.{opin.name} 输出网络 {out_net_name} 未连接任何负载或电池"
                        ),
                        description=(
                            f"电源/充电管理芯片 {comp.designator} ({comp.mpn or comp.name}) 的输出脚 {opin.name} "
                            f"接至网络 {out_net_name}，但该网络上{cap_note}，没有任何后级 IC、电池接口、开关、电阻或测试点。"
                            f"{sim_hint}"
                        ),
                        component_designators=[comp.designator, *cap_list],
                        net_names=[out_net_name, *similar_nets],
                        evidence={
                            "source_ic": comp.designator,
                            "output_pin": opin.name,
                            "island_net": out_net_name,
                            "attached_caps": cap_list,
                            "similar_nets": similar_nets,
                        },
                        auto_fixable=False,
                        blocked_reason=(
                            "合并电源网络或补接电源路径开关涉及拓扑变更，已拦截自动修改，请工程师确认真实供电连接。"
                        ),
                        suggested_actions=[
                            EcoActionHint(
                                action_type="manual_tradeoff",
                                target_designator=comp.designator,
                                target_net=out_net_name,
                                params={"similar_nets": similar_nets},
                                reason=(
                                    f"核对 {out_net_name} 是否应更名为 {similar_nets[0]} 或通过开关/二极管接入后级电源。"
                                    if similar_nets
                                    else f"将 {comp.designator}.{opin.name} ({out_net_name}) 正确接入目标电池/负载网络。"
                                ),
                            )
                        ],
                    )
                )

    # --- 5. Power-path series mechanical switch current bottleneck checks ---
    findings.extend(_check_power_series_current_bottlenecks(ir, store))

    return findings
