"""Deterministic JLCPCB Basic Part matcher with strict fail-closed non-degradation checks."""

from __future__ import annotations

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

# Live-verified JLCPCB Basic Part catalog: footprint -> [(numeric_value, lcsc_id)]
VERIFIED_BASIC_RESISTORS: dict[str, list[tuple[float, str]]] = {
    "0603": [
        (47.0, "C23182"),
        (100.0, "C22775"),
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
) -> bool:
    """Verify a candidate device is a genuine JLCPCB Basic Part without spec degradation (fail-closed)."""
    if not cand.is_basic_part:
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
        except Exception:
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
                except Exception:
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
    except Exception:
        return None
    return None
