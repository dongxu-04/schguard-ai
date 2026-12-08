"""Deterministic electrical unit parsers and standard E24/E96 resistor math."""

from __future__ import annotations

import math
import re

# Standard E24 significant mantissas (1.0 .. 9.1)
E24_SERIES = (
    1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
    3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
)

# Common 1% E96-adjacent practical resistor values frequently available as JLCPCB Basic Parts
COMMON_BASIC_OHMS = (
    100.0, 120.0, 150.0, 200.0, 220.0, 330.0, 470.0, 510.0, 680.0,
    1_000.0, 1_200.0, 1_500.0, 1_800.0, 2_000.0, 2_200.0, 2_400.0, 2_700.0,
    3_000.0, 3_300.0, 3_900.0, 4_700.0, 5_100.0, 5_600.0, 6_800.0, 7_500.0, 8_200.0,
    10_000.0, 12_000.0, 15_000.0, 18_000.0, 20_000.0, 22_000.0, 24_000.0, 27_000.0,
    30_000.0, 33_000.0, 39_000.0, 47_000.0, 49_900.0, 51_000.0, 56_000.0, 68_000.0,
    75_000.0, 82_000.0, 100_000.0, 120_000.0, 150_000.0, 200_000.0, 220_000.0,
    300_000.0, 330_000.0, 470_000.0, 510_000.0, 1_000_000.0,
)

_RES_SHORTHAND_RE = re.compile(r"(?<![A-Za-z0-9])(\d+)([RrKkMm])(\d+)(?![A-Za-z0-9])")
_RES_STANDARD_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mΩ|mOhm|Ω|Ohm|ohm|kΩ|KΩ|kOhm|K|k|MΩ|MOhm|M|R|r)(?![A-Za-z0-9])"
)
_CAP_SHORTHAND_RE = re.compile(r"(?<![A-Za-z0-9])(\d+)([pPnNuUμµmM])(\d+)(?:[fF])?(?![A-Za-z0-9])")
_CAP_STANDARD_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(pF|pf|PF|nF|nf|NF|uF|uf|UF|μF|µF|mF|F)(?![A-Za-z0-9])"
)
_TOL_RE = re.compile(r"[±+\-]?\s*(\d+(?:\.\d+)?)\s*%")
_PPM_RE = re.compile(r"[±+\-]?\s*(\d+(?:\.\d+)?)\s*ppm", re.IGNORECASE)
_FOOTPRINT_RE = re.compile(r"(?:^|[^0-9])(0201|0402|0603|0805|1206|1210|2512)(?:[^0-9]|$)")

_VOLT_SHORTHAND_RE = re.compile(r"(?:^|[^A-Za-z0-9])(\d+)V(\d+)(?:[^A-Za-z0-9]|$)", re.IGNORECASE)
_VOLT_DECIMAL_RE = re.compile(r"(?:^|[^A-Za-z0-9])(\d+(?:\.\d+)?)V(?:[^A-Za-z0-9]|$)", re.IGNORECASE)
_GROUND_PATTERNS = (
    "GND",
    "AGND",
    "DGND",
    "PGND",
    "SGND",
    "VSS",
    "AVSS",
    "DVSS",
    "GND_POWER",
    "PWR_GND",
    "EARTH",
    "CHASSIS_GND",
)


def parse_resistance_ohms(text: str | None) -> float | None:
    """Parse resistor values like '5.1kΩ', '4K7', '2R2', '100Ω', '10k' into Ohms."""
    if not text:
        return None
    s = str(text).strip()
    if not s:
        return None

    m_short = _RES_SHORTHAND_RE.search(s)
    if m_short:
        whole, unit, frac = m_short.groups()
        val = float(f"{whole}.{frac}")
        u = unit.upper()
        mult = {"R": 1.0, "K": 1e3, "M": 1e6}[u]
        return val * mult

    m_std = _RES_STANDARD_RE.search(s)
    if m_std:
        val_s, unit = m_std.groups()
        val = float(val_s)
        u_low = unit.lower()
        if u_low in {"mω", "mohm"}:
            return val * 1e-3
        if u_low in {"ω", "ohm", "r"}:
            return val
        if u_low in {"kω", "kohm", "k"}:
            return val * 1e3
        if unit in {"M", "MΩ", "MOhm"}:
            return val * 1e6
    return None


def parse_capacitance_farads(text: str | None) -> float | None:
    """Parse capacitor values like '100nF', '0.1uF', '10μF', '4u7', '22pF' into Farads."""
    if not text:
        return None
    s = str(text).strip()
    if not s:
        return None

    m_std = _CAP_STANDARD_RE.search(s)
    if m_std:
        val_s, unit = m_std.groups()
        val = float(val_s)
        u_low = unit.lower()
        if u_low == "pf":
            return val * 1e-12
        if u_low == "nf":
            return val * 1e-9
        if u_low in {"uf", "μf", "µf"}:
            return val * 1e-6
        if u_low == "mf":
            return val * 1e-3
        if u_low == "f":
            return val

    m_short = _CAP_SHORTHAND_RE.search(s)
    if m_short:
        whole, unit, frac = m_short.groups()
        val = float(f"{whole}.{frac}")
        u = unit.lower()
        mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "μ": 1e-6, "µ": 1e-6, "m": 1e-3}[u]
        return val * mult
    return None


def parse_tolerance_pct(text: str | None) -> float | None:
    """Parse component tolerance percentage, e.g. '±0.1%' -> 0.1, '±5%' -> 5.0."""
    if not text:
        return None
    m = _TOL_RE.search(str(text))
    return float(m.group(1)) if m else None


def parse_tempco_ppm(text: str | None) -> float | None:
    """Parse temperature coefficient in ppm/C, e.g. '±25ppm/℃' -> 25.0."""
    if not text:
        return None
    m = _PPM_RE.search(str(text))
    return float(m.group(1)) if m else None


def normalize_footprint(footprint: str | None) -> str:
    """Normalize common SMD chip footprints such as 'R0603', 'C0402', '0603' -> '0603'."""
    if not footprint:
        return ""
    s = str(footprint).strip().upper()
    m = _FOOTPRINT_RE.search(s)
    if m:
        return m.group(1)
    return s


def is_ground_net(net_name: str | None) -> bool:
    """Return True if net_name represents a ground reference rail."""
    if not net_name:
        return False
    u = net_name.strip().upper().lstrip("+")
    if u in _GROUND_PATTERNS:
        return True
    tokens = re.split(r"[_\-\s/]+", u)
    return any(tok in {"GND", "AGND", "DGND", "PGND", "VSS"} for tok in tokens)


def infer_rail_voltage(net_name: str | None) -> float | None:
    """Infer nominal DC rail voltage from standard hardware net names like '3V3', '+5V', 'VBUS'."""
    if not net_name:
        return None
    u = net_name.strip().upper()
    if is_ground_net(u):
        return 0.0
    if any(tok in u for tok in ("VBUS", "USB_5V", "USB_VBUS", "V_USB")):
        return 5.0
    if any(tok in u for tok in ("VBAT", "V_BAT", "BATT")):
        return 3.7

    m_short = _VOLT_SHORTHAND_RE.search(u)
    if m_short:
        whole, frac = m_short.groups()
        v = float(f"{whole}.{frac}")
        if 0.5 <= v <= 60.0:
            return v

    m_dec = _VOLT_DECIMAL_RE.search(u)
    if m_dec:
        v = float(m_dec.group(1))
        if 0.5 <= v <= 60.0:
            return v

    return None


def format_ohms(ohms: float) -> str:
    """Format an ohm value into concise standard notation such as '5.1kΩ' or '100Ω'."""
    if ohms >= 1e6:
        v = ohms / 1e6
        return f"{v:g}MΩ"
    if ohms >= 1e3:
        v = ohms / 1e3
        return f"{v:g}kΩ"
    return f"{ohms:g}Ω"


def nearest_e24_resistor(ohms: float) -> float:
    """Snap a positive resistance in Ohms to the nearest E24 standard value."""
    if ohms <= 0:
        raise ValueError("ohms must be positive")
    exp = math.floor(math.log10(ohms))
    best_val = ohms
    best_err = float("inf")
    for e in (exp - 1, exp, exp + 1):
        scale = 10.0**e
        for m in E24_SERIES:
            cand = m * scale
            err = abs(cand - ohms) / ohms
            if err < best_err:
                best_err = err
                best_val = cand
    return round(best_val, 4)


def solve_feedback_divider(
    vref: float,
    vtarget: float,
    r_bot_fixed: float | None = None,
) -> tuple[float, float, float]:
    """Solve standard resistor pair (r_top, r_bot, vout_calc) for Vout = Vref * (1 + Rtop / Rbot)."""
    if vtarget <= vref or vref <= 0:
        raise ValueError(f"Invalid divider target: vref={vref}, vtarget={vtarget}")

    desired_ratio = (vtarget / vref) - 1.0
    if r_bot_fixed is not None and r_bot_fixed > 0:
        best_r_top = min(
            COMMON_BASIC_OHMS,
            key=lambda rt: abs(vref * (1.0 + rt / r_bot_fixed) - vtarget),
        )
        # Also test general E24 snapped value if closer
        e24_rt = nearest_e24_resistor(desired_ratio * r_bot_fixed)
        v_basic = vref * (1.0 + best_r_top / r_bot_fixed)
        v_e24 = vref * (1.0 + e24_rt / r_bot_fixed)
        if abs(v_e24 - vtarget) < abs(v_basic - vtarget):
            return e24_rt, r_bot_fixed, round(v_e24, 4)
        return best_r_top, r_bot_fixed, round(v_basic, 4)

    best_pair = (10_000.0, 10_000.0, vref * 2.0)
    best_err = float("inf")
    for r_bot in COMMON_BASIC_OHMS:
        if not (4_700.0 <= r_bot <= 100_000.0):
            continue
        for r_top in COMMON_BASIC_OHMS:
            if not (1_000.0 <= r_top <= 330_000.0):
                continue
            v_calc = vref * (1.0 + r_top / r_bot)
            err = abs(v_calc - vtarget) / vtarget
            if err < best_err:
                best_err = err
                best_pair = (r_top, r_bot, round(v_calc, 4))
    return best_pair
