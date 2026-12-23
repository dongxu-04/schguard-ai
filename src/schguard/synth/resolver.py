"""Live LCSC catalog resolver, JLCPCB Basic Part passive picker, and deterministic circuit math solver."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from schguard.agent.datasheet import (
    ChipApplicationCard,
    learn_chip_application_card,
    learn_chip_spec_card,
)
from schguard.agent.providers import LlmClient
from schguard.core.datasheet_fetch import (
    default_datasheet_cache_dir,
    fetch_datasheet_by_lcsc,
    normalize_lcsc_id,
)
from schguard.core.ir import ComponentIR
from schguard.core.knowledge import ChipKnowledgeStore, ChipSpecCard
from schguard.core.units import (
    COMMON_BASIC_OHMS,
    format_ohms,
    parse_capacitance_farads,
    parse_dielectric_rank,
)
from schguard.eco.bom_matcher import (
    FOOTPRINT_POWER_W,
    VERIFIED_BASIC_RESISTORS,
    is_candidate_non_degrading,
    resolve_basic_part,
)
from schguard.eda import DeviceRecord, EdaClient, EdaCliError, SessionHandle

from .preflight import OFFLINE_PART_SPECS
from .spec import BlockKind, FunctionalBlockSpec

# Live-verified default LCSC devices per functional block archetype
DEFAULT_ARCHETYPE_LCSC: dict[BlockKind, str] = {
    BlockKind.USBC_POWER_IN: "C2765186",       # 16-pin USB Type-C SMD receptacle
    BlockKind.LDO_REGULATOR: "C6186",          # AMS1117-3.3 SOT-223 Basic Part
    BlockKind.BUCK_REGULATOR: "C78989",        # SY8113BADC 18V/3A Synchronous Buck (Vref=0.6V)
    BlockKind.MCU_CORE: "C2913202",            # ESP32-S3-WROOM-1-N16R8
    BlockKind.USB_UART_BRIDGE: "C84681",       # CH340C SOP-16 crystalless USB-UART bridge
    BlockKind.I2C_PERIPHERAL: "C6482",         # AT24C256C-SSHL-T I2C EEPROM
    BlockKind.HEADER_IO: "C124378",             # 1x4P 2.54mm Pin Header
    BlockKind.LIION_CHARGER: "C382139",        # TP4056 single-cell Li-ion charger
    BlockKind.MOSFET_DRIVER: "C20917",         # AO3400A SOT-23 NMOS (30V)
    BlockKind.BUTTON_BANK: "C318884",          # 4-pin 6x6mm SMD tactile switch
}

# High-voltage 36V synchronous buck fallback for 24V industrial rails
DEFAULT_HIGH_VIN_BUCK_LCSC = "C2866787"        # LMR33630ADDA, 3.8V-36V, Vref=1.0V

# Verified common SMD power inductor fallback (4.7uH 3A shielded)
DEFAULT_BUCK_INDUCTOR_LCSC = "C408412"

# Live-verified 0603 Basic Part LEDs (queried via local lceda-pro):
# - red:   KT-0603R (C2286) Basic Part, 0603
# - white: KT-0603W (C2290) Basic Part, 0603
# No green/blue/yellow 0603 LED is a JLCPCB Basic Part in the local library, so those colors
# intentionally fall back to a live color-specific catalog search instead of mislabeling red.
DEFAULT_LED_LCSC_BY_COLOR: dict[str, str] = {
    "red": "C2286",
    "white": "C2290",
}

# Common 0603 red LED (Basic Part fallback; runtime falls back to live search)
DEFAULT_LED_LCSC = "C2286"

# Common 3225 12MHz SMD crystal (fallback handled by live search when unavailable)
DEFAULT_CRYSTAL_12MHZ_LCSC = "C9002"

# Common 22pF 0603 C0G load capacitor for crystals
DEFAULT_CRYSTAL_LOAD_CAP_LCSC = "C1653"

# Verified 5V unidirectional ESD/TVS diode for USB VBUS protection
DEFAULT_VBUS_TVS_LCSC = "C78399"


@dataclass(frozen=True)
class DividerSolution:
    """Exact resistor pair solving Vout = Vref * (1 + R_top / R_bot)."""

    r_top_ohms: float
    r_bot_ohms: float
    vref_v: float
    vout_target_v: float
    vout_calc_v: float
    rel_err_pct: float
    r_top_lcsc: str = ""
    r_bot_lcsc: str = ""
    from_curated_basic: bool = True


def solve_synthesis_divider(
    vref_v: float,
    vout_target_v: float,
    *,
    footprint: str = "0603",
    max_curated_err_pct: float = 1.8,
) -> DividerSolution:
    """Solve an optimal feedback divider pair prioritizing live-verified JLCPCB Basic Part resistors.

    First searches `VERIFIED_BASIC_RESISTORS[footprint]` (guaranteed Basic 1% parts). If the best
    curated pair exceeds `max_curated_err_pct`, also evaluates the wider `COMMON_BASIC_OHMS` pool.
    Always enforces sane feedback divider quiescent current (`2 uA <= I_fb <= 1 mA`).
    """
    if vref_v <= 0 or vout_target_v <= vref_v:
        raise ValueError(f"无效分压目标: vref={vref_v}V 必须大于 0 且小于 vout={vout_target_v}V")

    def _sane_pair(rt: float, rb: float) -> bool:
        i_fb = vout_target_v / (rt + rb)
        return 2e-6 <= i_fb <= 1e-3 and 4_700.0 <= rb <= 150_000.0 and 1_000.0 <= rt <= 330_000.0

    curated_entries = VERIFIED_BASIC_RESISTORS.get(footprint, VERIFIED_BASIC_RESISTORS["0603"])
    curated_map = {val: cid for val, cid in curated_entries}

    best_curated: DividerSolution | None = None
    for rb, rb_cid in curated_entries:
        for rt, rt_cid in curated_entries:
            if not _sane_pair(rt, rb):
                continue
            v_calc = vref_v * (1.0 + rt / rb)
            err_pct = ((v_calc - vout_target_v) / vout_target_v) * 100.0
            cand = DividerSolution(
                r_top_ohms=rt,
                r_bot_ohms=rb,
                vref_v=vref_v,
                vout_target_v=vout_target_v,
                vout_calc_v=round(v_calc, 4),
                rel_err_pct=round(err_pct, 2),
                r_top_lcsc=rt_cid,
                r_bot_lcsc=rb_cid,
                from_curated_basic=True,
            )
            if best_curated is None or (abs(cand.rel_err_pct), abs(rb - 15_000.0)) < (
                abs(best_curated.rel_err_pct),
                abs(best_curated.r_bot_ohms - 15_000.0),
            ):
                best_curated = cand

    if best_curated is not None and abs(best_curated.rel_err_pct) <= max_curated_err_pct:
        return best_curated

    best_wide: DividerSolution | None = best_curated
    for rb in COMMON_BASIC_OHMS:
        for rt in COMMON_BASIC_OHMS:
            if not _sane_pair(rt, rb):
                continue
            v_calc = vref_v * (1.0 + rt / rb)
            err_pct = ((v_calc - vout_target_v) / vout_target_v) * 100.0
            cand = DividerSolution(
                r_top_ohms=rt,
                r_bot_ohms=rb,
                vref_v=vref_v,
                vout_target_v=vout_target_v,
                vout_calc_v=round(v_calc, 4),
                rel_err_pct=round(err_pct, 2),
                r_top_lcsc=curated_map.get(rt, ""),
                r_bot_lcsc=curated_map.get(rb, ""),
                from_curated_basic=(rt in curated_map and rb in curated_map),
            )
            if best_wide is None or (abs(cand.rel_err_pct), 0 if cand.from_curated_basic else 1) < (
                abs(best_wide.rel_err_pct),
                0 if best_wide.from_curated_basic else 1,
            ):
                best_wide = cand

    if best_wide is None:
        raise ValueError(f"未能求解合法的分压电阻组合 (vref={vref_v}V -> vout={vout_target_v}V)")
    return best_wide


def _looks_like_capacitor(dev: DeviceRecord) -> bool:
    """Fail-closed sanity check: the LCSC hit must actually describe a capacitor."""
    hay = f"{dev.mpn} {dev.name} {dev.description} {dev.value}".upper()
    if any(bad in hay for bad in ("RELAY", "继电器", "RESISTOR", "电阻", "DIODE", "二极管", "INDUCTOR", "电感")):
        return False
    return (
        parse_capacitance_farads(dev.value) is not None
        or parse_capacitance_farads(dev.description) is not None
    )


def score_search_candidate(cand: DeviceRecord, query: str) -> float:
    """Rank a live LCSC library search result for schematic synthesis reliability."""
    score = 0.0
    if cand.is_basic_part:
        score += 40.0
    if normalize_lcsc_id(cand.lcsc_id):
        score += 20.0
    if cand.footprint.strip():
        score += 10.0

    q_tokens = [tok for tok in re.split(r"[^A-Z0-9]+", query.upper()) if len(tok) >= 2]
    hay = f"{cand.mpn} {cand.name} {cand.description}".upper()
    if q_tokens:
        hits = sum(1 for tok in q_tokens if tok in hay)
        score += 30.0 * (hits / len(q_tokens))
        if q_tokens[0] in cand.mpn.upper() or q_tokens[0] in cand.name.upper():
            score += 15.0

    # Penalize test fixtures, bare boards, sockets, or missing-symbol placeholders
    bad_hints = ("TEST SOCKET", "BURN-IN", "ADAPTER BOARD", "EVALUATION", "DEMO BOARD", "测试座", "开发板")
    if any(b in hay for b in bad_hints):
        score -= 60.0
    return score


class CatalogResolver:
    """Session-scoped device, passive Basic Part, and datasheet-spec resolver."""

    def __init__(
        self,
        eda: EdaClient,
        handle: SessionHandle,
        *,
        knowledge_store: ChipKnowledgeStore | None = None,
        prefer_basic_parts: bool = True,
        fetch_remote_datasheets: bool = True,
        local_datasheet_paths: Sequence[Path] | None = None,
        datasheet_cache_dir: Path | None = None,
        project_chip_cache_dir: Path | None = None,
        llm_client: LlmClient | None = None,
    ) -> None:
        self.eda = eda
        self.handle = handle
        self.knowledge_store = knowledge_store or ChipKnowledgeStore()
        self.prefer_basic_parts = prefer_basic_parts
        self.fetch_remote_datasheets = fetch_remote_datasheets
        self.local_datasheet_paths = list(local_datasheet_paths or [])
        self.datasheet_cache_dir = datasheet_cache_dir or default_datasheet_cache_dir()
        self.project_chip_cache_dir = project_chip_cache_dir
        self.llm_client = llm_client
        self._by_lcsc: dict[str, DeviceRecord] = {}
        self._by_query: dict[str, DeviceRecord] = {}
        self.learned_specs: list[ChipSpecCard] = []
        self.notes: list[str] = []

    def get_by_lcsc(self, lcsc_id: str) -> DeviceRecord:
        cid = normalize_lcsc_id(lcsc_id) or lcsc_id.strip().upper()
        if cid in self._by_lcsc:
            return self._by_lcsc[cid]
        dev = self.eda.get_device_by_lcsc(self.handle, cid)
        self._by_lcsc[cid] = dev
        return dev

    def search_best_device(self, query: str, *, limit: int = 8) -> DeviceRecord:
        key = query.strip().upper()
        if key in self._by_query:
            return self._by_query[key]
        cid = normalize_lcsc_id(query)
        if cid:
            dev = self.get_by_lcsc(cid)
            self._by_query[key] = dev
            return dev

        groups = self.eda.batch_search_devices(self.handle, [{"wd": query.strip(), "limit": limit}])
        candidates = groups.get(query.strip(), [])
        if not candidates:
            raise EdaCliError(f"立创系统库未检索到匹配器件: {query!r}", code="CATALOG_SEARCH_EMPTY")

        best = max(candidates, key=lambda c: score_search_candidate(c, query))
        if normalize_lcsc_id(best.lcsc_id):
            try:
                best = self.get_by_lcsc(best.lcsc_id)
            except EdaCliError:
                pass
        self._by_query[key] = best
        if best.lcsc_id:
            self._by_lcsc[best.lcsc_id.upper()] = best
        return best

    def resolve_primary_device(self, block: FunctionalBlockSpec) -> DeviceRecord:
        """Resolve the primary active IC or connector for a functional block."""
        if block.primary_lcsc.strip():
            return self.get_by_lcsc(block.primary_lcsc.strip())
        if block.part_query.strip():
            return self.search_best_device(block.part_query.strip())
        default_cid = DEFAULT_ARCHETYPE_LCSC.get(block.kind)
        if default_cid:
            return self.get_by_lcsc(default_cid)
        raise EdaCliError(
            f"模块 {block.block_id} ({block.kind.value}) 未指定 primary_lcsc 或 part_query，无法选型。",
            code="BLOCK_PART_UNSPECIFIED",
        )

    def _try_lcsc(self, lcsc_id: str) -> DeviceRecord | None:
        cid = (lcsc_id or "").strip()
        if not cid:
            return None
        try:
            return self.get_by_lcsc(cid)
        except EdaCliError:
            return None

    def resolve_led(
        self,
        *,
        forward_v: float = 2.0,
        color: str = "red",
        footprint: str = "0603",
        preferred_lcsc: str = "",
    ) -> DeviceRecord:
        """Resolve a common 2-pin LED; never guesses polarity (callers must read real pin names)."""
        del forward_v  # kept for callers/signature compatibility; Vf is sourced from the real device card
        dev = self._try_lcsc(preferred_lcsc)
        if dev is not None:
            return dev
        norm_color = (color or "red").strip().lower() or "red"
        fp_raw = (footprint or "0603").strip() or "0603"
        fp = fp_raw.lower()
        if fp == "0603" and norm_color in DEFAULT_LED_LCSC_BY_COLOR:
            dev = self._try_lcsc(DEFAULT_LED_LCSC_BY_COLOR[norm_color])
            if dev is not None:
                return dev
        color_txt = {
            "red": "红色",
            "green": "绿色",
            "blue": "蓝色",
            "yellow": "黄色",
            "white": "白色",
        }.get(norm_color, color.strip() or "红色")
        return self.search_best_device(f"{color_txt} LED {fp_raw} 贴片")

    def resolve_crystal(
        self,
        *,
        frequency_hz: float = 12_000_000.0,
        footprint: str = "3225",
        preferred_lcsc: str = "",
    ) -> DeviceRecord:
        """Resolve an SMD passive crystal for a bridge/oscillator."""
        freq_mhz = frequency_hz / 1_000_000.0
        dev = self._try_lcsc(preferred_lcsc)
        if dev is None and abs(freq_mhz - 12.0) < 0.01:
            dev = self._try_lcsc(DEFAULT_CRYSTAL_12MHZ_LCSC)
        if dev is not None:
            return dev
        return self.search_best_device(f"{freq_mhz:g}MHz {footprint} 无源晶振")

    def resolve_crystal_load_cap(
        self,
        farads: float = 22e-12,
        *,
        footprint: str = "0603",
    ) -> DeviceRecord:
        """Resolve a C0G/NP0 crystal load cap, preferring the verified 22pF Basic Part."""
        target_pf = farads * 1e12
        basic = self._try_lcsc(DEFAULT_CRYSTAL_LOAD_CAP_LCSC)
        if basic is not None and basic.is_basic_part:
            actual = parse_capacitance_farads(basic.description) or parse_capacitance_farads(basic.value)
            if actual is None or abs(actual - farads) / max(farads, 1e-15) <= 0.20:
                if actual is not None and abs(actual - farads) / max(farads, 1e-15) > 0.02:
                    self.notes.append(
                        f"晶振负载电容 {target_pf:g}pF 使用已验证 Basic Part "
                        f"{actual * 1e12:g}pF ({basic.lcsc_id})，偏差在晶振负载容差内。"
                    )
                return basic
        query = f"{target_pf:g}pF 50V {footprint} C0G 贴片电容"
        dev = self.search_best_device(query)
        if not _looks_like_capacitor(dev):
            raise EdaCliError(
                f"晶振负载电容检索 {query!r} 未返回真实电容（命中 {dev.lcsc_id} {dev.name}），"
                "已拒绝使用以免误装非电容元件。",
                code="SYNTH_PASSIVE_MISMATCH",
            )
        return dev

    def resolve_inductor(
        self,
        *,
        inductance_uh: float = 4.7,
        current_a: float = 3.0,
        preferred_lcsc: str = "",
    ) -> DeviceRecord:
        """Resolve a shielded SMD power inductor meeting a minimum current class."""
        dev = self._try_lcsc(preferred_lcsc) or self._try_lcsc(DEFAULT_BUCK_INDUCTOR_LCSC)
        if dev is not None:
            return dev
        return self.search_best_device(f"{inductance_uh:g}uH {current_a:g}A 屏蔽 功率电感")

    def resolve_button(
        self,
        *,
        pins: int = 4,
        preferred_lcsc: str = "",
        footprint: str = "6x6mm",
    ) -> DeviceRecord:
        """Resolve a tactile switch (2-pin or 4-pin)."""
        dev = self._try_lcsc(preferred_lcsc) or self._try_lcsc(DEFAULT_ARCHETYPE_LCSC[BlockKind.BUTTON_BANK])
        if dev is not None:
            return dev
        return self.search_best_device(f"{pins}脚 {footprint} 贴片 轻触开关")

    def resolve_diode(
        self,
        *,
        preferred_lcsc: str = "",
        query: str = "SS34 肖特基 二极管 SMA",
    ) -> DeviceRecord:
        """Resolve a 2-pin diode; polarity must be confirmed from real symbol pin names."""
        dev = self._try_lcsc(preferred_lcsc)
        if dev is not None:
            return dev
        return self.search_best_device(query)

    def resolve_resistor(
        self,
        ohms: float,
        *,
        footprint: str = "0603",
        preferred_lcsc: str = "",
        max_tolerance_pct: float = 1.0,
    ) -> DeviceRecord:
        """Resolve a verified JLCPCB Basic Part resistor meeting power and tolerance floors."""
        min_w = FOOTPRINT_POWER_W.get(footprint, 0.1)
        dev = resolve_basic_part(
            self.eda,
            self.handle,
            category="resistor",
            footprint=footprint,
            target_ohms=ohms,
            max_tolerance_pct=max_tolerance_pct,
            min_power_w=min_w,
            preferred_lcsc=preferred_lcsc or None,
        )
        if dev is not None:
            return dev
        if preferred_lcsc:
            return self.get_by_lcsc(preferred_lcsc)
        return self.search_best_device(f"{format_ohms(ohms)} {footprint} 1%")

    def resolve_capacitor(
        self,
        farads: float,
        *,
        rail_voltage_v: float = 5.0,
        footprint: str = "0603",
        preferred_lcsc: str = "",
    ) -> DeviceRecord:
        """Resolve a verified JLCPCB Basic Part capacitor with >= 1.5x voltage headroom and X5R+ dielectric.

        Automatically steps up footprint (`0603` -> `0805` -> `1206`) for higher-voltage bulk caps
        so 12V/24V rails never silently receive under-rated 10V 0603 ceramics.
        """
        min_v = round(max(10.0, abs(rail_voltage_v) * 1.5), 2)
        x5r = parse_dielectric_rank("X5R")
        min_diel = x5r[1] if x5r else 2
        fp_chain = [footprint] + [f for f in ("0603", "0805", "1206") if f != footprint]

        for idx, fp in enumerate(fp_chain):
            pref = preferred_lcsc if idx == 0 else None
            dev = resolve_basic_part(
                self.eda,
                self.handle,
                category="capacitor",
                footprint=fp,
                target_farads=farads,
                max_tolerance_pct=20.0,
                min_voltage_v=min_v,
                min_dielectric_rank=min_diel,
                preferred_lcsc=pref or None,
            )
            if dev is not None:
                if fp != footprint:
                    self.notes.append(
                        f"电容 ({farads * 1e6:g}uF @ {rail_voltage_v:g}V, 要求耐压 >= {min_v:g}V) "
                        f"已自动升级封装 {footprint} -> {fp} ({dev.lcsc_id}) 以满足耐压裕量。"
                    )
                return dev

        # Fallback: relax Basic-Part requirement only if voltage-safe Basic Part is unavailable
        if farads >= 1e-6:
            q = f"{farads * 1e6:g}uF {int(max(16, min_v))}V {fp_chain[-1]} X7R"
        else:
            q = f"{farads * 1e9:g}nF {int(max(16, min_v))}V {footprint} X7R"
        self.notes.append(f"未在基础库命中 {q}，降级为立创系统库检索。")
        # Rank live search candidates and validate every safety floor (real capacitor value,
        # >=1.5x voltage headroom, X5R+ dielectric, tolerance) instead of trusting the single
        # top-scored summary hit, which can be a mislabeled/junk catalog entry on a score tie.
        fallback_fp = fp_chain[-1] if farads >= 1e-6 else footprint
        groups = self.eda.batch_search_devices(self.handle, [{"wd": q, "limit": 16}])
        raw_candidates = groups.get(q, [])
        ordered = sorted(
            raw_candidates, key=lambda c: score_search_candidate(c, q), reverse=True
        )
        picked: DeviceRecord | None = None
        first_hit = ""
        checked = 0
        bad_hints = ("RELAY", "继电器", "RESISTOR", "电阻", "DIODE", "二极管", "INDUCTOR", "电感")
        for cand in ordered:
            cid = normalize_lcsc_id(cand.lcsc_id)
            if not cid:
                continue
            hay = f"{cand.mpn} {cand.name} {cand.description} {cand.value}".upper()
            if any(bad in hay for bad in bad_hints):
                continue
            if checked >= 10:
                break
            checked += 1
            try:
                full = self.get_by_lcsc(cid)
            except EdaCliError:
                if not first_hit:
                    first_hit = f"{cid} {cand.name}"
                continue
            if is_candidate_non_degrading(
                full,
                category="capacitor",
                footprint=fallback_fp,
                target_farads=farads,
                max_tolerance_pct=20.0,
                min_voltage_v=min_v,
                min_dielectric_rank=min_diel,
                require_basic=False,
            ):
                picked = full
                break
            if not first_hit:
                first_hit = f"{full.lcsc_id} {full.name}"
        if picked is None:
            raise EdaCliError(
                f"电容检索 {q!r} 未返回匹配的真实电容（首选命中 {first_hit or '无候选'}），"
                "已拒绝使用以免误装非电容、降额或错误容值元件。",
                code="SYNTH_PASSIVE_MISMATCH",
            )
        if normalize_lcsc_id(picked.lcsc_id):
            self._by_lcsc[picked.lcsc_id.upper()] = picked
        self._by_query[q.upper()] = picked
        return picked

    def resolve_chip_spec(
        self,
        dev: DeviceRecord,
        *,
        designator: str = "U1",
        require_vref: bool = False,
        learn_application: bool = False,
        symbol_pin_names: Sequence[str] | None = None,
    ) -> tuple[ChipSpecCard, ChipApplicationCard | None]:
        """Resolve L1/L2/L3 ChipSpecCard (and optional ChipApplicationCard) without blind guessing."""
        stub = ComponentIR(
            unique_id=dev.uuid or dev.lcsc_id or designator,
            designator=designator,
            name=dev.name,
            mpn=dev.mpn or dev.name,
            lcsc_id=dev.lcsc_id,
            description=dev.description,
            datasheet_url=dev.datasheet_url,
            raw_props=dict(dev.raw_properties),
        )
        spec = self.knowledge_store.resolve_spec(stub)
        offline = OFFLINE_PART_SPECS.get(
            normalize_lcsc_id(dev.lcsc_id) or (dev.lcsc_id or "").strip().upper()
        )
        if offline:
            updates: dict[str, float] = {}
            for field in ("vref_v", "vin_min_v", "vin_max_v", "dropout_v"):
                if getattr(spec, field) is None and offline.get(field) is not None:
                    updates[field] = float(offline[field])
            if updates:
                spec = spec.model_copy(update=updates)
                self.notes.append(
                    f"{dev.mpn or dev.lcsc_id} 使用离线经验证器件参数卡补齐: "
                    + ", ".join(f"{k}={v:g}" for k, v in sorted(updates.items()))
                    + "（未访问网络，来源: 内置离线规格卡）"
                )
        need_pdf = (require_vref and spec.vref_v is None) or learn_application
        app_card: ChipApplicationCard | None = None

        if need_pdf and normalize_lcsc_id(dev.lcsc_id):
            fetch_res = fetch_datasheet_by_lcsc(
                dev.lcsc_id,
                mpn=dev.mpn or dev.name,
                designators=[designator],
                direct_url_hint=dev.datasheet_url,
                local_paths=self.local_datasheet_paths,
                cache_dir=self.datasheet_cache_dir,
                offline=not self.fetch_remote_datasheets,
            )
            if fetch_res.path and Path(fetch_res.path).is_file() and self.llm_client is not None:
                ds_path = Path(fetch_res.path)
                if learn_application:
                    app_card, _usage = learn_chip_application_card(
                        mpn=dev.mpn or dev.name,
                        lcsc_id=dev.lcsc_id,
                        datasheet_path=ds_path,
                        llm_client=self.llm_client,
                        symbol_pin_names=symbol_pin_names,
                        cache_dir=self.project_chip_cache_dir,
                    )
                    learned = app_card.spec
                else:
                    learned, _usage = learn_chip_spec_card(
                        stub,
                        ds_path,
                        self.llm_client,
                        cache_dir=self.project_chip_cache_dir,
                    )
                self.knowledge_store.register_card(learned, persist_dir=self.project_chip_cache_dir)
                self.learned_specs.append(learned)
                spec = self.knowledge_store.resolve_spec(stub)
            elif fetch_res.path:
                self.notes.append(
                    f"已定位 {dev.mpn or dev.lcsc_id} 数据手册 ({fetch_res.path})，"
                    "但未配置 LLM 客户端，跳过自动抽取。"
                )
            else:
                self.notes.append(
                    f"未能获取 {dev.mpn or dev.lcsc_id} 数据手册: {fetch_res.error or fetch_res.status}"
                )

        return spec, app_card
