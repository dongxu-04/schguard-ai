"""Deterministic JLCPCB Basic Part matcher with strict fail-closed non-degradation checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from schguard.core.ir import ComponentIR, SchematicIR
from schguard.core.units import (
    format_ohms,
    normalize_footprint,
    parse_capacitance_farads,
    parse_dielectric_rank,
    parse_power_watts,
    parse_resistance_ohms,
    parse_tolerance_pct,
    parse_voltage_volts,
)
from schguard.eda import DeviceRecord, EdaClient, SessionHandle
from schguard.log import get_logger

logger = get_logger(__name__)

# Live-verified JLCPCB Basic Part catalog: footprint -> [(numeric_value, lcsc_id)]
VERIFIED_BASIC_RESISTORS: dict[str, list[tuple[float, str]]] = {
    "0603": [
        (47.0, "C23182"),
        (100.0, "C22775"),
        (330.0, "C23138"),
        (470.0, "C23179"),
        (510.0, "C23193"),
        (680.0, "C23228"),
        (1_000.0, "C21190"),
        (2_000.0, "C22975"),
        (4_700.0, "C23162"),
        (5_100.0, "C23186"),
        (10_000.0, "C25804"),
        (12_000.0, "C22790"),
        (15_000.0, "C22809"),
        (22_000.0, "C31850"),
        (47_000.0, "C25819"),
        (100_000.0, "C25803"),
        (120_000.0, "C25808"),
        (150_000.0, "C22807"),
        (1_000_000.0, "C22935"),
    ],
    "0402": [
        (1_000.0, "C11702"),
        (4_700.0, "C25900"),
        (5_100.0, "C25905"),
        (10_000.0, "C25744"),
    ],
}

VERIFIED_BASIC_CAPACITORS: dict[str, list[tuple[float, str]]] = {
    "0603": [
        (100e-9, "C14663"),
        (10e-6, "C19702"),
    ],
    "0402": [
        (100e-9, "C1525"),
    ],
}


def lookup_curated_basic_lcsc(
    *,
    category: str,
    footprint: str,
    target_ohms: float | None = None,
    target_farads: float | None = None,
    rel_tol: float = 0.02,
) -> str | None:
    """Lookup an exact live-verified JLCPCB Basic Part LCSC ID from our curated table."""
    fp = normalize_footprint(footprint) or "0603"
    if category == "resistor" and target_ohms is not None and target_ohms > 0:
        for val, cid in VERIFIED_BASIC_RESISTORS.get(fp, ()):
            if abs(val - target_ohms) / target_ohms <= rel_tol:
                return cid
    if category == "capacitor" and target_farads is not None and target_farads > 0:
        for val, cid in VERIFIED_BASIC_CAPACITORS.get(fp, ()):
            if abs(val - target_farads) / target_farads <= rel_tol:
                return cid
    return None


def _candidate_voltage_v(cand: DeviceRecord) -> float | None:
    props = cand.raw_properties or {}
    for key in ("Voltage Rated", "Voltage-Supply(Max)", "Overload Voltage (Max)", "Voltage Rating"):
        v = parse_voltage_volts(props.get(key))
        if v is not None:
            return v
    return parse_voltage_volts(cand.max_voltage) or parse_voltage_volts(cand.description)


def _candidate_power_w(cand: DeviceRecord) -> float | None:
    props = cand.raw_properties or {}
    return (
        parse_power_watts(cand.power)
        or parse_power_watts(props.get("Power(Watts)"))
        or parse_power_watts(cand.description)
    )


def _candidate_dielectric_rank(cand: DeviceRecord) -> int | None:
    props = cand.raw_properties or {}
    for raw in (
        cand.dielectric,
        props.get("Temperature Coefficient"),
        props.get("Dielectric"),
        cand.description,
    ):
        parsed = parse_dielectric_rank(raw)
        if parsed is not None:
            return parsed[1]
    return None


# Rated power of a resistor by footprint, assumed for an original part that does not state one.
FOOTPRINT_POWER_W: dict[str, float] = {"0402": 1 / 16, "0603": 1 / 10, "0805": 1 / 8, "1206": 1 / 4}

# Tolerance required of a replacement for a passive whose own tolerance is unknown. Resistors are
# held to the usual 1 % of a precision part. Capacitors are held to ±10 %, the grade of a common
# X7R part; 1 % would turn down every ceramic Basic Part and contradict the dielectric rule below.
UNKNOWN_TOLERANCE_PCT: dict[str, float] = {"resistor": 1.0, "capacitor": 10.0}

# A replacement capacitor must stand this multiple of the voltage across the original.
VOLTAGE_HEADROOM = 1.5


@dataclass(frozen=True)
class SpecFloors:
    """Limits a replacement part must meet, and where each of them came from."""

    max_tolerance_pct: float | None
    min_voltage_v: float | None
    min_power_w: float | None
    min_dielectric_rank: int | None
    # (limit, where it came from, value as shown to the reader) for every limit that applies.
    origins: tuple[tuple[str, str, str], ...]

    def describe(self) -> str:
        return "；".join(f"{label}={source}（{value}）" for label, source, value in self.origins)


def _voltage_across(comp: ComponentIR, ir: SchematicIR) -> float | None:
    """Voltage across the two pins of `comp`; None unless both sit on nets of a known voltage."""
    pin_names = sorted(comp.pin_nets())
    if len(pin_names) != 2:
        return None
    nets = [n for n in (ir.nets.get(name) for name in pin_names) if n is not None]
    if len(nets) != 2:
        return None
    voltages: list[float] = []
    for net in nets:
        if net.is_ground:
            voltages.append(0.0)
        elif net.is_power and net.inferred_voltage is not None:
            voltages.append(net.inferred_voltage)
        else:
            return None
    diff = abs(voltages[0] - voltages[1])
    # Equal-potential ground-to-ground capacitors (e.g. GND <-> CHASSIS_GND Y-caps or AGND <-> DGND
    # bridges) carry safety/isolation requirements that cannot be inferred from DC rail potential.
    if diff <= 1e-6:
        return None
    return diff


def derive_spec_floors(comp: ComponentIR, ir: SchematicIR, op_params: dict[str, Any]) -> tuple[SpecFloors | None, str]:
    """Work out the limits a replacement for `comp` has to meet.

    A limit the operation names or the original part states is kept, so a part with complete
    parameters is judged exactly as before. A missing one is derived: the tolerance of a passive
    falls back to the usual grade for its kind (1 % for a resistor, ±10 % for a capacitor), a
    capacitor's voltage rating from the voltage across its pins, a resistor's power rating from its
    footprint, and a capacitor's dielectric from the lowest grade accepted for a replacement. When a
    limit that applies to the part can be derived neither way, the replacement cannot be judged and
    `(None, reason)` is returned.
    """
    category = str(op_params.get("category") or comp.category)
    passive = category in {"resistor", "capacitor"}

    def stated(param: str, original: float | int | None, shown: str, cast: type) -> tuple[float | int | None, str, str]:
        if op_params.get(param) is not None:
            return cast(op_params[param]), "操作参数", shown
        if original is not None:
            return original, "原件参数", shown
        return None, "", shown

    max_tol, tol_src, _ = stated("min_tolerance_pct", comp.tolerance_pct, "", float)
    if max_tol is None and passive:
        max_tol, tol_src = UNKNOWN_TOLERANCE_PCT[category], "原件未知，取默认值"

    problems: list[str] = []

    min_v, v_src, _ = stated("min_voltage_v", comp.voltage_rating_v, "", float)
    if min_v is None and category == "capacitor":
        across = _voltage_across(comp, ir)
        if across is None:
            problems.append(f"耐压未知，且两端网络（{', '.join(sorted(comp.pin_nets())) or '未连接'}）的电压无法全部确定")
        else:
            min_v, v_src = round(across * VOLTAGE_HEADROOM, 3), "电路推导"

    min_w, w_src, _ = stated("min_power_w", comp.power_rating_w, "", float)
    if min_w is None and category == "resistor":
        fp = normalize_footprint(str(op_params.get("footprint") or comp.footprint))
        if fp in FOOTPRINT_POWER_W:
            min_w, w_src = FOOTPRINT_POWER_W[fp], f"封装默认（{fp}）"
        else:
            problems.append(f"功率未知，封装“{fp or comp.footprint or '未知'}”没有默认额定功率")

    original = comp.dielectric_rank
    min_diel, d_src, d_shown = stated(
        "min_dielectric_rank", original[1] if original else None, original[0] if original else "", int
    )
    if min_diel is None and category == "capacitor":
        x5r_rank = parse_dielectric_rank("X5R")
        assert x5r_rank is not None
        min_diel, d_src, d_shown = x5r_rank[1], "原件未知，要求不低于", "X5R"
    if min_diel is not None and not d_shown:
        d_shown = f"等级 {min_diel}"

    if problems:
        return None, f"原件的{'；'.join(problems)}，无法确认替换后不降级，已跳过替换。"

    origins = []
    if max_tol is not None:
        origins.append(("精度", tol_src, f"{max_tol:g}%"))
    if min_v is not None:
        origins.append(("耐压", v_src, f"{min_v:g}V"))
    if min_w is not None:
        origins.append(("功率", w_src, f"{min_w:g}W"))
    if min_diel is not None:
        origins.append(("介质", d_src, d_shown))
    return (
        SpecFloors(
            max_tolerance_pct=float(max_tol) if max_tol is not None else None,
            min_voltage_v=float(min_v) if min_v is not None else None,
            min_power_w=float(min_w) if min_w is not None else None,
            min_dielectric_rank=int(min_diel) if min_diel is not None else None,
            origins=tuple(origins),
        ),
        "",
    )


def is_candidate_non_degrading(
    cand: DeviceRecord,
    *,
    category: str,
    footprint: str,
    target_ohms: float | None = None,
    target_farads: float | None = None,
    max_tolerance_pct: float | None = None,
    min_voltage_v: float | None = None,
    min_power_w: float | None = None,
    min_dielectric_rank: int | None = None,
    require_basic: bool = True,
) -> bool:
    """Verify a candidate device is non-degrading (and a Basic Part by default), fail-closed."""
    if require_basic and not cand.is_basic_part:
        return False

    expected_fp = normalize_footprint(footprint)
    cand_fp = normalize_footprint(cand.footprint)
    if expected_fp and (not cand_fp or cand_fp != expected_fp):
        return False

    if category == "resistor" and target_ohms is not None and target_ohms > 0:
        c_ohms = parse_resistance_ohms(cand.value) or parse_resistance_ohms(cand.description)
        if c_ohms is None or abs(c_ohms - target_ohms) / target_ohms > 0.02:
            return False
    elif category == "capacitor" and target_farads is not None and target_farads > 0:
        c_farads = parse_capacitance_farads(cand.value) or parse_capacitance_farads(cand.description)
        if c_farads is None or abs(c_farads - target_farads) / target_farads > 0.05:
            return False

    # Fail-closed tolerance guard
    if max_tolerance_pct is not None:
        c_tol = parse_tolerance_pct(cand.tolerance) or parse_tolerance_pct(cand.description)
        if c_tol is None or c_tol > max_tolerance_pct + 1e-6:
            return False

    # Fail-closed rated voltage guard (mandatory for capacitors & high-voltage resistors)
    if min_voltage_v is not None and (category == "capacitor" or min_voltage_v >= 100.0):
        c_v = _candidate_voltage_v(cand)
        if c_v is None or c_v + 1e-6 < min_voltage_v:
            return False

    # Fail-closed rated power guard for resistors
    if min_power_w is not None and category == "resistor":
        c_w = _candidate_power_w(cand)
        if c_w is None or c_w + 1e-6 < min_power_w:
            return False

    # Fail-closed dielectric grade guard for capacitors (e.g. never downgrade X7R -> Y5V)
    if min_dielectric_rank is not None and category == "capacitor":
        c_diel = _candidate_dielectric_rank(cand)
        if c_diel is None or c_diel < min_dielectric_rank:
            return False

    return True


def resolve_basic_part(
    client: EdaClient,
    handle: SessionHandle,
    *,
    category: str,
    footprint: str = "0603",
    target_ohms: float | None = None,
    target_farads: float | None = None,
    max_tolerance_pct: float | None = None,
    min_voltage_v: float | None = None,
    min_power_w: float | None = None,
    min_dielectric_rank: int | None = None,
    preferred_lcsc: str | None = None,
) -> DeviceRecord | None:
    """Resolve a live-verified, non-degrading JLCPCB Basic Part via curated table or library search."""
    fp = normalize_footprint(footprint) or "0603"

    candidates_lcsc: list[str] = []
    if preferred_lcsc:
        candidates_lcsc.append(preferred_lcsc)
    curated = lookup_curated_basic_lcsc(
        category=category,
        footprint=fp,
        target_ohms=target_ohms,
        target_farads=target_farads,
    )
    if curated and curated not in candidates_lcsc:
        candidates_lcsc.append(curated)

    for cid in candidates_lcsc:
        try:
            dev = client.get_device_by_lcsc(handle, cid)
            if is_candidate_non_degrading(
                dev,
                category=category,
                footprint=fp,
                target_ohms=target_ohms,
                target_farads=target_farads,
                max_tolerance_pct=max_tolerance_pct,
                min_voltage_v=min_voltage_v,
                min_power_w=min_power_w,
                min_dielectric_rank=min_dielectric_rank,
            ):
                return dev
        except Exception as exc:
            logger.debug("查询优选基础库料号 %s 失败，继续尝试下一候选: %s", cid, exc)
            continue

    if category == "resistor" and target_ohms:
        wd = f"{format_ohms(target_ohms)} {fp} 1%"
    elif category == "capacitor" and target_farads:
        if target_farads >= 1e-6:
            wd = f"{target_farads * 1e6:g}uF {fp}"
        else:
            wd = f"{target_farads * 1e9:g}nF {fp}"
    else:
        return None

    try:
        groups = client.batch_search_devices(handle, [{"wd": wd, "limit": 8}])
        for cand in groups.get(wd, []):
            if cand.lcsc_id:
                try:
                    full = client.get_device_by_lcsc(handle, cand.lcsc_id)
                except Exception as exc:
                    logger.debug("拉取候选料号 %s 完整属性失败，回退至搜索摘要: %s", cand.lcsc_id, exc)
                    full = cand
            else:
                full = cand
            if is_candidate_non_degrading(
                full,
                category=category,
                footprint=fp,
                target_ohms=target_ohms,
                target_farads=target_farads,
                max_tolerance_pct=max_tolerance_pct,
                min_voltage_v=min_voltage_v,
                min_power_w=min_power_w,
                min_dielectric_rank=min_dielectric_rank,
            ):
                return full
    except Exception as exc:
        logger.debug("批量搜索基础库料号 %r 失败: %s", wd, exc)
        return None
    return None
