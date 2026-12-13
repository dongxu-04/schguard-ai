"""Deterministic electrical unit parsers, power-rail filters, and standard E24/E96 resistor math."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

# Standard E24 significant mantissas (1.0 .. 9.1)
E24_SERIES = (
    1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
    3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
)

# Standard E96 1% significant mantissas (1.00 .. 9.76)
E96_SERIES = (
    1.00, 1.02, 1.05, 1.07, 1.10, 1.13, 1.15, 1.18, 1.21, 1.24, 1.27, 1.30,
    1.33, 1.37, 1.40, 1.43, 1.47, 1.50, 1.54, 1.58, 1.62, 1.65, 1.69, 1.74,
    1.78, 1.82, 1.87, 1.91, 1.96, 2.00, 2.05, 2.10, 2.15, 2.21, 2.26, 2.32,
    2.37, 2.43, 2.49, 2.55, 2.61, 2.67, 2.74, 2.80, 2.87, 2.94, 3.01, 3.09,
    3.16, 3.24, 3.32, 3.40, 3.48, 3.57, 3.65, 3.74, 3.83, 3.92, 4.02, 4.12,
    4.22, 4.32, 4.42, 4.53, 4.64, 4.75, 4.87, 4.99, 5.11, 5.23, 5.36, 5.49,
    5.62, 5.76, 5.90, 6.04, 6.19, 6.34, 6.49, 6.65, 6.81, 6.98, 7.15, 7.32,
    7.50, 7.68, 7.87, 8.06, 8.25, 8.45, 8.66, 8.87, 9.09, 9.31, 9.53, 9.76,
)

# Common 1% practical resistor values widely stocked as JLCPCB Basic Parts
COMMON_BASIC_OHMS = (
    47.0, 100.0, 120.0, 150.0, 200.0, 220.0, 330.0, 470.0, 510.0, 680.0,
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

_VOLT_VAL_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mV|V)\b", re.IGNORECASE)
_VOLT_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*V?\s*(?:~|-|–|to)\s*(\d+(?:\.\d+)?)\s*V",
    re.IGNORECASE,
)
_POWER_FRAC_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+)\s*/\s*(\d+)\s*W\b", re.IGNORECASE)
_POWER_STD_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mW|W)\b", re.IGNORECASE)
_CURRENT_STD_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(uA|μA|µA|mA|A)(?![A-Za-z0-9])")

# A rail voltage inside a net name (matched against the upper-cased name): an optional minus sign,
# the value written as `5V`, `3.3V` or the shorthand `3V3`, and an optional single-letter power
# domain such as the `A` in `3V3A`. The letter has to stand alone, so `5VIN` and `3V3AUX` are not
# rail voltages. A minus only counts as a sign at the start of a name or after a separator, never
# as the hyphen in `VDD-3V3`.
_RAIL_VOLTAGE_RE = re.compile(r"(?<![A-Z0-9.])(-?)(\d+(?:\.\d+)?)V(?:(\d+))?([A-Z])?(?![A-Z0-9])")

# Substrings that mark a net as a supply even when its name carries no voltage.
_POWER_RAIL_KEYWORDS = (
    "VCC",
    "VDD",
    "VBUS",
    "VIN",
    "VOUT",
    "VBAT",
    "VSYS",
    "PVDD",
    "AVDD",
    "VPP",
    "VGH",
    "VGL",
    "VPWR",
)

# Names that are a supply rail only as a whole: `PWR` is a rail, `PWR_SEQ` is a signal.
_POWER_RAIL_NAMES = {"PWR", "POWER", "PWR_IN", "PWR_OUT", "PWR_MAIN", "VMAIN", "VREG"}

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

# Tokens that indicate a non-power signal/sense/control net even if it mentions a rail voltage
_SIGNAL_NET_TOKENS = {
    "DET",
    "DETECT",
    "SENSE",
    "SNS",
    "MON",
    "MONITOR",
    "EN",
    "ENABLE",
    "PG",
    "PGOOD",
    "GOOD",
    "ADC",
    "FB",
    "VFB",
    "SW",
    "LX",
    "BST",
    "BOOT",
    "DRV",
    "GATE",
    "CTRL",
    "FLAG",
    "FAULT",
    "INT",
    "IRQ",
    "RST",
    "RESET",
    "NRST",
    "SIG",
    "DATA",
    "SDA",
    "SCL",
    "TX",
    "RX",
    "TXD",
    "RXD",
    "CLK",
    "MISO",
    "MOSI",
    "CS",
    "PWM",
    "LED",
    "KEY",
    "BTN",
    "ALERT",
    "STAT",
    "STATUS",
    "CHG",
    "IND",
    "INDICATOR",
    "DRIVE",
    "OK",
    "CTL",
    "FLT",
    "SHDN",
    "COMP",
    "SS",
}

_DIELECTRIC_RANKS: tuple[tuple[str, int], ...] = (
    ("C0G", 4),
    ("NP0", 4),
    ("X7R", 3),
    ("X7S", 2),
    ("X6S", 2),
    ("X5R", 2),
    ("Y5V", 1),
    ("Z5U", 1),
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


def parse_voltage_volts(text: str | None) -> float | None:
    """Parse a single voltage rating/value like '50V', '16V', '1.1V@(800mA)', '300mV'."""
    if not text:
        return None
    m = _VOLT_VAL_RE.search(str(text))
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    return val * 1e-3 if unit == "mv" else val


def parse_voltage_range(text: str | None) -> tuple[float, float] | None:
    """Parse supply range like '4.5V~18V', '1.7V-5.5V', or '5V；3.3V' into (vmin, vmax)."""
    if not text:
        return None
    s = str(text).strip()
    m = _VOLT_RANGE_RE.search(s)
    if m:
        v1, v2 = float(m.group(1)), float(m.group(2))
        return (min(v1, v2), max(v1, v2))
    # Handle discrete voltage list like "5V；3.3V"
    vals = [
        float(v) * (1e-3 if u.lower() == "mv" else 1.0)
        for v, u in _VOLT_VAL_RE.findall(s)
    ]
    if len(vals) >= 2:
        return (min(vals), max(vals))
    return None


def parse_power_watts(text: str | None) -> float | None:
    """Parse rated power like '100mW', '1/10W', '0.25W', '1/4W' into Watts."""
    if not text:
        return None
    s = str(text)
    m_frac = _POWER_FRAC_RE.search(s)
    if m_frac:
        num, den = float(m_frac.group(1)), float(m_frac.group(2))
        return num / den if den > 0 else None
    m_std = _POWER_STD_RE.search(s)
    if m_std:
        val = float(m_std.group(1))
        return val * 1e-3 if m_std.group(2).lower() == "mw" else val
    return None


def parse_current_amps(text: str | None) -> float | None:
    """Parse rated current like '50mA', '1.5A', '500uA', '50mA@30VDC' into Amperes."""
    if not text:
        return None
    m = _CURRENT_STD_RE.search(str(text))
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    if unit in {"uA", "μA", "µA"}:
        return val * 1e-6
    if unit == "mA":
        return val * 1e-3
    return val


def parse_dielectric_rank(text: str | None) -> tuple[str, int] | None:
    """Parse capacitor dielectric code and quality rank (C0G=4, X7R=3, X5R=2, Y5V=1)."""
    if not text:
        return None
    u = str(text).upper()
    for code, rank in _DIELECTRIC_RANKS:
        if code in u:
            return code, rank
    return None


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


def is_signal_like_net(net_name: str | None) -> bool:
    """Return True if net_name carries explicit signal/sense/control tokens (not a DC power rail)."""
    if not net_name:
        return False
    tokens = [tok for tok in re.split(r"[^A-Z0-9]+", net_name.strip().upper()) if tok]
    return any(tok in _SIGNAL_NET_TOKENS for tok in tokens)


@dataclass(frozen=True)
class RailClassification:
    """What a net name says about its net.

    `domain` groups rails that belong together: a rail with a voltage in its name is known by that
    designation (`3V3A` for `3V3A` and for `PWR_3V3A` alike), any other rail or ground by its name.
    It is empty for nets that are neither.
    """

    is_power: bool
    is_ground: bool
    voltage: float | None
    domain: str


_NOT_A_RAIL = RailClassification(is_power=False, is_ground=False, voltage=None, domain="")


def classify_rail(net_name: str | None) -> RailClassification:
    """Classify a net by its name as a supply rail, a ground, or neither.

    This is the one place that decides; the IR (`NetIR.from_name`) and the layout engine
    (`classify_net_flag`) both ask here, so they cannot disagree. A net with a signal token in its
    name (`VBUS_DET`, `3V3_EN`, `PWR_IND`) is never a rail. A rail voltage keeps its sign, so `-5V`
    is -5.0 V.
    """
    if not net_name or not net_name.strip():
        return _NOT_A_RAIL
    u = net_name.strip().upper()
    bare = u.lstrip("+-")
    if is_ground_net(u):
        return RailClassification(is_power=False, is_ground=True, voltage=0.0, domain=bare)
    if is_signal_like_net(u):
        return _NOT_A_RAIL

    m = _RAIL_VOLTAGE_RE.search(u)
    if m:
        sign, whole, frac, letter = m.group(1), m.group(2), m.group(3), m.group(4)
        v = float(f"{whole}.{frac}") if frac else float(whole)
        if 0.5 <= v <= 60.0:
            signed = -v if sign else v
            return RailClassification(
                is_power=True,
                is_ground=False,
                voltage=signed,
                domain=f"{sign}{whole}V{frac or ''}{letter or ''}",
            )

    if any(tok in u for tok in ("VBUS", "USB_5V", "USB_VBUS", "V_USB")):
        return RailClassification(is_power=True, is_ground=False, voltage=5.0, domain="VBUS")
    if any(tok in u for tok in ("VBAT", "V_BAT", "BATT")):
        return RailClassification(is_power=True, is_ground=False, voltage=3.7, domain="VBAT")

    if any(k in u for k in _POWER_RAIL_KEYWORDS) or bare in _POWER_RAIL_NAMES:
        return RailClassification(is_power=True, is_ground=False, voltage=None, domain=bare)
    return _NOT_A_RAIL


def infer_rail_voltage(net_name: str | None) -> float | None:
    """Nominal DC rail voltage taken from a net name such as '3V3', '+5V' or '-5V'; None for other nets."""
    return classify_rail(net_name).voltage


def format_ohms(ohms: float) -> str:
    """Format an ohm value into concise standard notation such as '5.1kΩ' or '100Ω'."""
    if ohms >= 1e6:
        v = ohms / 1e6
        return f"{v:g}MΩ"
    if ohms >= 1e3:
        v = ohms / 1e3
        return f"{v:g}kΩ"
    return f"{ohms:g}Ω"


def nearest_standard_resistor(ohms: float, series: tuple[float, ...] = E24_SERIES) -> float:
    """Snap a positive resistance in Ohms to the nearest standard E24/E96 value."""
    if ohms <= 0:
        raise ValueError("ohms must be positive")
    exp = math.floor(math.log10(ohms))
    best_val = ohms
    best_err = float("inf")
    for e in (exp - 1, exp, exp + 1):
        scale = 10.0**e
        for m in series:
            cand = m * scale
            err = abs(cand - ohms) / ohms
            if err < best_err:
                best_err = err
                best_val = cand
    return round(best_val, 4)


def nearest_e24_resistor(ohms: float) -> float:
    """Snap a positive resistance in Ohms to the nearest E24 standard value."""
    return nearest_standard_resistor(ohms, E24_SERIES)


def nearest_e96_resistor(ohms: float) -> float:
    """Snap a positive resistance in Ohms to the nearest E96 1% standard value."""
    return nearest_standard_resistor(ohms, E96_SERIES)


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


@dataclass(frozen=True)
class DividerFixPlan:
    """Optimal minimum-churn resistor change plan for a DCDC FB divider."""

    target_role: Literal["top", "bot"]
    r_top_ohms: float
    r_bot_ohms: float
    vout_calc: float
    rel_err_pct: float
    uses_basic_pool: bool


def solve_optimal_feedback_fix(
    vref: float,
    vtarget: float,
    *,
    r_top_cur: float,
    r_bot_cur: float,
    candidate_ohms: tuple[float, ...] = COMMON_BASIC_OHMS,
) -> DividerFixPlan:
    """Choose the best single-resistor swap ('top' or 'bot') minimizing output voltage error.

    Evaluates both keeping R_bot fixed (changing R_top) and keeping R_top fixed (changing R_bot)
    over JLCPCB Basic Part standard resistor values while keeping divider quiescent current sane
    (2 uA <= I_fb <= 1 mA). Falls back to E96 if no Basic Part single-swap stays within 3%.
    """
    if vtarget <= vref or vref <= 0:
        raise ValueError(f"Invalid divider target: vref={vref}, vtarget={vtarget}")

    def _sane_current(rt: float, rb: float) -> bool:
        i_fb = vtarget / (rt + rb)
        return 2e-6 <= i_fb <= 1e-3

    candidates: list[DividerFixPlan] = []
    # Strategy A: keep R_bot fixed, vary R_top
    for rt in candidate_ohms:
        if not _sane_current(rt, r_bot_cur):
            continue
        v_calc = vref * (1.0 + rt / r_bot_cur)
        err_pct = ((v_calc - vtarget) / vtarget) * 100.0
        candidates.append(
            DividerFixPlan(
                target_role="top",
                r_top_ohms=rt,
                r_bot_ohms=r_bot_cur,
                vout_calc=round(v_calc, 4),
                rel_err_pct=round(err_pct, 2),
                uses_basic_pool=True,
            )
        )

    # Strategy B: keep R_top fixed, vary R_bot
    for rb in candidate_ohms:
        if not _sane_current(r_top_cur, rb):
            continue
        v_calc = vref * (1.0 + r_top_cur / rb)
        err_pct = ((v_calc - vtarget) / vtarget) * 100.0
        candidates.append(
            DividerFixPlan(
                target_role="bot",
                r_top_ohms=r_top_cur,
                r_bot_ohms=rb,
                vout_calc=round(v_calc, 4),
                rel_err_pct=round(err_pct, 2),
                uses_basic_pool=True,
            )
        )

    if candidates:
        best_basic = min(candidates, key=lambda c: (abs(c.rel_err_pct), 0 if c.target_role == "top" else 1))
        if abs(best_basic.rel_err_pct) <= 3.0:
            return best_basic

    # Fallback: E96 1% single resistor swap
    desired_ratio = (vtarget / vref) - 1.0
    e96_top = nearest_e96_resistor(desired_ratio * r_bot_cur)
    v_top = vref * (1.0 + e96_top / r_bot_cur)
    plan_top = DividerFixPlan(
        target_role="top",
        r_top_ohms=e96_top,
        r_bot_ohms=r_bot_cur,
        vout_calc=round(v_top, 4),
        rel_err_pct=round(((v_top - vtarget) / vtarget) * 100.0, 2),
        uses_basic_pool=False,
    )
    e96_bot = nearest_e96_resistor(r_top_cur / desired_ratio)
    v_bot = vref * (1.0 + r_top_cur / e96_bot)
    plan_bot = DividerFixPlan(
        target_role="bot",
        r_top_ohms=r_top_cur,
        r_bot_ohms=e96_bot,
        vout_calc=round(v_bot, 4),
        rel_err_pct=round(((v_bot - vtarget) / vtarget) * 100.0, 2),
        uses_basic_pool=False,
    )
    return plan_top if abs(plan_top.rel_err_pct) <= abs(plan_bot.rel_err_pct) else plan_bot
