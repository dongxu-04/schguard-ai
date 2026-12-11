"""L3 On-demand Datasheet PDF/Text reader & LLM-grounded ChipSpecCard learner."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal, Sequence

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

        reader = PdfReader(str(file_path))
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
    folded = unicodedata.normalize("NFKC", text).lower()
    kept: list[str] = []
    for index, ch in enumerate(folded):
        if ch.isalnum():
            kept.append(ch)
        elif ch == "." and kept and kept[-1].isdigit() and index + 1 < len(folded) and folded[index + 1].isdigit():
            kept.append(ch)
    return "".join(kept)


# Numbers as they appear in normalized text, e.g. `0.800` or `28`.
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)*")


def _matches_fuzzily(quote: str, page: str, page_digits: str) -> bool:
    """True when `quote` is close enough to a window of `page` and states no number the page lacks.

    All three strings are normalized; `page_digits` is `page` without decimal points. Text that
    is 85% alike may still be an altered quote: one changed digit costs one character. A
    displaced table cell or a broken line never changes a number, so the numbers settle it.
    """
    if _best_window_ratio(quote, page, FUZZY_MATCH_THRESHOLD) < FUZZY_MATCH_THRESHOLD:
        return False
    return all(token.replace(".", "") in page_digits for token in _NUMBER_TOKEN_RE.findall(quote))


# A quantity: digits (with optional thousands separators and decimals), then an optional unit.
# A number glued to a preceding letter or digit is part of a code (TPS54332, C41312), not a quantity.
_QUANTITY_RE = re.compile(
    r"(?<![A-Za-z\d])(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?P<gap>[-\s]*)(?P<unit>[%°A-Za-zμµ]+)?"
)
# `V`, `volts`, `VDC`, `mV`, `millivolt`, `µV`, `kV` ... Anything else (kHz, kOhm, A, C) is not a voltage.
_VOLT_UNIT_RE = re.compile(r"^(?P<prefix>milli|m|micro|u|μ|µ|kilo|k)?v(?:olts?)?(?:dc|ac|pp|rms)?$")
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
    """Every number that `text` states in volts, converted to volts.

    `0.8`, `0.800`, `0.8 V`, `800 mV` and `1,200 mV` all come back as the same exact decimal.
    A number that belongs to another unit (`1000 kHz`, `47 kOhm`, `125 C`) is not a voltage and is skipped.
    """
    values: set[Decimal] = set()
    for match in _QUANTITY_RE.finditer(unicodedata.normalize("NFKC", text)):
        unit = match.group("unit")
        scale = Decimal(1)
        if unit is not None:
            volt = _VOLT_UNIT_RE.match(unit.lower())
            if volt is None:
                continue
            scale = _VOLT_PREFIX_SCALE.get(volt.group("prefix") or "", Decimal(1))
        values.add(Decimal(match.group("num").replace(",", "")) * scale)
    return values


def _best_window_ratio(quote: str, page: str, threshold: float) -> float:
    """Highest similarity of `quote` against any same-length window of `page` (both normalized).

    Both strings are already normalized. Only windows that could reach `threshold` are compared
    with SequenceMatcher: a window can never match more characters than it has in common with
    the quote, and that bound is maintained in constant time while the window slides.
    """
    length, page_length = len(quote), len(page)
    if not length or not page_length:
        return 0.0
    if length >= page_length:
        return SequenceMatcher(None, quote, page, autojunk=False).ratio()

    needed = Counter(quote)
    window = Counter(page[:length])
    common = sum(min(count, window[ch]) for ch, count in needed.items())
    best = 0.0
    for start in range(page_length - length + 1):
        if common + 1e-9 >= threshold * length:
            ratio = SequenceMatcher(None, quote, page[start : start + length], autojunk=False).ratio()
            best = max(best, ratio)
            if best >= threshold:
                return best
        if start + length < page_length:
            leaving, entering = page[start], page[start + length]
            if leaving in needed:
                if window[leaving] <= needed[leaving]:
                    common -= 1
                window[leaving] -= 1
            if entering in needed:
                if window[entering] < needed[entering]:
                    common += 1
                window[entering] += 1
    return best


@dataclass(frozen=True)
class QuoteLocation:
    """Where a quote was found in the excerpts and how closely it matches."""

    page: int
    match: Literal["exact", "fuzzy", "page_fixed"]


def _normalized_pages(excerpts: Sequence[tuple[int, str]]) -> list[tuple[int, str, str]]:
    """`(page number, normalized text, normalized text without decimal points)` per excerpt page."""
    pages: list[tuple[int, str, str]] = []
    for number, text in excerpts:
        normalized = normalize_datasheet_text(text)
        pages.append((number, normalized, normalized.replace(".", "")))
    return pages


def _locate_quote(
    quote: str,
    pages: Sequence[tuple[int, str, str]],
    stated_page: int | None,
) -> QuoteLocation | None:
    """Find a normalized quote among normalized pages: its own page first, then the others."""
    same_page = [page for page in pages if page[0] == stated_page]
    other_pages = [page for page in pages if page[0] != stated_page]

    for _, text, _ in same_page:
        if quote in text:
            return QuoteLocation(stated_page, "exact")
    for _, text, digits in same_page:
        if _matches_fuzzily(quote, text, digits):
            return QuoteLocation(stated_page, "fuzzy")
    # Not on the page the model named: look everywhere else before calling the quote fabricated.
    for number, text, _ in other_pages:
        if quote in text:
            return QuoteLocation(number, "page_fixed")
    for number, text, digits in other_pages:
        if _matches_fuzzily(quote, text, digits):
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
    return _locate_quote(folded, _normalized_pages(excerpts), stated_page)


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
        location = _locate_quote(folded, pages, ev.page) if folded else None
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


def bind_values_to_quotes(out: DatasheetLearnOutput, evidence: Sequence[SpecEvidence]) -> list[str]:
    """Keep a numeric field only when one of the verified quotes contains the same number.

    Numbers are compared as written in the datasheet, so `0.8`, `0.800` and `800 mV` are equal.
    A value found in no quote is cleared and reported. When the model did not say which field
    a quote supports, `field` is filled in from the values that quote contains.
    """
    quote_values = [_numbers_in_volts(ev.quote) for ev in evidence]
    notes: list[str] = []
    supported: dict[int, list[str]] = defaultdict(list)
    for name in _NUMERIC_SPEC_FIELDS:
        value = getattr(out, name)
        if value is None:
            continue
        wanted = Decimal(str(value))
        hits = [index for index, values in enumerate(quote_values) if wanted in values]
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
