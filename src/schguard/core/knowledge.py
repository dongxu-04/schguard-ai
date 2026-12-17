"""L1/L2/L3 Chip Spec Card knowledge store fusing .esch2 LCSC metadata, cached cards, and verified tables."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr

from schguard.log import get_logger

from .ir import ComponentIR

logger = get_logger(__name__)

# Built-in curated verified regulator feedback reference voltages (Vref in Volts)
# NOTE: Unknown chips NEVER fall back to blind guessing — they require a Datasheet Spec Card.
CURATED_DCDC_VREF: dict[str, tuple[float, str]] = {
    "SY8089": (0.6, "Silergy SY8089 datasheet: VREF = 0.6V, VOUT = 0.6 * (1 + R1/R2)"),
    "SY8088": (0.6, "Silergy SY8088 datasheet: VREF = 0.6V"),
    "SY8113": (0.6, "Silergy SY8113B datasheet: VREF = 0.6V, VOUT = 0.6 * (1 + R1/R2)"),
    "SY8120": (0.6, "Silergy SY8120 datasheet: VREF = 0.6V"),
    "MT3608": (0.6, "Aerosemi MT3608 datasheet: VREF = 0.6V"),
    "TLV62569": (0.6, "TI TLV62569 datasheet: VFB = 0.6V"),
    "TPS54302": (0.596, "TI TPS54302 datasheet: VREF = 0.596V"),
    "ETA1471": (0.6, "ETA1471 datasheet: VFB = 0.6V"),
    "JW5026": (0.6, "JoulWatt JW5026 datasheet: VFB = 0.6V"),
    "TPS562201": (0.768, "TI TPS562201 datasheet: VFB = 0.768V"),
    "TPS563201": (0.768, "TI TPS563201 datasheet: VFB = 0.768V"),
    "TPS563200": (0.765, "TI TPS563200 datasheet: VFB = 0.765V"),
    "MP2359": (0.81, "MPS MP2359 datasheet: VFB = 0.81V"),
    "MP1584": (0.8, "MPS MP1584 datasheet: VFB = 0.8V"),
    "MP2307": (0.925, "MPS MP2307 datasheet: VFB = 0.925V"),
    "MP2315": (0.8, "MPS MP2315 datasheet: VFB = 0.8V"),
    "MP1470": (0.8, "MPS MP1470 datasheet: VFB = 0.8V"),
    "TPS54331": (0.8, "TI TPS54331 datasheet: VREF = 0.8V"),
    "TPS5430": (1.221, "TI TPS5430 datasheet: VREF = 1.221V"),
    "LM2596": (1.23, "TI LM2596-ADJ datasheet: VFB = 1.23V"),
    "LM2576": (1.23, "TI LM2576-ADJ datasheet: VFB = 1.23V"),
    "XL1509": (1.23, "XLSEMI XL1509-ADJ datasheet: VFB = 1.23V"),
    "XL4015": (1.25, "XLSEMI XL4015 datasheet: VFB = 1.25V"),
    "MC34063": (1.25, "ON/TI MC34063A datasheet: Vref = 1.25V at CII/COMP pin 5"),
    "AMS1117-ADJ": (1.25, "AMS1117-ADJ datasheet: VREF = 1.25V"),
    "LM317": (1.25, "TI LM317 datasheet: VREF = 1.25V"),
}

# Built-in fallback dropout voltages (Volts) when L1 .esch2 'Voltage Dropout' is absent
CURATED_LDO_DROPOUT: dict[str, float] = {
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

# Built-in MCU minimum-system family specs (reset pull-up need & boot strapping pins)
CURATED_MCU_SPECS: dict[str, dict[str, Any]] = {
    "ESP32-C3": {"reset_needs_external_pullup": True, "boot_pins": ["GPIO9", "IO9"]},
    "ESP32-S3": {"reset_needs_external_pullup": True, "boot_pins": ["IO0", "GPIO0"]},
    "ESP32-S2": {"reset_needs_external_pullup": True, "boot_pins": ["IO0", "GPIO0"]},
    "ESP32": {"reset_needs_external_pullup": True, "boot_pins": ["IO0", "GPIO0"]},
    "ESP8266": {"reset_needs_external_pullup": True, "boot_pins": ["IO0", "GPIO0"]},
    "STM32": {"reset_needs_external_pullup": False, "boot_pins": ["BOOT0", "BOOT"]},
    "GD32": {"reset_needs_external_pullup": False, "boot_pins": ["BOOT0", "BOOT"]},
    "RP2040": {"reset_needs_external_pullup": True, "boot_pins": []},
    "NRF52": {"reset_needs_external_pullup": False, "boot_pins": []},
    "CH32": {"reset_needs_external_pullup": True, "boot_pins": ["BOOT0"]},
    "ATMEGA": {"reset_needs_external_pullup": True, "boot_pins": []},
}


class SpecEvidence(BaseModel):
    """Auditable provenance linking a chip parameter back to its exact source & quote."""

    source: str  # "esch2_lcsc_attr" | "datasheet_pdf" | "datasheet_text" | "curated_verified"
    page: int | None = None
    quote: str = ""
    # Filled in by datasheet evidence verification (schguard.agent.datasheet).
    field: str | None = None  # name(s) of the parameter(s) this quote supports, e.g. "vref_v"
    verified: bool | None = None  # True once the quote was located in the datasheet excerpt
    match: Literal["exact", "fuzzy", "page_fixed"] | None = None  # how the quote was located


class ChipSpecCard(BaseModel):
    """Structured electrical specification card for an IC (grounded in L1/L2/L3 sources)."""

    mpn: str
    lcsc_id: str = ""
    vref_v: float | None = None
    vref_formula: str = ""
    vin_min_v: float | None = None
    vin_max_v: float | None = None
    dropout_v: float | None = None
    output_voltage_v: float | None = None
    io_5v_tolerant: bool | None = None
    reset_pin: str = ""
    reset_needs_external_pullup: bool | None = None
    boot_pins: list[str] = Field(default_factory=list)
    special_pin_notes: list[str] = Field(default_factory=list)
    evidence: list[SpecEvidence] = Field(default_factory=list)
    # Why a value the model reported is missing from this card (dropped by evidence verification).
    verification_notes: list[str] = Field(default_factory=list)
    # Set by ChipKnowledgeStore.resolve_spec: the source that ended up supplying each field.
    _field_sources: dict[str, str] = PrivateAttr(default_factory=dict)

    @property
    def primary_source(self) -> str:
        return self.evidence[0].source if self.evidence else "unknown"

    def source_for(self, field: str) -> str:
        """The source behind one field of this card.

        A spec fused by `ChipKnowledgeStore.resolve_spec` records which layer supplied each field,
        because a later layer replaces the value of an earlier one. On a plain card the last piece
        of evidence naming the field is used; when no evidence names it, the first piece of
        evidence stands for the whole card.
        """
        if field in self._field_sources:
            return self._field_sources[field]
        for ev in reversed(self.evidence):
            if ev.field and field in {name.strip() for name in ev.field.split(",")}:
                return ev.source
        return self.primary_source


# How a reader knows each `SpecEvidence.source` code. The built-in tables carry no datasheet
# document number or page, so they are reported as 内置资料 rather than as datasheet evidence.
SOURCE_LABELS: dict[str, str] = {
    "curated_verified": "内置资料",
    "datasheet_pdf": "数据手册 PDF",
    "datasheet_text": "数据手册文本",
    "esch2_lcsc_attr": "LCSC 参数",
    "esch2_explicit_attr": "原理图标注",
    "unknown": "来源未知",
}


def describe_source(source: str) -> str:
    """Name a `SpecEvidence.source` code the way a reader knows it; an unknown code is returned as is."""
    return SOURCE_LABELS.get(source, source)


def sanitize_chip_key(text: str) -> str:
    """Convert an MPN or LCSC ID into a safe lowercase filename stem."""
    return re.sub(r"[^a-z0-9_.\-]+", "_", text.strip().lower()).strip("_") or "unknown_chip"


# The fields a cached card can supply to a fused spec.
_CARD_SPEC_FIELDS = (
    "vref_v",
    "vref_formula",
    "vin_min_v",
    "vin_max_v",
    "dropout_v",
    "output_voltage_v",
    "io_5v_tolerant",
    "reset_pin",
    "reset_needs_external_pullup",
    "boot_pins",
    "special_pin_notes",
)


def _has_value(value: Any) -> bool:
    """A card supplies a field unless it is None, an empty string or an empty list; 0 and False count."""
    return value is not None and value != "" and value != []


class ChipKnowledgeStore:
    """Three-tier chip knowledge pyramid: L1 .esch2 LCSC attrs -> L2/L3 Datasheet cards -> verified dict."""

    def __init__(self, cache_dirs: list[Path] | None = None) -> None:
        self._cards_by_lcsc: dict[str, ChipSpecCard] = {}
        self._cards_by_mpn: dict[str, ChipSpecCard] = {}
        self.cache_dirs: list[Path] = []
        for d in cache_dirs or []:
            self.load_cache_dir(d)

    def load_cache_dir(self, directory: Path) -> int:
        """Load cached ChipSpecCard JSON files from directory."""
        if not directory.is_dir():
            return 0
        self.cache_dirs.append(directory)
        loaded = 0
        for fp in sorted(directory.glob("*.json")):
            try:
                card = ChipSpecCard.model_validate_json(fp.read_text(encoding="utf-8"))
                self.register_card(card)
                loaded += 1
            except (OSError, ValueError) as exc:
                logger.warning("跳过无效的芯片规格卡缓存 %s: %s", fp, exc)
                continue
        return loaded

    def register_card(self, card: ChipSpecCard, persist_dir: Path | None = None) -> Path | None:
        """Register a learned/verified ChipSpecCard in memory and optionally persist to disk."""
        if card.lcsc_id:
            self._cards_by_lcsc[card.lcsc_id.strip().upper()] = card
        if card.mpn:
            self._cards_by_mpn[card.mpn.strip().upper()] = card
        if persist_dir is not None:
            persist_dir.mkdir(parents=True, exist_ok=True)
            key = sanitize_chip_key(card.lcsc_id or card.mpn)
            out_path = persist_dir / f"{key}.json"
            out_path.write_text(card.model_dump_json(indent=2), encoding="utf-8")
            return out_path
        return None

    def find_cached_card(self, comp: ComponentIR) -> ChipSpecCard | None:
        """Lookup a cached L2/L3 Datasheet Spec Card matching LCSC ID or MPN."""
        if comp.lcsc_id:
            hit = self._cards_by_lcsc.get(comp.lcsc_id.strip().upper())
            if hit is not None:
                return hit
        text = f"{comp.mpn} {comp.name} {comp.value}".upper()
        for mpn_key, card in self._cards_by_mpn.items():
            if mpn_key and mpn_key in text:
                return card
        return None

    def resolve_spec(self, comp: ComponentIR) -> ChipSpecCard:
        """Fuse L1 (.esch2 attrs) + L2/L3 (cached/learned datasheet card) + verified curated tables."""
        card = ChipSpecCard(mpn=comp.mpn or comp.name or comp.designator, lcsc_id=comp.lcsc_id)
        evidence: list[SpecEvidence] = []

        # --- Layer 0: Explicit schematic attribute override (e.g. user annotated Vref) ---
        for key in ("Vref", "VREF", "FB_Vref"):
            raw = comp.raw_props.get(key)
            if raw is not None:
                try:
                    val = float(str(raw).upper().replace("V", "").strip())
                    if 0.1 <= val <= 5.0:
                        card.vref_v = val
                        card._field_sources["vref_v"] = "esch2_explicit_attr"
                        evidence.append(SpecEvidence(source="esch2_explicit_attr", quote=f"{key}={raw}"))
                        break
                except ValueError:
                    pass

        # --- Layer 1: Embedded .esch2 LCSC parametric metadata (0ms, covers entire LCSC catalog) ---
        if comp.supply_range_v is not None:
            card.vin_min_v, card.vin_max_v = comp.supply_range_v
            card._field_sources.update(vin_min_v="esch2_lcsc_attr", vin_max_v="esch2_lcsc_attr")
            evidence.append(
                SpecEvidence(
                    source="esch2_lcsc_attr",
                    quote=f"Voltage - Supply = {comp.raw_props.get('Voltage - Supply')}",
                )
            )
        elif comp.max_supply_v is not None:
            card.vin_max_v = comp.max_supply_v
            card._field_sources["vin_max_v"] = "esch2_lcsc_attr"
            evidence.append(
                SpecEvidence(
                    source="esch2_lcsc_attr",
                    quote=f"Voltage - Supply = {comp.raw_props.get('Voltage - Supply')}",
                )
            )

        if comp.dropout_v is not None:
            card.dropout_v = comp.dropout_v
            card._field_sources["dropout_v"] = "esch2_lcsc_attr"
            evidence.append(
                SpecEvidence(
                    source="esch2_lcsc_attr",
                    quote=f"Voltage Dropout = {comp.raw_props.get('Voltage Dropout')}",
                )
            )

        if comp.output_voltage_v is not None:
            card.output_voltage_v = comp.output_voltage_v
            card._field_sources["output_voltage_v"] = "esch2_lcsc_attr"
            evidence.append(
                SpecEvidence(
                    source="esch2_lcsc_attr",
                    quote=f"Output Voltage = {comp.raw_props.get('Output Voltage')}",
                )
            )

        # --- Layer 2/3: Cached or on-demand learned Datasheet Spec Card (highest semantic authority) ---
        cached = self.find_cached_card(comp)
        if cached is not None:
            for name in _CARD_SPEC_FIELDS:
                value = getattr(cached, name)
                if not _has_value(value):
                    continue
                setattr(card, name, list(value) if isinstance(value, list) else value)
                card._field_sources[name] = cached.source_for(name)
            evidence.extend(cached.evidence)

        # --- Verified curated fallback tables (only fill still-missing fields; NEVER blind-guess Vref) ---
        text = f"{comp.name} {comp.mpn} {comp.value} {comp.description}".upper()

        if card.vref_v is None:
            # Match longer keys first (e.g. AMS1117-ADJ before AMS1117)
            for model in sorted(CURATED_DCDC_VREF, key=len, reverse=True):
                if model in text:
                    vref_val, quote = CURATED_DCDC_VREF[model]
                    card.vref_v = vref_val
                    card._field_sources["vref_v"] = "curated_verified"
                    evidence.append(SpecEvidence(source="curated_verified", quote=quote))
                    break

        if card.dropout_v is None:
            for model in sorted(CURATED_LDO_DROPOUT, key=len, reverse=True):
                if model in text:
                    card.dropout_v = CURATED_LDO_DROPOUT[model]
                    card._field_sources["dropout_v"] = "curated_verified"
                    evidence.append(
                        SpecEvidence(
                            source="curated_verified",
                            quote=f"{model} typical minimum dropout ~{card.dropout_v}V",
                        )
                    )
                    break

        for fam in sorted(CURATED_MCU_SPECS, key=len, reverse=True):
            if fam in text:
                mspec = CURATED_MCU_SPECS[fam]
                if card.reset_needs_external_pullup is None:
                    card.reset_needs_external_pullup = mspec["reset_needs_external_pullup"]
                    card._field_sources["reset_needs_external_pullup"] = "curated_verified"
                if not card.boot_pins and mspec["boot_pins"]:
                    card.boot_pins = list(mspec["boot_pins"])
                    card._field_sources["boot_pins"] = "curated_verified"
                break

        card.evidence = evidence
        return card
