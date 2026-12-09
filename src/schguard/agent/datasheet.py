"""L3 On-demand Datasheet PDF/Text reader & LLM-grounded ChipSpecCard learner."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from schguard.core.ir import ComponentIR
from schguard.core.knowledge import ChipSpecCard, SpecEvidence, sanitize_chip_key

from .providers import LlmClient, LlmResponse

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


def build_datasheet_learn_messages(
    comp: ComponentIR,
    file_path: Path,
    excerpts: list[tuple[int, str]],
) -> list[dict[str, str]]:
    """Construct strict evidence-grounded prompt for extracting a ChipSpecCard from datasheet text."""
    joined = "\n\n".join(f"--- [Page {pnum}] ---\n{txt}" for pnum, txt in excerpts)
    sys_msg = (
        "你是一位严谨的资深硬件数据手册解析专家。"
        "你只能从下方提供的芯片数据手册原文切片中提取电气规格参数，严禁凭记忆猜测或编造未在原文中出现的数值。"
        "每个提取出的关键参数必须在 evidence 列表中附上原文逐字摘录（quote）与页码（page）。"
        "原文未提及的字段必须填 null 或空数组 []。"
    )
    user_msg = f"""[STAGE_DATASHEET_LEARN]
目标器件：{comp.designator} | MPN={comp.mpn or comp.name} | LCSC={comp.lcsc_id or 'N/A'}
数据手册文件：{file_path.name}

数据手册关键页原文切片：
\"\"\"
{joined}
\"\"\"

请严格输出如下 JSON 对象（未在原文明确给出的字段填 null 或 []）：
{{
  "vref_v": 0.8,
  "vref_formula": "原文中的反馈输出电压公式（如 VOUT = VREF * (1 + R1/R2)），无则空字符串",
  "vin_min_v": 3.5,
  "vin_max_v": 28.0,
  "dropout_v": null,
  "output_voltage_v": null,
  "io_5v_tolerant": null,
  "reset_pin": "",
  "reset_needs_external_pullup": null,
  "boot_pins": [],
  "special_pin_notes": ["关键外围电路或引脚约束简述，无则 []"],
  "evidence": [
    {{"source": "datasheet_pdf", "page": 1, "quote": "从上方切片逐字复制的支撑证据原文"}}
  ]
}}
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


def learn_chip_spec_card(
    comp: ComponentIR,
    datasheet_path: Path,
    llm_client: LlmClient,
    *,
    cache_dir: Path | None = None,
) -> tuple[ChipSpecCard, LlmResponse]:
    """Read local datasheet excerpts, extract a quoted ChipSpecCard via LLM, validate, and cache."""
    excerpts = extract_datasheet_excerpts(datasheet_path)
    if not excerpts:
        raise ValueError(f"未能从数据手册 {datasheet_path} 提取出有效文本。")

    source_tag = "datasheet_pdf" if datasheet_path.suffix.lower() == ".pdf" else "datasheet_text"
    messages = build_datasheet_learn_messages(comp, datasheet_path, excerpts)
    extracted, resp = llm_client.complete_structured(messages, DatasheetLearnOutput, max_retries=2)

    errs = validate_learned_spec(extracted, source_tag)
    if errs:
        raise ValueError(f"数据手册抽取结果未通过物理/引证校验: {'; '.join(errs)}")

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
            SpecEvidence(source=ev.source or source_tag, page=ev.page, quote=ev.quote)
            for ev in extracted.evidence
            if ev.quote.strip()
        ],
    )

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{sanitize_chip_key(comp.lcsc_id or comp.mpn or comp.name)}.json"
        (cache_dir / fname).write_text(card.model_dump_json(indent=2), encoding="utf-8")

    return card, resp
