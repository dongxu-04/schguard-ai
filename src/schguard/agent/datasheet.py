"""L3 On-demand Datasheet PDF/Text reader & LLM-grounded ChipSpecCard learner."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal, Sequence

from pydantic import BaseModel, Field

from schguard.core.ir import ComponentIR
from schguard.core.knowledge import ChipSpecCard, SpecEvidence, sanitize_chip_key

from .providers import LlmClient, LlmResponse, ProviderError

_SPEC_KEYWORDS: tuple[tuple[str, int], ...] = (
    ("reference voltage", 6),
    ("feedback voltage", 6),
    ("vref", 5),
    ("vfb", 5),
    ("vout =", 5),
    ("vout=", 5),
    ("参考电压", 6),
    ("反馈电压", 6),
    ("基准电压", 6),
    ("dropout", 5),
    ("压差", 5),
    ("absolute maximum", 4),
    ("electrical characteristics", 5),
    ("pin description", 4),
    ("pin configuration", 3),
    ("typical application", 4),
    ("5v tolerant", 5),
    ("5v-tolerant", 5),
    ("strapping", 4),
    ("boot", 3),
    ("reset", 3),
    ("en pin", 3),
    ("supply voltage", 3),
    ("operating input voltage", 4),
)

_SUPPORTED_DATASHEET_EXTS = {".pdf", ".txt", ".md"}

# A quote that is not a literal substring still counts as real when its best same-length window
# on a page is at least this similar. Tolerates broken lines and displaced table cells.
FUZZY_MATCH_THRESHOLD = 0.85

# Fields of DatasheetLearnOutput that hold a number; all of them are in volts.
_NUMERIC_SPEC_FIELDS: tuple[str, ...] = ("vref_v", "vin_min_v", "vin_max_v", "dropout_v", "output_voltage_v")


class DatasheetLearnOutput(BaseModel):
    """Strict structured schema returned by LLM when reading datasheet excerpts."""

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


PinElectricalRole = Literal[
    "power_in",
    "power_out",
    "ground",
    "enable",
    "reset",
    "feedback",
    "switch",
    "bootstrap",
    "i2c_scl",
    "i2c_sda",
    "spi_sck",
    "spi_mosi",
    "spi_miso",
    "spi_cs",
    "uart_tx",
    "uart_rx",
    "usb_dp",
    "usb_dm",
    "clock",
    "analog",
    "gpio",
    "nc",
    "other",
]


class PinApplicationHint(BaseModel):
    """Evidence-backed functional role for one IC pin extracted from a datasheet."""

    pin_name: str
    role: PinElectricalRole = "other"
    recommended_connection: str = ""
    passive_value: str = ""
    note: str = ""


class DatasheetApplicationLearnOutput(DatasheetLearnOutput):
    """Extended datasheet learning output including typical-application pin roles."""

    pin_roles: list[PinApplicationHint] = Field(default_factory=list)
    typical_passives: list[str] = Field(default_factory=list)


class ChipApplicationCard(BaseModel):
    """Synthesis-ready application card combining verified ChipSpecCard and pin-role topology hints."""

    spec: ChipSpecCard
    pin_roles: list[PinApplicationHint] = Field(default_factory=list)
    typical_passives: list[str] = Field(default_factory=list)
    symbol_bound_pins: list[str] = Field(default_factory=list)
    symbol_unbound_pins: list[str] = Field(default_factory=list)


def _normalize_token(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", text.upper())


def find_local_datasheet(
    project_dir: Path,
    comp: ComponentIR,
    extra_paths: list[Path] | None = None,
) -> Path | None:
    """Locate a local datasheet PDF/TXT/MD file matching component LCSC ID or MPN."""
    candidates: list[Path] = []
    for p in extra_paths or []:
        if p.is_file() and p.suffix.lower() in _SUPPORTED_DATASHEET_EXTS:
            candidates.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in _SUPPORTED_DATASHEET_EXTS:
                    candidates.append(child)

    ds_dir = project_dir / "datasheets"
    if ds_dir.is_dir():
        for child in sorted(ds_dir.rglob("*")):
            if child.is_file() and child.suffix.lower() in _SUPPORTED_DATASHEET_EXTS:
                candidates.append(child)

    if not candidates:
        return None

    # Build normalized keys from most specific to broader base model prefix
    keys: list[str] = []
    for raw in (comp.lcsc_id, comp.mpn, comp.name):
        norm = _normalize_token(raw)
        if len(norm) >= 4 and norm not in keys:
            keys.append(norm)
            # Also match base part prefix before package suffix (e.g. TPS54332DDAR -> TPS54332)
            m_base = re.match(r"([A-Z]{2,6}\d{3,6})", norm)
            if m_base and m_base.group(1) not in keys:
                keys.append(m_base.group(1))

    for key in keys:
        for fp in candidates:
            stem_norm = _normalize_token(fp.stem)
            if key in stem_norm or (len(stem_norm) >= 5 and stem_norm in key):
                return fp
    return None


def extract_datasheet_excerpts(file_path: Path, *, max_chars: int = 9000) -> list[tuple[int, str]]:
    """Extract highest-signal pages from a local datasheet PDF or text/markdown file."""
    suffix = file_path.suffix.lower()
    if suffix in {".txt", ".md"}:
        text = file_path.read_text(encoding="utf-8", errors="replace").strip()
        return [(1, text[:max_chars])] if text else []

    if suffix == ".pdf":
        from pypdf import PdfReader
        from pypdf.errors import DependencyError

        try:
            reader = PdfReader(str(file_path))
            if reader.is_encrypted:
                reader.decrypt("")
            scored_pages: list[tuple[int, int, str]] = []
            for idx, page in enumerate(reader.pages, start=1):
                raw_text = (page.extract_text() or "").strip()
                if not raw_text:
                    continue
                low = raw_text.lower()
                score = sum(weight for kw, weight in _SPEC_KEYWORDS if kw in low)
                if idx == 1:
                    score += 100  # Always retain page 1 overview/features
                scored_pages.append((score, idx, raw_text))
        except DependencyError as exc:
            raise RuntimeError(
                f"无法读取加密 PDF 数据手册 ({file_path.name}): {exc}。"
                "请安装 `pypdf[crypto]`（cryptography>=3.1）。"
            ) from exc

        if not scored_pages:
            return []

        # Pick top-scoring pages within max_chars budget, then order by page number
        scored_pages.sort(key=lambda item: (-item[0], item[1]))
        chosen: list[tuple[int, str]] = []
        budget = max_chars
        for _score, page_num, text in scored_pages:
            if budget <= 200:
                break
            chunk = text[:budget]
            chosen.append((page_num, chunk))
            budget -= len(chunk) + 24
            if len(chosen) >= 5:
                break
        chosen.sort(key=lambda item: item[0])
        return chosen

    raise ValueError(f"Unsupported datasheet file format: {file_path.suffix}")


_SPEC_FIELD_TABLE: tuple[tuple[str, str, str, str], ...] = (
    ("vref_v", "数值或 null", "V", "反馈基准电压（VREF、VFB 或参考电压）的典型值"),
    ("vref_formula", "字符串", "-", "切片中给出的输出电压计算公式，逐字抄录"),
    ("vin_min_v", "数值或 null", "V", "推荐工作输入电压范围的下限"),
    ("vin_max_v", "数值或 null", "V", "推荐工作输入电压范围的上限"),
    ("dropout_v", "数值或 null", "V", "稳压器的最小压差"),
    ("output_voltage_v", "数值或 null", "V", "固定输出电压；输出可调时填 null"),
    ("io_5v_tolerant", "true、false 或 null", "-", "IO 引脚是否耐 5 V"),
    ("reset_pin", "字符串", "-", "复位引脚的名称"),
    ("reset_needs_external_pullup", "true、false 或 null", "-", "复位引脚是否需要外部上拉"),
    ("boot_pins", "字符串数组", "-", "启动模式选择引脚的名称"),
    ("special_pin_notes", "字符串数组", "-", "切片中提到的关键外围电路或引脚约束"),
    ("evidence", "对象数组", "-", "引文列表，每一项包含下面四个字段"),
    ("evidence[].field", "字符串", "-", "这条引文支撑的字段名；支撑多个字段时用逗号分隔"),
    ("evidence[].page", "整数或 null", "-", "这段引文所在切片的页码，即页首标记中的 N"),
    ("evidence[].quote", "字符串", "-", "从切片逐字复制的原文，不要改写、补全或拼接不相邻的文字"),
    ("evidence[].source", "字符串", "-", "留空，由程序填写"),
)


def build_datasheet_learn_messages(
    comp: ComponentIR,
    file_path: Path,
    excerpts: list[tuple[int, str]],
) -> list[dict[str, str]]:
    """Construct strict evidence-grounded prompt for extracting a ChipSpecCard from datasheet text.

    The JSON template shows the field names with null, [] and "" in place of values: an example
    number would tell the model what to answer without reading the datasheet. What each field
    means is stated in a table instead, and the only numbers in the prompt come from the excerpt.
    """
    joined = "\n\n".join(f"--- [Page {pnum}] ---\n{txt}" for pnum, txt in excerpts)
    field_table = "\n".join(f"| `{name}` | {kind} | {unit} | {meaning} |" for name, kind, unit, meaning in _SPEC_FIELD_TABLE)
    sys_msg = (
        "你是一位严谨的资深硬件数据手册解析专家。"
        "你只能从下方提供的芯片数据手册原文切片中提取电气规格参数，严禁凭记忆、常识或其他型号的资料猜测或编造数值。"
        "每个提取出的关键参数都必须在 evidence 列表中附上原文逐字摘录（quote）与页码（page），"
        "并且数值要能在引文中找到相同的数。"
        "切片中没有依据的字段填 null，列表填 []，字符串填空字符串。"
    )
    user_msg = f"""[STAGE_DATASHEET_LEARN]
目标器件：{comp.designator} | MPN={comp.mpn or comp.name} | LCSC={comp.lcsc_id or 'N/A'}
数据手册文件：{file_path.name}

数据手册原文切片（每页以 "--- [Page N] ---" 开头，N 是页码）：
\"\"\"
{joined}
\"\"\"

请只依据上方切片填写下面的 JSON 对象。切片中没有依据的字段填 null，列表填 []，字符串填 ""。
示例里的 null、[] 和 "" 都是占位符，需要你按切片内容填写。

字段说明：
| 字段 | 类型 | 单位 | 含义 |
| :--- | :--- | :--- | :--- |
{field_table}

JSON 结构：
{{
  "vref_v": null,
  "vref_formula": "",
  "vin_min_v": null,
  "vin_max_v": null,
  "dropout_v": null,
  "output_voltage_v": null,
  "io_5v_tolerant": null,
  "reset_pin": "",
  "reset_needs_external_pullup": null,
  "boot_pins": [],
  "special_pin_notes": [],
  "evidence": [
    {{"field": "", "page": null, "quote": "", "source": ""}}
  ]
}}

要求：
- 每个填了数值的字段，至少要有一条引文包含相同的数值。
- 只输出一个 JSON 对象，不要输出解释文字。
"""
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg},
    ]


def validate_learned_spec(out: DatasheetLearnOutput, source_tag: str) -> list[str]:
    """Perform physical sanity & non-empty provenance checks on LLM-extracted chip specs."""
    errors: list[str] = []
    if out.vref_v is not None and not (0.2 <= out.vref_v <= 5.0):
        errors.append(f"vref_v={out.vref_v} 超出合理物理范围 [0.2V, 5.0V]")
    if out.dropout_v is not None and not (0.0 <= out.dropout_v <= 5.0):
        errors.append(f"dropout_v={out.dropout_v} 超出合理物理范围 [0V, 5.0V]")
    if out.vin_min_v is not None and out.vin_max_v is not None and out.vin_min_v >= out.vin_max_v:
        errors.append(f"供电范围异常: vin_min_v={out.vin_min_v} >= vin_max_v={out.vin_max_v}")

    has_extracted_param = any(
        x is not None for x in (out.vref_v, out.dropout_v, out.vin_min_v, out.vin_max_v, out.io_5v_tolerant)
    ) or bool(out.boot_pins)
    valid_quotes = [e for e in out.evidence if e.quote.strip()]
    if has_extracted_param and not valid_quotes:
        errors.append("抽取了芯片参数但未提供原文引证（evidence.quote 为空），拒绝采信。")
    for ev in out.evidence:
        if not ev.source:
            ev.source = source_tag
    return errors


# ------------------------------------------------------------------
# Evidence verification: every quote must come from the excerpt, every number from a quote
# ------------------------------------------------------------------


def normalize_datasheet_text(text: str) -> str:
    """Fold datasheet text for comparison: one Unicode form, lower case, letters and digits only.

    Spaces, line breaks, hyphens and punctuation are dropped, so a quote copied across a PDF
    line or table break still equals the page text. Digits, the decimal point inside a number
    and unit letters are kept, which keeps `12.21` and `1.221` apart.
    """
    normalized, _ = _normalize_with_offsets(text)
    return normalized


def _normalize_with_offsets(text: str) -> tuple[str, list[int]]:
    """Return `(normalized_text, folded_char_offsets)` mapping each normalized char back to NFKC-folded text."""
    folded = unicodedata.normalize("NFKC", text).lower()
    kept: list[str] = []
    offsets: list[int] = []
    for index, ch in enumerate(folded):
        if ch.isalnum():
            kept.append(ch)
            offsets.append(index)
        elif ch == "." and kept and kept[-1].isdigit() and index + 1 < len(folded) and folded[index + 1].isdigit():
            kept.append(ch)
            offsets.append(index)
    return "".join(kept), offsets


# Standalone numbers in raw/folded text (keeps decimal points & respects word/digit boundaries).
_STANDALONE_NUMBER_RE = re.compile(r"(?<![A-Za-z\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![\d.])")


def _extract_standalone_numbers(text: str) -> set[Decimal]:
    """Extract exact standalone numeric values from raw/folded text without merging across whitespace."""
    folded = unicodedata.normalize("NFKC", text)
    out: set[Decimal] = set()
    for match in _STANDALONE_NUMBER_RE.finditer(folded):
        out.add(Decimal(match.group(1).replace(",", "")))
    return out


def _matches_fuzzily(quote_raw: str, quote_norm: str, page_norm: str, page_folded: str, page_offsets: list[int]) -> bool:
    """True when `quote_norm` matches a window of `page_norm` and every number in `quote_raw` appears in that window.

    Text that is 85% alike may still be an altered quote: one changed digit costs one character.
    Checking exact standalone numbers against the matched raw slice (rather than stripping decimal
    points across the whole page) prevents a fabricated `0.8 V` from matching a page year `2008`.
    """
    quote_numbers = _extract_standalone_numbers(quote_raw)
    length, page_length = len(quote_norm), len(page_norm)
    if not length or not page_length:
        return False

    def _window_numbers_ok(start: int, end: int) -> bool:
        if not quote_numbers:
            return True
        raw_lo = page_offsets[start]
        raw_hi = page_offsets[end - 1] + 1
        # Expand to token boundaries so a number sitting right on the window edge is not clipped.
        while raw_lo > 0 and (page_folded[raw_lo - 1].isalnum() or page_folded[raw_lo - 1] in ".,"):
            raw_lo -= 1
        while raw_hi < len(page_folded) and (page_folded[raw_hi].isalnum() or page_folded[raw_hi] in ".,"):
            raw_hi += 1
        window_nums = _extract_standalone_numbers(page_folded[raw_lo:raw_hi])
        return quote_numbers.issubset(window_nums)

    if length >= page_length:
        ratio = SequenceMatcher(None, quote_norm, page_norm, autojunk=False).ratio()
        return ratio >= FUZZY_MATCH_THRESHOLD and _window_numbers_ok(0, page_length)

    needed = Counter(quote_norm)
    window = Counter(page_norm[:length])
    common = sum(min(count, window[ch]) for ch, count in needed.items())
    for start in range(page_length - length + 1):
        if common + 1e-9 >= FUZZY_MATCH_THRESHOLD * length:
            ratio = SequenceMatcher(None, quote_norm, page_norm[start : start + length], autojunk=False).ratio()
            if ratio >= FUZZY_MATCH_THRESHOLD and _window_numbers_ok(start, start + length):
                return True
        if start + length < page_length:
            leaving, entering = page_norm[start], page_norm[start + length]
            if leaving in needed:
                if window[leaving] <= needed[leaving]:
                    common -= 1
                window[leaving] -= 1
            if entering in needed:
                if window[entering] < needed[entering]:
                    common += 1
                window[entering] += 1
    return False


# A quantity: digits (with optional thousands separators and decimals), then an optional unit token.
# A number glued to a preceding letter or digit is part of a code (TPS54332, C41312), not a quantity.
_QUANTITY_RE = re.compile(
    r"(?<![A-Za-z\d])(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?P<gap>[-\s]*)(?P<unit>[%°A-Za-zμµΩ]+)?"
)
# `V`, `volts`, `VDC`, `mV`, `millivolt`, `µV`, `kV` ...
_VOLT_UNIT_RE = re.compile(r"^(?P<prefix>milli|m|micro|u|μ|µ|kilo|k)?v(?:olts?)?(?:dc|ac|pp|rms)?$")
# Explicit non-voltage physical units (so `1.5 A`, `1000 kHz`, `1.5 %`, `8-Pin` are excluded,
# while ordinary prose connectors like `3.5 to 28 V` or `0.800 typical` do NOT discard the bare number).
_NON_VOLT_UNIT_RE = re.compile(
    r"^(?:%|°c?|degc|c|k|"
    r"(?:g|m|k)?hz|"
    r"(?:m|k|g|meg)?(?:ohm|ohms|ω)|"
    r"(?:p|n|u|μ|µ|m|k)?(?:a|amps?|w|watts?|f|h|s|sec)|"
    r"db|ppm|mil|mm|cm|um|μm|µm|in|inch|pins?|bits?|bytes?|lsb|rpm|"
    r"(?:k|m|g)?(?:sps|bps))$",
    re.IGNORECASE,
)
_VOLT_PREFIX_SCALE: dict[str, Decimal] = {
    "m": Decimal("0.001"),
    "milli": Decimal("0.001"),
    "u": Decimal("0.000001"),
    "micro": Decimal("0.000001"),
    "μ": Decimal("0.000001"),
    "µ": Decimal("0.000001"),
    "k": Decimal(1000),
    "kilo": Decimal(1000),
}


def _numbers_in_volts(text: str) -> set[Decimal]:
    """Every number that `text` states in volts (or as a unitless value alongside prose), converted to volts.

    `0.8`, `0.800`, `0.8 V`, `800 mV`, `1,200 mV`, `3.5 to 28 V` and `0.800 typical` are all recognized.
    Numbers explicitly tagged with a non-voltage unit (`1000 kHz`, `47 kOhm`, `1.5 A`, `125 C`, `8-Pin`)
    are skipped.
    """
    values: set[Decimal] = set()
    for match in _QUANTITY_RE.finditer(unicodedata.normalize("NFKC", text)):
        unit = match.group("unit")
        gap = match.group("gap") or ""
        scale = Decimal(1)
        if unit is not None:
            unit_low = unit.lower()
            volt = _VOLT_UNIT_RE.match(unit_low)
            if volt is not None:
                scale = _VOLT_PREFIX_SCALE.get(volt.group("prefix") or "", Decimal(1))
            elif gap == "" or _NON_VOLT_UNIT_RE.match(unit_low):
                continue
        values.add(Decimal(match.group("num").replace(",", "")) * scale)
    return values


@dataclass(frozen=True)
class QuoteLocation:
    """Where a quote was found in the excerpts and how closely it matches."""

    page: int
    match: Literal["exact", "fuzzy", "page_fixed"]


def _normalized_pages(excerpts: Sequence[tuple[int, str]]) -> list[tuple[int, str, str, list[int]]]:
    """`(page number, normalized text, NFKC-folded raw text, char offsets)` per excerpt page."""
    pages: list[tuple[int, str, str, list[int]]] = []
    for number, text in excerpts:
        folded = unicodedata.normalize("NFKC", text).lower()
        normalized, offsets = _normalize_with_offsets(text)
        pages.append((number, normalized, folded, offsets))
    return pages


def _locate_quote(
    quote_raw: str,
    quote_norm: str,
    pages: Sequence[tuple[int, str, str, list[int]]],
    stated_page: int | None,
) -> QuoteLocation | None:
    """Find a normalized quote among normalized pages: its own page first, then the others."""
    same_page = [page for page in pages if page[0] == stated_page]
    other_pages = [page for page in pages if page[0] != stated_page]

    for _, text, _, _ in same_page:
        if quote_norm in text:
            assert stated_page is not None
            return QuoteLocation(stated_page, "exact")
    for _, text, folded, offsets in same_page:
        if _matches_fuzzily(quote_raw, quote_norm, text, folded, offsets):
            assert stated_page is not None
            return QuoteLocation(stated_page, "fuzzy")
    # Not on the page the model named: look everywhere else before calling the quote fabricated.
    for number, text, _, _ in other_pages:
        if quote_norm in text:
            return QuoteLocation(number, "page_fixed")
    for number, text, folded, offsets in other_pages:
        if _matches_fuzzily(quote_raw, quote_norm, text, folded, offsets):
            return QuoteLocation(number, "page_fixed")
    return None


def locate_quote(
    quote: str,
    excerpts: Sequence[tuple[int, str]],
    *,
    stated_page: int | None = None,
) -> QuoteLocation | None:
    """Find a quoted line in datasheet excerpts; None when it is in none of them.

    `exact` and `fuzzy` mean the quote is on `stated_page`. `page_fixed` means it was found
    elsewhere (or the page was not given) and `QuoteLocation.page` is the page it is really on.
    """
    folded = normalize_datasheet_text(quote)
    if not folded:
        return None
    return _locate_quote(quote, folded, _normalized_pages(excerpts), stated_page)


def verify_evidence(evidence: list[SpecEvidence], excerpts: Sequence[tuple[int, str]]) -> list[str]:
    """Check every quoted line against the excerpts; return one problem per quote that is not there.

    Each entry is updated in place: `page` becomes the page the quote was found on, `verified`
    says whether it was found at all and `match` how closely. Empty quotes are left alone
    (they are dropped when the card is built).
    """
    pages = _normalized_pages(excerpts)
    problems: list[str] = []
    for index, ev in enumerate(evidence, start=1):
        quote = ev.quote.strip()
        folded = normalize_datasheet_text(quote) if quote else ""
        location = _locate_quote(quote, folded, pages, ev.page) if folded else None
        if location is None:
            ev.verified = False
            ev.match = None
            problems.append(
                f"第 {index} 条引文在数据手册切片中找不到（所填页码 {ev.page}）: “{quote[:120]}”。"
                "引文必须从切片逐字复制，切片中没有的内容请删除。"
            )
            continue
        ev.page, ev.verified, ev.match = location.page, True, location.match
    return problems


def _declared_fields(ev: SpecEvidence) -> set[str]:
    raw = (ev.field or "").strip()
    if not raw:
        return set()
    return {tok.strip() for tok in re.split(r"[,，;/\s]+", raw) if tok.strip()}


def bind_values_to_quotes(out: DatasheetLearnOutput, evidence: Sequence[SpecEvidence]) -> list[str]:
    """Keep a numeric field only when one of the verified quotes contains the same number.

    Numbers are compared as written in the datasheet, so `0.8`, `0.800` and `800 mV` are equal.
    When a quote explicitly declares `field` (e.g. `vin_min_v`), it only supports those declared
    fields rather than cross-supporting an unrelated hallucinated field. A value found in no
    eligible quote is cleared and reported.
    """
    quote_values = [_numbers_in_volts(ev.quote) for ev in evidence]
    quote_fields = [_declared_fields(ev) for ev in evidence]
    notes: list[str] = []
    supported: dict[int, list[str]] = defaultdict(list)
    for name in _NUMERIC_SPEC_FIELDS:
        value = getattr(out, name)
        if value is None:
            continue
        wanted = Decimal(str(value))
        hits = [
            index
            for index, values in enumerate(quote_values)
            if wanted in values and (not quote_fields[index] or name in quote_fields[index])
        ]
        if not hits:
            setattr(out, name, None)
            notes.append(
                f"{name}={value} 在已验证的引文中找不到相同数值，已置空。"
                "请补充包含该数值的原文引文，或把该字段填 null。"
            )
            continue
        for index in hits:
            supported[index].append(name)
    for index, ev in enumerate(evidence):
        if not (ev.field or "").strip() and supported[index]:
            ev.field = ",".join(supported[index])
    return notes


def _has_any_extracted_spec(out: DatasheetLearnOutput) -> bool:
    return (
        any(getattr(out, name) is not None for name in _NUMERIC_SPEC_FIELDS)
        or out.io_5v_tolerant is not None
        or out.reset_needs_external_pullup is not None
        or bool((out.reset_pin or "").strip())
        or bool((out.vref_formula or "").strip())
        or bool(out.boot_pins)
        or bool(out.special_pin_notes)
    )


def _check_learned_output(
    out: DatasheetLearnOutput,
    excerpts: list[tuple[int, str]],
    source_tag: str,
) -> tuple[list[str], list[str]]:
    """Run every check on one model answer: `(reasons the card is rejected, values cleared and why)`."""
    rejections = validate_learned_spec(out, source_tag)
    rejections += verify_evidence(out.evidence, excerpts)
    verified = [ev for ev in out.evidence if ev.verified]
    claimed = [name for name in _NUMERIC_SPEC_FIELDS if getattr(out, name) is not None]
    notes = bind_values_to_quotes(out, verified)
    if claimed and not any(getattr(out, name) is not None for name in _NUMERIC_SPEC_FIELDS):
        rejections.append(
            f"抽取出的数值（{', '.join(claimed)}）没有一个能在已验证的引文中找到相同数值，没有可采信的参数。"
        )
    if not rejections and not _has_any_extracted_spec(out):
        notes.append(
            "首轮未从数据手册切片中提取到任何电气规格参数（全部字段为空）。"
            "请再次核对切片文本与电气参数表中的 VREF/VFB、VIN、VDO、输出电压等字段，并附上逐字原文引证；"
            "若切片中确实无相关依据，再保持 null。"
        )
    return rejections, notes


def build_datasheet_recheck_message(problems: Sequence[str]) -> str:
    """Second-round request that lists what failed verification and asks for a corrected JSON object."""
    listed = "\n".join(f"{index}. {problem}" for index, problem in enumerate(problems, start=1))
    return (
        "[STAGE_DATASHEET_LEARN_RECHECK]\n"
        "你上一轮给出的 JSON 未通过引证校验，问题清单如下：\n"
        f"{listed}\n"
        "请修正后重新输出完整的 JSON 对象，要求：\n"
        "- quote 必须从上方数据手册切片中逐字复制，不要改写、补全或拼接不相邻的文字；page 填写这段文字所在切片的页码。\n"
        "- 每个数值字段都必须有一条包含相同数值的引文支撑；切片中没有依据的字段填 null。\n"
        "- 切片中不存在的引文必须删除。\n"
        "只输出 JSON 对象，不要输出其他文字。"
    )


def learn_chip_spec_card(
    comp: ComponentIR,
    datasheet_path: Path,
    llm_client: LlmClient,
    *,
    cache_dir: Path | None = None,
) -> tuple[ChipSpecCard, LlmResponse]:
    """Read local datasheet excerpts, extract a quoted ChipSpecCard via LLM, verify it against the excerpts, and cache.

    A quote that is not in the excerpts rejects the whole card. A number that is in none of
    the verified quotes is dropped from the card and the reason is kept in `verification_notes`.
    When anything fails the model is told what went wrong and asked once more; the card is
    rejected only if the second answer fails as well.
    """
    excerpts = extract_datasheet_excerpts(datasheet_path)
    if not excerpts:
        raise ValueError(f"未能从数据手册 {datasheet_path} 提取出有效文本。")

    source_tag = "datasheet_pdf" if datasheet_path.suffix.lower() == ".pdf" else "datasheet_text"
    convo = build_datasheet_learn_messages(comp, datasheet_path, excerpts)
    extracted, resp = llm_client.complete_structured(convo, DatasheetLearnOutput, max_retries=2)
    rejections, notes = _check_learned_output(extracted, excerpts, source_tag)
    prompt_tokens, completion_tokens, latency_ms = resp.prompt_tokens, resp.completion_tokens, resp.latency_ms

    if rejections or notes:
        # One correction round: the model is told exactly what failed and asked again.
        convo.append({"role": "assistant", "content": resp.text})
        convo.append({"role": "user", "content": build_datasheet_recheck_message([*rejections, *notes])})
        retried: tuple[DatasheetLearnOutput, LlmResponse] | None
        try:
            retried = llm_client.complete_structured(convo, DatasheetLearnOutput, max_retries=2)
        except ProviderError:
            if rejections:
                raise
            retried = None
        if retried is not None:
            retry_out, retry_resp = retried
            retry_rejections, retry_notes = _check_learned_output(retry_out, excerpts, source_tag)
            prompt_tokens += retry_resp.prompt_tokens
            completion_tokens += retry_resp.completion_tokens
            latency_ms += retry_resp.latency_ms
            if not retry_rejections:
                extracted, resp, rejections, notes = retry_out, retry_resp, [], retry_notes
            elif not rejections:
                # The correction made things worse: keep the first answer, which was acceptable.
                notes = [*notes, "重问后的结果未通过校验，已采用首轮结果: " + "；".join(retry_rejections)]

    if rejections:
        raise ValueError(f"数据手册抽取结果未通过物理/引证校验: {'; '.join(rejections)}")

    card = ChipSpecCard(
        mpn=comp.mpn or comp.name or comp.designator,
        lcsc_id=comp.lcsc_id,
        vref_v=extracted.vref_v,
        vref_formula=extracted.vref_formula,
        vin_min_v=extracted.vin_min_v,
        vin_max_v=extracted.vin_max_v,
        dropout_v=extracted.dropout_v,
        output_voltage_v=extracted.output_voltage_v,
        io_5v_tolerant=extracted.io_5v_tolerant,
        reset_pin=extracted.reset_pin,
        reset_needs_external_pullup=extracted.reset_needs_external_pullup,
        boot_pins=extracted.boot_pins,
        special_pin_notes=extracted.special_pin_notes,
        evidence=[
            SpecEvidence(
                source=source_tag,
                page=ev.page,
                quote=ev.quote,
                field=ev.field or None,
                verified=True,
                match=ev.match,
            )
            for ev in extracted.evidence
            if ev.verified
        ],
        verification_notes=notes,
    )

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{sanitize_chip_key(comp.lcsc_id or comp.mpn or comp.name)}.json"
        (cache_dir / fname).write_text(card.model_dump_json(indent=2), encoding="utf-8")

    usage = LlmResponse(
        text=resp.text,
        model_reported=resp.model_reported,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
    )
    return card, usage


def build_datasheet_application_messages(
    *,
    mpn: str,
    lcsc_id: str,
    file_path: Path,
    excerpts: list[tuple[int, str]],
    symbol_pin_names: Sequence[str] | None = None,
) -> list[dict[str, str]]:
    """Construct evidence-grounded prompt for extracting ChipApplicationCard pin roles & electrical specs."""
    joined = "\n\n".join(f"--- [Page {pnum}] ---\n{txt}" for pnum, txt in excerpts)
    field_table = "\n".join(f"| `{name}` | {kind} | {unit} | {meaning} |" for name, kind, unit, meaning in _SPEC_FIELD_TABLE)
    pin_hint_block = ""
    if symbol_pin_names:
        unique_pins = ", ".join(dict.fromkeys(str(p).strip() for p in symbol_pin_names if str(p).strip()))
        pin_hint_block = (
            f"\n立创 EDA 符号实测引脚名称列表（pin_roles[].pin_name 必须优先使用下列精确引脚名）：\n"
            f"[{unique_pins}]\n"
        )
    sys_msg = (
        "你是一位严谨的资深硬件原理图应用工程师。"
        "你只能依据下方芯片数据手册原文切片提取电气规格和典型应用引脚职责，严禁凭记忆猜参数或编造引脚。"
        "每个数值参数都必须在 evidence 列表中给出逐字原文摘录（quote）与页码（page）。"
    )
    user_msg = f"""[STAGE_DATASHEET_APP_LEARN]
目标器件：MPN={mpn or 'N/A'} | LCSC={lcsc_id or 'N/A'}
数据手册文件：{file_path.name}
{pin_hint_block}
数据手册原文切片（每页以 "--- [Page N] ---" 开头，N 是页码）：
\"\"\"
{joined}
\"\"\"

请输出一个 JSON 对象，包含电气参数字段及 `pin_roles`、`typical_passives`：
| 字段 | 类型 | 单位 | 含义 |
| :--- | :--- | :--- | :--- |
{field_table}
| `pin_roles` | 对象数组 | - | 每个关键引脚的角色：`pin_name`, `role`, `recommended_connection`, `passive_value`, `note` |
| `typical_passives` | 字符串数组 | - | 典型应用电路中推荐的外围阻容电感摘要 |

`role` 允许取值：power_in, power_out, ground, enable, reset, feedback, switch, bootstrap, i2c_scl, i2c_sda, spi_sck, spi_mosi, spi_miso, spi_cs, uart_tx, uart_rx, usb_dp, usb_dm, clock, analog, gpio, nc, other。

只输出一个 JSON 对象，不要输出解释文字。
"""
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg},
    ]


def learn_chip_application_card(
    *,
    mpn: str,
    lcsc_id: str,
    datasheet_path: Path,
    llm_client: LlmClient,
    symbol_pin_names: Sequence[str] | None = None,
    cache_dir: Path | None = None,
) -> tuple[ChipApplicationCard, LlmResponse]:
    """Learn a synthesis-ready ChipApplicationCard grounded in datasheet quotes & symbol pins."""
    excerpts = extract_datasheet_excerpts(datasheet_path, max_chars=11000)
    if not excerpts:
        raise ValueError(f"未能从数据手册 {datasheet_path} 提取出有效文本。")

    source_tag = "datasheet_pdf" if datasheet_path.suffix.lower() == ".pdf" else "datasheet_text"
    convo = build_datasheet_application_messages(
        mpn=mpn,
        lcsc_id=lcsc_id,
        file_path=datasheet_path,
        excerpts=excerpts,
        symbol_pin_names=symbol_pin_names,
    )
    extracted, resp = llm_client.complete_structured(convo, DatasheetApplicationLearnOutput, max_retries=2)
    rejections, notes = _check_learned_output(extracted, excerpts, source_tag)
    prompt_tokens, completion_tokens, latency_ms = resp.prompt_tokens, resp.completion_tokens, resp.latency_ms

    if rejections or notes:
        convo.append({"role": "assistant", "content": resp.text})
        convo.append({"role": "user", "content": build_datasheet_recheck_message([*rejections, *notes])})
        retried: tuple[DatasheetApplicationLearnOutput, LlmResponse] | None
        try:
            retried = llm_client.complete_structured(convo, DatasheetApplicationLearnOutput, max_retries=2)
        except ProviderError:
            if rejections:
                raise
            retried = None
        if retried is not None:
            retry_out, retry_resp = retried
            retry_rejections, retry_notes = _check_learned_output(retry_out, excerpts, source_tag)
            prompt_tokens += retry_resp.prompt_tokens
            completion_tokens += retry_resp.completion_tokens
            latency_ms += retry_resp.latency_ms
            if not retry_rejections:
                extracted, resp, rejections, notes = retry_out, retry_resp, [], retry_notes
            elif not rejections:
                notes = [*notes, "重问后的结果未通过校验，已采用首轮结果: " + "；".join(retry_rejections)]

    if rejections:
        raise ValueError(f"数据手册应用卡抽取未通过物理/引证校验: {'; '.join(rejections)}")

    spec_card = ChipSpecCard(
        mpn=mpn or lcsc_id or "UNKNOWN",
        lcsc_id=lcsc_id,
        vref_v=extracted.vref_v,
        vref_formula=extracted.vref_formula,
        vin_min_v=extracted.vin_min_v,
        vin_max_v=extracted.vin_max_v,
        dropout_v=extracted.dropout_v,
        output_voltage_v=extracted.output_voltage_v,
        io_5v_tolerant=extracted.io_5v_tolerant,
        reset_pin=extracted.reset_pin,
        reset_needs_external_pullup=extracted.reset_needs_external_pullup,
        boot_pins=extracted.boot_pins,
        special_pin_notes=extracted.special_pin_notes,
        evidence=[
            SpecEvidence(
                source=source_tag,
                page=ev.page,
                quote=ev.quote,
                field=ev.field or None,
                verified=True,
                match=ev.match,
            )
            for ev in extracted.evidence
            if ev.verified
        ],
        verification_notes=notes,
    )

    # Cross-check extracted pin roles against actual JLCEDA symbol pins (fail-closed binding audit)
    sym_norm_map = {
        _normalize_token(p): str(p).strip()
        for p in (symbol_pin_names or [])
        if str(p).strip()
    }
    bound: list[str] = []
    unbound: list[str] = []
    for pr in extracted.pin_roles:
        pnorm = _normalize_token(pr.pin_name)
        if not sym_norm_map:
            bound.append(pr.pin_name)
        elif pnorm in sym_norm_map:
            bound.append(sym_norm_map[pnorm])
        else:
            unbound.append(pr.pin_name)

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{sanitize_chip_key(lcsc_id or mpn)}.json"
        (cache_dir / fname).write_text(spec_card.model_dump_json(indent=2), encoding="utf-8")

    app_card = ChipApplicationCard(
        spec=spec_card,
        pin_roles=extracted.pin_roles,
        typical_passives=extracted.typical_passives,
        symbol_bound_pins=bound,
        symbol_unbound_pins=unbound,
    )
    usage = LlmResponse(
        text=resp.text,
        model_reported=resp.model_reported,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
    )
    return app_card, usage
