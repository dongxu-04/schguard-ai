"""Offline (zero-EDA) preflight solver: refusal contract, power-tree auto-completion, MCU pin safety."""

from __future__ import annotations

import math
from typing import Any

from schguard.core.units import classify_rail

from .spec import (
    BlockKind,
    BoardSynthesisSpec,
    ComponentSelectionSummary,
    FunctionalBlockSpec,
    PreflightReport,
    RefusalReason,
)

DEFAULT_HIGH_VIN_BUCK_LCSC = "C2866787"  # LMR33630ADDA 3.8V-36V 3A synchronous buck (Vref=1.0V)
DEFAULT_LOW_VIN_BUCK_LCSC = "C78989"  # SY8113BADC 4.5V-18V 3A synchronous buck (Vref=0.6V)
DEFAULT_LDO_3V3_LCSC = "C6186"  # AMS1117-3.3 SOT-223 (Vin max 15V, dropout ~1.1V)

# Offline curated electrical specs for default catalogue parts (no EDA session required).
OFFLINE_PART_SPECS: dict[str, dict[str, Any]] = {
    "C6186": {
        "mpn": "AMS1117-3.3",
        "role": "ldo",
        "vin_min_v": 4.75,
        "vin_max_v": 15.0,
        "vout_v": 3.3,
        "dropout_v": 1.1,
        "notes": "LDO linear regulator; 24V input exceeds absolute/recommended maximum.",
    },
    "C78989": {
        "mpn": "SY8113BADC",
        "role": "buck",
        "vin_min_v": 4.5,
        "vin_max_v": 18.0,
        "vref_v": 0.6,
        "iout_max_a": 3.0,
        "synchronous": True,
    },
    "C2866787": {
        "mpn": "LMR33630ADDA",
        "role": "buck",
        "vin_min_v": 3.8,
        "vin_max_v": 36.0,
        "vref_v": 1.0,
        "iout_max_a": 3.0,
        "synchronous": True,
    },
    "C84681": {
        "mpn": "CH340C",
        "role": "usb_uart",
        "vin_min_v": 3.0,
        "vin_max_v": 5.5,
        "needs_crystal": False,
        "v3_cap_5v": True,
    },
    "C14267": {
        "mpn": "CH340G",
        "role": "usb_uart",
        "vin_min_v": 3.0,
        "vin_max_v": 5.5,
        "needs_crystal": True,
        "crystal_hz": 12_000_000.0,
        "v3_cap_5v": True,
    },
    "C382139": {
        "mpn": "TP4056",
        "role": "liion_charger",
        "vin_min_v": 4.0,
        "vin_max_v": 8.0,
        "icharge_max_a": 1.0,
    },
    "C20917": {
        "mpn": "AO3400A",
        "role": "mosfet",
        "vds_max_v": 30.0,
        "vgs_max_v": 12.0,
    },
    "C318884": {
        "mpn": "TS-1187A",
        "role": "button",
        "pins": 4,
    },
    "C2286": {
        "mpn": "0603 Red LED",
        "role": "led",
        "vf_v": 2.0,
    },
}

# ----------------------------------------------------------------------
# MCU safe GPIO pools (strapping / internal flash / SWD protection)
# ----------------------------------------------------------------------
MCU_FAMILY_BY_PART: dict[str, str] = {
    "C2913202": "ESP32-S3",
    "C8734": "STM32F103",
}

MCU_FORBIDDEN_PINS: dict[str, set[str]] = {
    "ESP32-S3": {
        "IO0", "GPIO0", "IO3", "GPIO3", "IO45", "GPIO45", "IO46", "GPIO46",
        *{f"IO{i}" for i in range(26, 38)},
        *{f"GPIO{i}" for i in range(26, 38)},
    },
    "ESP32-C3": {
        "IO2", "GPIO2", "IO8", "GPIO8", "IO9", "GPIO9",
        "IO11", "IO12", "IO13", "IO14", "IO15", "IO16", "IO17", "IO18", "IO19", "IO20", "IO21",
    },
    "STM32F103": {
        "PA13", "PA14", "BOOT0", "PB3", "PB4", "PA15",
    },
}

MCU_SAFE_GPIO_POOL: dict[str, list[str]] = {
    "ESP32-S3": [
        "IO4", "IO5", "IO6", "IO7", "IO8", "IO9", "IO10", "IO11", "IO12", "IO13",
        "IO14", "IO15", "IO16", "IO17", "IO18", "IO19", "IO20", "IO21", "IO38",
        "IO39", "IO40", "IO41", "IO42", "IO47", "IO48",
    ],
    "ESP32-C3": ["IO3", "IO4", "IO5", "IO6", "IO7", "IO10"],
    "STM32F103": [
        "PB6", "PB7", "PB8", "PB9", "PB0", "PB1", "PB10", "PB11", "PB12", "PB13",
        "PB14", "PB15", "PA0", "PA1", "PA2", "PA3", "PA4", "PA5", "PA6", "PA7",
    ],
}

# Block contract catalogue powering `--list-blocks` and planner documentation.
SUPPORTED_BLOCKS: list[dict[str, Any]] = [
    {
        "kind": BlockKind.USBC_POWER_IN,
        "default_lcsc": "C2765186",
        "title": "USB Type-C 16P power input + CC 5.1k pulldowns + VBUS bulk cap",
        "required_params": [],
        "optional_params": ["vbus_rail", "cc1_net", "cc2_net", "usb_dp_net", "usb_dm_net", "add_vbus_cap"],
    },
    {
        "kind": BlockKind.LDO_REGULATOR,
        "default_lcsc": "C6186",
        "title": "AMS1117-3.3 linear regulator with input/output caps and dropout guard",
        "required_params": [],
        "optional_params": ["vin_rail", "vout_rail", "vout_v", "load_current_ma"],
    },
    {
        "kind": BlockKind.BUCK_REGULATOR,
        "default_lcsc": "C78989",
        "title": (
            "Synchronous buck with real inductor SW->L->VOUT, FB divider and bootstrap cap; "
            ">16V auto-routes C2866787 (LMR33630 36V)"
        ),
        "required_params": [],
        "optional_params": [
            "vin_rail", "vout_rail", "vout_v", "fb_net", "sw_net", "bst_net",
            "add_inductor", "inductor_lcsc", "vref_v", "en_net", "load_current_ma",
        ],
    },
    {
        "kind": BlockKind.MCU_CORE,
        "default_lcsc": "C2913202",
        "title": "MCU minimum system with reset RC, boot strap and safe-pool I2C assignment",
        "required_params": [],
        "optional_params": [
            "vdd_rail", "reset_net", "boot_net", "uart_tx_net", "uart_rx_net",
            "i2c_scl_net", "i2c_sda_net",
        ],
    },
    {
        "kind": BlockKind.USB_UART_BRIDGE,
        "default_lcsc": "C84681",
        "title": "CH340C crystalless USB-UART bridge (CH340G auto-adds 12MHz crystal + V3 handling)",
        "required_params": [],
        "optional_params": ["vdd_rail", "usb_dp_net", "usb_dm_net", "mcu_tx_net", "mcu_rx_net", "crystal_lcsc"],
    },
    {
        "kind": BlockKind.I2C_PERIPHERAL,
        "default_lcsc": "C6482",
        "title": "I2C peripheral with decoupling cap and bus-level pull-ups",
        "required_params": [],
        "optional_params": ["vdd_rail", "scl_net", "sda_net", "add_pullups", "pullup_ohms"],
    },
    {
        "kind": BlockKind.GENERIC_IC_MODULE,
        "default_lcsc": "",
        "title": "Generic IC module with optional datasheet-grounded pin roles",
        "required_params": ["primary_lcsc|part_query"],
        "optional_params": ["vdd_rail", "add_decoupling", "learn_datasheet", "scl_net", "sda_net", "en_net"],
    },
    {
        "kind": BlockKind.HEADER_IO,
        "default_lcsc": "C124378",
        "title": "1x4P 2.54mm pin header with ordered signal list binding (fails on signal overflow)",
        "required_params": ["params.signals|pin_bindings"],
        "optional_params": ["signals"],
    },
    {
        "kind": BlockKind.LIION_CHARGER,
        "default_lcsc": "C382139",
        "title": "TP4056 single-cell Li-ion charger with PROG current resistor and 10uF BAT cap",
        "required_params": [],
        "optional_params": ["vin_rail", "bat_net", "charge_current_ma"],
    },
    {
        "kind": BlockKind.MOSFET_DRIVER,
        "default_lcsc": "C20917",
        "title": "Low-side NMOS switch with gate series resistor and gate pull-down",
        "required_params": [],
        "optional_params": [
            "control_net", "drain_net", "source_net", "gate_resistor_ohms", "pulldown_ohms",
            "add_flyback", "flyback_lcsc", "load_rail",
        ],
    },
    {
        "kind": BlockKind.BUTTON_BANK,
        "default_lcsc": "C318884",
        "title": "Tactile button bank with 4-pin same-pole short protection and optional debounce caps",
        "required_params": [],
        "optional_params": ["buttons", "signal_net", "gnd_net", "add_debounce_cap"],
    },
    {
        "kind": BlockKind.CUSTOM_SUBCIRCUIT,
        "default_lcsc": "",
        "title": "Coordinate-free custom mini-netlist (sub_parts + nets + no_connect)",
        "required_params": ["params.sub_parts", "params.nets"],
        "optional_params": ["params.no_connect"],
    },
]


def describe_supported_blocks() -> list[dict[str, Any]]:
    """Return a copy of the supported block contract catalogue for CLI/docs."""
    return [dict(item) for item in SUPPORTED_BLOCKS]


def summarize_spec_selection(spec: BoardSynthesisSpec) -> list[ComponentSelectionSummary]:
    """Build a canonical per-block primary component selection summary from a normalized spec."""
    default_lcsc = {
        str(item["kind"]): str(item.get("default_lcsc") or "")
        for item in SUPPORTED_BLOCKS
    }
    rows: list[ComponentSelectionSummary] = []
    for blk in spec.blocks:
        raw_lcsc = blk.primary_lcsc.strip()
        raw_query = blk.part_query.strip()
        lcsc = raw_lcsc.upper() if raw_lcsc.upper().startswith("C") else raw_lcsc
        if not lcsc:
            if raw_query.upper().startswith("C") and raw_query[1:].isdigit():
                lcsc = raw_query.upper()
            else:
                lcsc = default_lcsc.get(blk.kind.value, "")
        info = OFFLINE_PART_SPECS.get(lcsc.upper(), {}) if lcsc else {}
        mpn = str(info.get("mpn") or "")
        if not mpn:
            if raw_query and not raw_query.upper().startswith("C"):
                mpn = raw_query
            else:
                mpn = blk.primary_lcsc.strip() or blk.part_query.strip()
        rows.append(
            ComponentSelectionSummary(
                block_id=blk.block_id,
                kind=blk.kind.value,
                primary_lcsc=lcsc,
                part_query=raw_query,
                mpn=mpn,
                key_params=dict(blk.params),
            )
        )
    return rows


def _rail_voltage(spec: BoardSynthesisSpec, rail: str, default: float = 0.0) -> float:
    name = (rail or "").strip()
    if name in spec.power_rails:
        return float(spec.power_rails[name])
    for k, v in spec.power_rails.items():
        if k.upper() == name.upper():
            return float(v)
    inferred = classify_rail(name).voltage
    return float(inferred) if inferred is not None else default


def _part_spec(primary_lcsc: str, family_default: str = "") -> dict[str, Any] | None:
    cid = (primary_lcsc or family_default or "").strip().upper()
    return OFFLINE_PART_SPECS.get(cid)


def _resolve_mcu_family(block: FunctionalBlockSpec) -> str:
    explicit = str(block.params.get("mcu_family") or "").strip()
    if explicit:
        return explicit
    cid = block.primary_lcsc.strip().upper()
    if cid in MCU_FAMILY_BY_PART:
        return MCU_FAMILY_BY_PART[cid]
    text = f"{block.part_query} {block.primary_lcsc} {block.params}".upper()
    if "ESP32-S3" in text or "ESP32S3" in text:
        return "ESP32-S3"
    if "ESP32-C3" in text or "ESP32C3" in text:
        return "ESP32-C3"
    if "STM32F103" in text or "STM32" in text:
        return "STM32F103"
    return ""


def _is_forbidden_mcu_pin(family: str, pin_key: str) -> bool:
    import re

    norm = re.sub(r"[^A-Z0-9]+", "", pin_key.strip().upper())
    forbidden = MCU_FORBIDDEN_PINS.get(family, set())
    return norm in {re.sub(r"[^A-Z0-9]+", "", p.upper()) for p in forbidden}


def _safe_pin_key(family: str, safe_pin: str, used_keys: set[str]) -> str | None:
    import re

    for candidate in MCU_SAFE_GPIO_POOL.get(family, []):
        norm = re.sub(r"[^A-Z0-9]+", "", candidate.upper())
        if norm in used_keys:
            continue
        # Prefer the spelling style used by the existing binding keys (e.g. GPIO0 vs IO0)
        if any(k.startswith("GPIO") for k in used_keys) and not candidate.startswith("GPIO"):
            alt = candidate.replace("IO", "GPIO", 1)
            if re.sub(r"[^A-Z0-9]+", "", alt.upper()) not in used_keys:
                return alt
        return candidate
    return None


def normalize_and_complete_spec(
    spec: BoardSynthesisSpec,
    *,
    auto_complete_power: bool = True,
) -> tuple[BoardSynthesisSpec, list[str]]:
    """Complete the power tree, route high-voltage bucks and protect MCU strapping pins offline."""
    import re

    out = spec.model_copy(deep=True)
    notes: list[str] = []

    # 0. Default USB VBUS rail when a USB-C input block is present
    if any(b.kind == BlockKind.USBC_POWER_IN for b in out.blocks):
        if not any(k.upper() == "VBUS" for k in out.power_rails):
            out.power_rails["VBUS"] = 5.0
            notes.append("自动补全电源轨电压: VBUS=5V（USB Type-C 输入）")

    # 1. Complete power_rails voltage table from referenced nets / rail names
    referenced_rails: set[str] = set()
    for blk in out.blocks:
        for key in ("vbus_rail", "vin_rail", "vout_rail", "vdd_rail", "load_rail", "bat_net"):
            val = blk.params.get(key)
            if isinstance(val, str) and val.strip():
                referenced_rails.add(val.strip())
    for rail in sorted(referenced_rails):
        if rail.upper() in {"GND", out.ground_net.upper()}:
            continue
        if rail in out.power_rails or any(k.upper() == rail.upper() for k in out.power_rails):
            continue
        inferred = classify_rail(rail).voltage
        if inferred is not None and inferred > 0:
            out.power_rails[rail] = float(inferred)
            notes.append(f"自动补全电源轨电压: {rail}={inferred}V")

    # 2. Auto-complete missing regulated rails consumed by blocks (inject LDO/Buck at head)
    if auto_complete_power:
        for _ in range(4):
            produced: set[str] = set()
            for blk in out.blocks:
                if blk.kind in {BlockKind.LDO_REGULATOR, BlockKind.BUCK_REGULATOR}:
                    produced.add(str(blk.params.get("vout_rail") or "3V3").upper())
            consumers: list[tuple[str, float, float | None]] = []
            for blk in out.blocks:
                if blk.kind in {
                    BlockKind.MCU_CORE, BlockKind.I2C_PERIPHERAL, BlockKind.USB_UART_BRIDGE,
                    BlockKind.GENERIC_IC_MODULE,
                }:
                    rail = str(blk.params.get("vdd_rail") or "3V3")
                    target_v = _rail_voltage(out, rail, 0.0)
                    load_ma = blk.params.get("load_current_ma")
                    consumers.append((rail, target_v, float(load_ma) if load_ma is not None else None))
                elif blk.kind in {BlockKind.LDO_REGULATOR, BlockKind.BUCK_REGULATOR}:
                    rail = str(blk.params.get("vin_rail") or "VBUS")
                    consumers.append((rail, _rail_voltage(out, rail, 0.0), None))
            injected = False
            for rail, target_v, load_ma in consumers:
                if not rail or rail.upper() in produced:
                    continue
                # VBUS / battery input rails are allowed to be supplied externally
                if rail.upper() in {"VBUS", "USB", "VIN", "VBAT", "BAT"}:
                    continue
                if target_v <= 0:
                    continue
                # Find a higher-voltage source rail already present
                source: tuple[str, float] | None = None
                preferred = ["VBUS", "USB_5V", "5V", "12V", "24V"]
                candidates = sorted(
                    out.power_rails.items(),
                    key=lambda kv: (preferred.index(kv[0]) if kv[0] in preferred else 99, -kv[1]),
                )
                for name, volt in candidates:
                    if name.upper() == rail.upper():
                        continue
                    if name.upper() in produced:
                        continue
                    if volt > target_v + 0.3:
                        source = (name, float(volt))
                        break
                if source is None:
                    continue
                src_name, src_v = source
                use_buck = src_v > 15.0 or (load_ma is not None and load_ma > 300.0)
                slug = re.sub(r"[^a-z0-9]+", "_", rail.lower()).strip("_") or "rail"
                new_id = f"auto_{'buck' if use_buck else 'ldo'}_{slug}"
                existing_ids = {b.block_id.lower() for b in out.blocks}
                if new_id.lower() in existing_ids:
                    continue
                if use_buck:
                    params: dict[str, Any] = {
                        "vin_rail": src_name,
                        "vout_rail": rail,
                        "vout_v": target_v,
                        "load_current_ma": load_ma,
                    }
                    if src_v > 16.0:
                        params["vref_v"] = 1.0
                    auto_blk = FunctionalBlockSpec(
                        block_id=new_id,
                        title=f"[AUTO] {src_name}({src_v:g}V) -> {rail}({target_v:g}V) Buck",
                        kind=BlockKind.BUCK_REGULATOR,
                        primary_lcsc=DEFAULT_HIGH_VIN_BUCK_LCSC if src_v > 16.0 else DEFAULT_LOW_VIN_BUCK_LCSC,
                        params=params,
                    )
                else:
                    auto_blk = FunctionalBlockSpec(
                        block_id=new_id,
                        title=f"[AUTO] {src_name}({src_v:g}V) -> {rail}({target_v:g}V) LDO",
                        kind=BlockKind.LDO_REGULATOR,
                        primary_lcsc=DEFAULT_LDO_3V3_LCSC if abs(target_v - 3.3) < 0.05 else "",
                        params={
                            "vin_rail": src_name,
                            "vout_rail": rail,
                            "vout_v": target_v,
                            "load_current_ma": load_ma,
                        },
                    )
                out.blocks.insert(0, auto_blk)
                notes.append(
                    f"自动补全电源树: 注入 {auto_blk.block_id} ({src_name} {src_v:g}V -> {rail} {target_v:g}V "
                    f"{'Buck' if use_buck else 'LDO'})"
                )
                injected = True
                break
            if not injected:
                break

    # 3. Route high-voltage buck defaults to 36V LMR33630 (only when part is unspecified)
    for blk in out.blocks:
        if blk.kind != BlockKind.BUCK_REGULATOR:
            continue
        vin_rail = str(blk.params.get("vin_rail") or "VBUS")
        vin_v = _rail_voltage(out, vin_rail, 5.0)
        if not blk.primary_lcsc.strip() and not blk.part_query.strip() and vin_v > 16.0:
            blk.primary_lcsc = DEFAULT_HIGH_VIN_BUCK_LCSC
            blk.params.setdefault("vref_v", 1.0)
            notes.append(
                f"高压 Buck 自动选型: {blk.block_id} Vin={vin_v:g}V > 16V，"
                f"默认路由到 {DEFAULT_HIGH_VIN_BUCK_LCSC} (LMR33630, 36V 耐压, Vref=1.0V)"
            )

    # 4. MCU strapping / flash / SWD pin protection
    for blk in out.blocks:
        if blk.kind != BlockKind.MCU_CORE:
            continue
        family = _resolve_mcu_family(blk)
        if not family:
            continue
        boot_net = str(blk.params.get("boot_net") or "MCU_BOOT").upper()
        reset_net = str(blk.params.get("reset_net") or "MCU_EN").upper()
        used_norm = {re.sub(r"[^A-Z0-9]+", "", k.upper()) for k in blk.pin_bindings}
        remapped: dict[str, str] = {}
        for key, net in list(blk.pin_bindings.items()):
            key_norm = re.sub(r"[^A-Z0-9]+", "", key.upper())
            net_upper = net.strip().upper()
            # PA13/PA14 ARE the STM32 SWD debug port: an explicit SWD binding is correct,
            # not a strapping-pin hazard that should be remapped to a random safe GPIO.
            if key_norm in {"PA13", "PA14"} and any(
                tok in net_upper for tok in ("SWD", "SWCLK", "SWDIO", "SWO", "JTAG")
            ):
                remapped[key] = net
                notes.append(f"MCU SWD 调试口: {blk.block_id} 保留受限脚 {key} -> {net} 用于 SWD 下载调试")
                continue
            if not _is_forbidden_mcu_pin(family, key):
                remapped[key] = net
                continue
            if net.strip().upper() in {boot_net, reset_net}:
                remapped[key] = net
                continue
            safe = _safe_pin_key(family, "", used_norm)
            if safe is None:
                remapped[key] = net
                continue
            used_norm.add(re.sub(r"[^A-Z0-9]+", "", safe.upper()))
            remapped[safe] = net
            notes.append(
                f"MCU 安全引脚保护: {blk.block_id} 将信号 {net} 从受限脚 {key} 改配到安全脚 {safe} "
                f"({family})"
            )
        blk.pin_bindings = remapped
        # Document auto-assignment intent for unbound I2C nets (compiler uses safe pool)
        if blk.params.get("i2c_scl_net") or blk.params.get("i2c_sda_net"):
            notes.append(
                f"MCU I2C 自动分配: {blk.block_id} 将从 {family} 安全 GPIO 池避让 Strapping/Flash/SWD 引脚"
            )

    # 5. Auto-connect USB-C D+/D- to the USB-UART bridge when both blocks exist
    bridges = [b for b in out.blocks if b.kind == BlockKind.USB_UART_BRIDGE]
    if bridges:
        bridge = bridges[0]
        dp = str(bridge.params.get("usb_dp_net") or "USB_DP").strip()
        dm = str(bridge.params.get("usb_dm_net") or "USB_DM").strip()
        for usbc in (b for b in out.blocks if b.kind == BlockKind.USBC_POWER_IN):
            if not usbc.params.get("usb_dp_net") and not usbc.pin_bindings.get("D+") and not usbc.pin_bindings.get("DP"):
                usbc.params["usb_dp_net"] = dp
                notes.append(f"USB 自动互连: {usbc.block_id} D+ -> {dp}")
            if not usbc.params.get("usb_dm_net") and not usbc.pin_bindings.get("D-") and not usbc.pin_bindings.get("DM"):
                usbc.params["usb_dm_net"] = dm
                notes.append(f"USB 自动互连: {usbc.block_id} D- -> {dm}")

    return out, notes


def check_spec_feasibility(spec: BoardSynthesisSpec) -> list[RefusalReason]:
    """Return structured physical/electrical refusal reasons for a (normalized) spec."""
    reasons: list[RefusalReason] = []

    for rail, volt in spec.power_rails.items():
        if not math.isfinite(volt) or volt <= 0:
            reasons.append(
                RefusalReason(
                    code="POWER_RAIL_INVALID",
                    detail=f"电源轨 {rail}={volt}V 非正或非法（当前合成器仅支持正压供电域）",
                    alternatives=[
                        "使用正电压电源轨（如 5V/3V3/12V/24V）",
                        "负压/高压异域电路请改用 generic_ic_module 或 custom_subcircuit 显式声明",
                    ],
                )
            )

    for blk in spec.blocks:
        params = blk.params
        if blk.kind == BlockKind.LDO_REGULATOR:
            vin_rail = str(params.get("vin_rail") or "VBUS")
            vout_rail = str(params.get("vout_rail") or "3V3")
            vin_v = _rail_voltage(spec, vin_rail, 5.0)
            vout_v = float(params.get("vout_v") or _rail_voltage(spec, vout_rail, 3.3))
            cid = blk.primary_lcsc.strip() or DEFAULT_LDO_3V3_LCSC
            card = _part_spec(cid)
            if vin_v <= vout_v:
                reasons.append(
                    RefusalReason(
                        code="LDO_VOLTAGE_INVERSION",
                        detail=f"模块 {blk.block_id}: LDO 输入 {vin_rail}({vin_v:g}V) <= 输出 {vout_rail}({vout_v:g}V)，线性稳压无法升压",
                        alternatives=[
                            f"改用 buck_regulator 或升压方案将输入升到 > {vout_v:g}V",
                            "将 vin_rail 改为更高电压轨（如 VBUS 5V）",
                        ],
                    )
                )
            if card and card.get("vin_max_v") is not None and vin_v > float(card["vin_max_v"]) + 1e-6:
                reasons.append(
                    RefusalReason(
                        code="PART_OVERVOLTAGE",
                        detail=(
                            f"模块 {blk.block_id}: LDO {cid} ({card.get('mpn')}) 最大输入 {card['vin_max_v']}V，"
                            f"当前输入 {vin_rail}={vin_v:g}V 超压"
                        ),
                        alternatives=[
                            f"将 {blk.block_id} 改为 buck_regulator（>16V 自动路由 36V LMR33630）",
                            f"更换耐压 > {vin_v:g}V 的高压 LDO 并显式指定 primary_lcsc",
                            f"将输入电源轨降到 <= {card['vin_max_v']}V",
                        ],
                    )
                )
            if card and card.get("dropout_v") is not None and (vin_v - vout_v) < float(card["dropout_v"]):
                reasons.append(
                    RefusalReason(
                        code="LDO_DROPOUT_INSUFFICIENT",
                        detail=(
                            f"模块 {blk.block_id}: 压差 {vin_v - vout_v:.2f}V 小于 {card.get('mpn')} "
                            f"最小压差 {card['dropout_v']}V"
                        ),
                        alternatives=[
                            "换用低压差 LDO（如 ME6211/RT9013 系列，压差 ~0.3V）",
                            f"提高 {vin_rail} 电压至 >= {vout_v + float(card['dropout_v']):.2f}V",
                            "改用 buck_regulator 开关降压",
                        ],
                    )
                )
            load_ma = params.get("load_current_ma")
            if load_ma is not None:
                try:
                    i_a = float(load_ma) / 1000.0
                except (TypeError, ValueError):
                    i_a = 0.0
                p_w = max(0.0, (vin_v - vout_v) * i_a)
                if p_w > 1.0:
                    reasons.append(
                        RefusalReason(
                            code="LDO_THERMAL_RISK",
                            detail=(
                                f"模块 {blk.block_id}: LDO 耗散 ({vin_v:g}-{vout_v:g})V × {float(load_ma):g}mA ≈ {p_w:.2f}W，"
                                "SOT-223 封装过热风险高"
                            ),
                            alternatives=[
                                "改用 buck_regulator 开关降压以降低热耗散",
                                "降低负载电流或增加输入/输出压差裕量",
                                "更换大封装/高散热能力 LDO 并核算 θJA 温升",
                            ],
                        )
                    )
        elif blk.kind == BlockKind.BUCK_REGULATOR:
            vin_rail = str(params.get("vin_rail") or "VBUS")
            vout_rail = str(params.get("vout_rail") or "3V3")
            vin_v = _rail_voltage(spec, vin_rail, 5.0)
            vout_v = float(params.get("vout_v") or _rail_voltage(spec, vout_rail, 3.3))
            if params.get("add_inductor") is False:
                reasons.append(
                    RefusalReason(
                        code="SYNTH_BUCK_INDUCTOR_REQUIRED",
                        detail=(
                            f"模块 {blk.block_id}: add_inductor=False 会把同步 Buck 的 SW 直接短接到输出轨，"
                            "缺少储能电感将导致直通短路"
                        ),
                        alternatives=[
                            "移除 add_inductor=False（默认即为真实电感 SW -> L -> VOUT）",
                            "通过 inductor_lcsc 指定功率电感型号",
                            "若确实需要 LDO 线性降压，请改用 ldo_regulator 模块",
                        ],
                    )
                )
            cid = blk.primary_lcsc.strip() or (
                DEFAULT_HIGH_VIN_BUCK_LCSC if vin_v > 16.0 else DEFAULT_LOW_VIN_BUCK_LCSC
            )
            card = _part_spec(cid)
            if card:
                vmin = card.get("vin_min_v")
                vmax = card.get("vin_max_v")
                if vmin is not None and vin_v < float(vmin) - 1e-6:
                    reasons.append(
                        RefusalReason(
                            code="BUCK_UNDERVOLTAGE",
                            detail=f"模块 {blk.block_id}: Buck {cid} ({card.get('mpn')}) 最低输入 {vmin}V，当前 {vin_v:g}V 过低",
                            alternatives=["改用低压同步 Buck（如 SY8089/TLV62569）", f"提高 {vin_rail} 至 >= {vmin}V"],
                        )
                    )
                if vmax is not None and vin_v > float(vmax) + 1e-6:
                    reasons.append(
                        RefusalReason(
                            code="BUCK_OVERVOLTAGE",
                            detail=(
                                f"模块 {blk.block_id}: Buck {cid} ({card.get('mpn')}) 最大输入 {vmax}V，"
                                f"当前 {vin_rail}={vin_v:g}V 超压"
                            ),
                            alternatives=[
                                f"移除显式 primary_lcsc 让预检自动路由 36V 型号 {DEFAULT_HIGH_VIN_BUCK_LCSC}",
                                f"更换耐压 > {vin_v:g}V 的同步 Buck（如 LMR33630/LM2596）",
                                f"将 {vin_rail} 降到 <= {vmax}V",
                            ],
                        )
                    )
            if vout_v >= vin_v:
                reasons.append(
                    RefusalReason(
                        code="BUCK_VOUT_IMPOSSIBLE",
                        detail=f"模块 {blk.block_id}: Buck 输出 {vout_v:g}V >= 输入 {vin_v:g}V，无法降压",
                        alternatives=[
                            f"提高 {vin_rail} 输入电压使其高于输出 {vout_v:g}V",
                            "改用升压拓扑或直接由更高电源轨供电",
                        ],
                    )
                )
            vref_known = params.get("vref_v")
            if vref_known is None and card and card.get("vref_v") is not None:
                vref_known = card["vref_v"]
            if vref_known is not None and vout_v <= float(vref_known):
                reasons.append(
                    RefusalReason(
                        code="BUCK_FEEDBACK_IMPOSSIBLE",
                        detail=f"模块 {blk.block_id}: 目标输出 {vout_v:g}V <= 反馈基准 {vref_known}V，分压无法成立",
                        alternatives=[f"将 vout 提高到 > {vref_known}V", "更换更低 Vref 的 Buck 芯片"],
                    )
                )
        elif blk.kind == BlockKind.USB_UART_BRIDGE:
            vdd_rail = str(params.get("vdd_rail") or "3V3")
            vdd_v = _rail_voltage(spec, vdd_rail, 3.3)
            if vdd_v < 3.0 - 1e-6 or vdd_v > 5.5 + 1e-6:
                reasons.append(
                    RefusalReason(
                        code="BRIDGE_SUPPLY_RANGE",
                        detail=f"模块 {blk.block_id}: USB-UART 桥供电 {vdd_rail}={vdd_v:g}V 超出 3.0–5.5V 范围",
                        alternatives=["将 vdd_rail 设置为 3V3（3.3V 逻辑域）", "或设置 VBUS（5V 供电，V3 自动挂 100nF 到地）"],
                    )
                )
        elif blk.kind == BlockKind.MCU_CORE:
            vdd_rail = str(params.get("vdd_rail") or "3V3")
            vdd_v = _rail_voltage(spec, vdd_rail, 3.3)
            if vdd_v > 3.6 + 1e-6:
                reasons.append(
                    RefusalReason(
                        code="MCU_OVERVOLTAGE",
                        detail=f"模块 {blk.block_id}: MCU 供电 {vdd_rail}={vdd_v:g}V 超过 3.6V 绝对最大值",
                        alternatives=[
                            "增加 3.3V 稳压器（预检可自动补全电源树）并将 vdd_rail 设为 3V3",
                            "若为 5V MCU 请显式指定 primary_lcsc 并关闭本默认假设",
                        ],
                    )
                )
        elif blk.kind == BlockKind.LIION_CHARGER:
            vin_rail = str(params.get("vin_rail") or "VBUS")
            vin_v = _rail_voltage(spec, vin_rail, 5.0)
            if vin_v < 4.0 - 1e-6 or vin_v > 8.0 + 1e-6:
                reasons.append(
                    RefusalReason(
                        code="CHARGER_INPUT_RANGE",
                        detail=f"模块 {blk.block_id}: TP4056 充电输入 {vin_rail}={vin_v:g}V 超出 4.0–8.0V 范围",
                        alternatives=["将 vin_rail 改为 VBUS(5V)", "更换支持更高输入电压的充电芯片（如 IP2312/BQ 系列）"],
                    )
                )
            try:
                i_ma = float(params.get("charge_current_ma") or 500.0)
            except (TypeError, ValueError):
                i_ma = 500.0
            if i_ma > 1000.0 + 1e-6:
                reasons.append(
                    RefusalReason(
                        code="CHARGER_CURRENT_EXCEEDS_MAX",
                        detail=f"模块 {blk.block_id}: 充电电流 {i_ma:g}mA 超过 TP4056 最大 1000mA",
                        alternatives=["将 charge_current_ma 设为 <= 1000（推荐 500mA 以控制 SOP-8 温升）"],
                    )
                )
        elif blk.kind == BlockKind.MOSFET_DRIVER:
            load_rail = str(params.get("load_rail") or "")
            if load_rail:
                lv = _rail_voltage(spec, load_rail, 0.0)
                if lv > 30.0 + 1e-6:
                    reasons.append(
                        RefusalReason(
                            code="MOSFET_VDS_EXCEEDED",
                            detail=f"模块 {blk.block_id}: 负载电压 {load_rail}={lv:g}V 超过默认 AO3400A VDS=30V",
                            alternatives=["更换耐压更高的 NMOS（如 AO3401/IRF 系列）并显式指定 primary_lcsc", "降低负载电源电压至 <= 30V"],
                        )
                    )

    if spec.blocks and all(
        b.kind == BlockKind.GENERIC_IC_MODULE and not b.primary_lcsc.strip() and not b.part_query.strip()
        for b in spec.blocks
    ):
        reasons.append(
            RefusalReason(
                code="BLOCK_PART_UNSPECIFIED",
                detail="所有 generic_ic_module 均未指定 primary_lcsc 或 part_query，无法选型",
                alternatives=["为每个 generic_ic_module 指定 primary_lcsc 或 part_query"],
            )
        )
    return reasons


def run_preflight(
    spec: BoardSynthesisSpec,
    *,
    auto_complete_power: bool = True,
) -> PreflightReport:
    """Normalize then check feasibility; returns a structured offline preflight report."""
    normalized, notes = normalize_and_complete_spec(spec, auto_complete_power=auto_complete_power)
    reasons = check_spec_feasibility(normalized)
    return PreflightReport(
        feasible=not reasons,
        refusal_reasons=reasons,
        auto_completions=notes,
        notes=list(notes),
        normalized_spec=normalized,
        selection_summary=summarize_spec_selection(normalized),
    )


# Public alias used by the block synthesizers for safe-GPIO allocation.
resolve_mcu_family = _resolve_mcu_family
