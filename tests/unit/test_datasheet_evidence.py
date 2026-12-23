"""Datasheet evidence verification: every quote must come from the excerpt, every number from a quote."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from schguard import cli
from schguard.agent import (
    LlmClient,
    LlmResponse,
    build_provider_config,
    learn_chip_spec_card,
    locate_quote,
    normalize_datasheet_text,
    verify_evidence,
)
from schguard.cli import app
from schguard.core import ComponentIR, SpecEvidence

# A synthetic two-page datasheet. Page 2 contains a word hyphenated across a line.
PAGE_ONE = (
    "TESTCHIP Step-Down Converter - Datasheet Excerpt\n"
    "3.5-V to 28-V Input, 3.5-A, 1-MHz Step-Down Eco-mode DC-DC Converter\n"
    "1. Features:\n"
    "- Wide Input Supply Voltage Range: 3.5 V to 28 V\n"
    "- Adjustable Output Voltage down to 0.8 V\n"
)
PAGE_TWO = (
    "2. Electrical Characteristics (VIN = 3.5 V to 28 V):\n"
    "- Operating Input Voltage Range (VIN): Min 3.5 V, Max 28.0 V\n"
    "- VSENSE Reference Voltage (VREF): Typ 0.800 V (Min 0.788 V, Max 0.812 V)\n"
    "- Switching Frequency: 1000 kHz typical\n"
    "3. Typical Application - Adjusting Output Voltage:\n"
    "The output voltage is set with a resistor divider from the output node to\n"
    "the VSENSE pin (Pin 5). Use 1% tolerance resist-\n"
    "ors for accuracy.\n"
    "Formula: VOUT = VREF * (1 + R_top / R_bot), where VREF = 0.800 V.\n"
)
VREF_LINE = "- VSENSE Reference Voltage (VREF): Typ 0.800 V (Min 0.788 V, Max 0.812 V)"
VIN_LINE = "- Operating Input Voltage Range (VIN): Min 3.5 V, Max 28.0 V"
# The same table row as a PDF text layer often emits it: the unit cell lands on its own line.
DISPLACED_UNIT_PAGE = (
    "2. Electrical Characteristics\n"
    "- VSENSE Reference Voltage (VREF): Typ 0.800 V\n"
    "  Unit V\n"
    "  (Min 0.788 V, Max 0.812 V)\n"
)
FABRICATED_LINE = "- VSENSE Reference Voltage (VREF): Typ 0.600 V"

_COMP = ComponentIR(unique_id="u1", designator="U1", name="TESTCHIP", mpn="TESTCHIP", lcsc_id="C000001")


def _datasheet(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "TESTCHIP_datasheet.txt"
    path.write_text(text, encoding="utf-8")
    return path


def _quote(text: str, page: int | None = 1) -> dict[str, Any]:
    return {"field": "", "source": "", "page": page, "quote": text}


def _reply(**overrides: Any) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "vref_v": None,
        "vref_formula": "",
        "vin_min_v": None,
        "vin_max_v": None,
        "dropout_v": None,
        "output_voltage_v": None,
        "io_5v_tolerant": None,
        "reset_pin": "",
        "reset_needs_external_pullup": None,
        "boot_pins": [],
        "special_pin_notes": [],
        "evidence": [],
    }
    reply.update(overrides)
    return reply


class _ScriptedLlm:
    """Stands in for the model: answers with the given objects in order, repeating the last one."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = list(replies)
        self.conversations: list[list[dict[str, str]]] = []
        self.closed = False

    def __enter__(self) -> _ScriptedLlm:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.closed = True

    def complete_structured(self, messages: list[dict[str, str]], schema_cls: Any, *, max_retries: int = 2) -> Any:
        self.conversations.append([dict(message) for message in messages])
        reply = self.replies[min(len(self.conversations), len(self.replies)) - 1]
        return (
            schema_cls.model_validate(reply),
            LlmResponse(
                text=json.dumps(reply, ensure_ascii=False),
                model_reported="scripted",
                prompt_tokens=100,
                completion_tokens=50,
                latency_ms=1,
            ),
        )


# ------------------------------------------------------------------
# Quotes
# ------------------------------------------------------------------


def test_quote_found_verbatim_is_marked_exact_with_its_page() -> None:
    evidence = [SpecEvidence(source="datasheet_text", page=2, quote=VREF_LINE)]
    assert verify_evidence(evidence, [(1, PAGE_ONE), (2, PAGE_TWO)]) == []
    assert (evidence[0].page, evidence[0].verified, evidence[0].match) == (2, True, "exact")


def test_quote_copied_across_a_line_break_is_still_exact() -> None:
    # The page reads "resist-" + newline + "ors"; the quote joins the word.
    quote = "Use 1% tolerance resistors for accuracy."
    location = locate_quote(quote, [(2, PAGE_TWO)], stated_page=2)
    assert location is not None and location.match == "exact"


@pytest.mark.parametrize("stated_page", [1, 9, None])
def test_wrong_or_missing_page_is_corrected_instead_of_rejected(stated_page: int | None) -> None:
    evidence = [SpecEvidence(source="datasheet_text", page=stated_page, quote=VREF_LINE)]
    assert verify_evidence(evidence, [(1, PAGE_ONE), (2, PAGE_TWO)]) == []
    assert (evidence[0].page, evidence[0].verified, evidence[0].match) == (2, True, "page_fixed")


def test_quote_that_is_not_verbatim_because_of_a_displaced_table_cell_passes_as_fuzzy() -> None:
    location = locate_quote(VREF_LINE, [(2, DISPLACED_UNIT_PAGE)], stated_page=2)
    assert location is not None and location.match == "fuzzy"


def test_quote_with_a_number_the_page_never_states_is_not_found() -> None:
    # The same row with one digit changed (0.800 -> 0.600) is 85% alike in text, so similarity
    # alone would accept it. The number settles it: 0.600 V is not in the excerpt.
    assert locate_quote(FABRICATED_LINE, [(2, PAGE_TWO)], stated_page=2) is None


def test_fuzzy_match_cannot_borrow_digits_from_a_year_or_package_code() -> None:
    # Even when the page contains "2008" (digits "08"), a fabricated "0.8 V" against "0.765 V" must fail.
    page = "Copyright 2008 Texas Instruments. Adjustable Output Voltage down to 0.765 V. Output current 3.5 A."
    assert locate_quote("Adjustable Output Voltage down to 0.8 V", [(1, page)], stated_page=1) is None


def test_prose_connectors_do_not_drop_unitless_voltages_and_field_tags_scope_binding(tmp_path: Path) -> None:
    # Common datasheet idioms where the unit sits at the end ("3.5 to 28 V") or before prose ("0.800 typical").
    excerpt = (
        "1. Electrical Characteristics\n"
        "- Wide input voltage range: 3.5 to 28 V\n"
        "- Feedback reference voltage VREF: 0.800 typical\n"
    )
    llm = _ScriptedLlm(
        _reply(
            vref_v=0.8,
            vin_min_v=3.5,
            vin_max_v=28.0,
            evidence=[
                {"field": "vin_min_v,vin_max_v", "source": "", "page": 1, "quote": "- Wide input voltage range: 3.5 to 28 V"},
                {"field": "vref_v", "source": "", "page": 1, "quote": "- Feedback reference voltage VREF: 0.800 typical"},
            ],
        )
    )
    card, _ = learn_chip_spec_card(_COMP, _datasheet(tmp_path, excerpt), llm)
    assert (card.vref_v, card.vin_min_v, card.vin_max_v) == (0.8, 3.5, 28.0)
    assert card.verification_notes == []
    assert len(llm.conversations) == 1

    # A quote explicitly tagged for vin_min_v/vin_max_v must not cross-support a hallucinated vref_v=3.5.
    llm_cross = _ScriptedLlm(
        _reply(
            vref_v=3.5,
            vin_min_v=3.5,
            vin_max_v=28.0,
            evidence=[
                {"field": "vin_min_v,vin_max_v", "source": "", "page": 1, "quote": "- Wide input voltage range: 3.5 to 28 V"},
            ],
        )
    )
    card_cross, _ = learn_chip_spec_card(_COMP, _datasheet(tmp_path, excerpt), llm_cross)
    assert card_cross.vref_v is None
    assert card_cross.vin_min_v == 3.5
    assert any("vref_v=3.5" in note for note in card_cross.verification_notes)


def test_normalized_text_keeps_decimal_points_so_numbers_stay_apart() -> None:
    assert normalize_datasheet_text("Min 12.21 V, Max 1.221-V") == "min12.21vmax1.221v"
    assert normalize_datasheet_text("Use 1% tolerance resist-\nors.") == "use1toleranceresistors"


def test_value_quoted_with_an_altered_number_rejects_the_card(tmp_path: Path) -> None:
    # A made-up reference voltage dressed up as an almost verbatim quote of the real line.
    llm = _ScriptedLlm(_reply(vref_v=0.6, evidence=[_quote(FABRICATED_LINE)]))
    with pytest.raises(ValueError, match="引文在数据手册切片中找不到"):
        learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_TWO), llm, cache_dir=tmp_path / "cache")
    assert not (tmp_path / "cache").exists()


def test_fabricated_quote_rejects_the_card_and_nothing_is_cached(tmp_path: Path) -> None:
    llm = _ScriptedLlm(_reply(vref_v=0.8, evidence=[_quote(FABRICATED_LINE)]))
    with pytest.raises(ValueError, match="引文在数据手册切片中找不到"):
        learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_TWO), llm, cache_dir=tmp_path / "cache")
    assert not (tmp_path / "cache").exists()
    # The model was told what was wrong and asked once more before the card was rejected.
    assert len(llm.conversations) == 2
    recheck = llm.conversations[1][-1]
    assert "引文在数据手册切片中找不到" in recheck["content"]


def test_unverified_quotes_never_reach_the_card(tmp_path: Path) -> None:
    llm = _ScriptedLlm(
        _reply(vref_v=0.8, evidence=[_quote(VREF_LINE), _quote("Reference Voltage (VREF): Typ 0.900 V")]),
        _reply(vref_v=0.8, evidence=[_quote(VREF_LINE)]),
    )
    card, _ = learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_TWO), llm)
    assert [ev.quote for ev in card.evidence] == [VREF_LINE]
    assert all(ev.verified for ev in card.evidence)


# ------------------------------------------------------------------
# Numbers
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fragment", "value"),
    [
        ("Reference voltage (VREF) 0.8 V", 0.8),
        ("Reference voltage (VREF) 0.800 V", 0.8),
        ("Reference voltage (VREF) 0.800V", 0.8),
        ("Reference voltage (VREF) 800 mV", 0.8),
        ("Reference voltage (VREF) 800mV", 0.8),
        ("Reference voltage (VREF) 1,200 mV", 1.2),
    ],
)
def test_value_is_bound_when_the_quote_states_the_same_number_in_any_notation(
    tmp_path: Path, fragment: str, value: float
) -> None:
    llm = _ScriptedLlm(_reply(vref_v=value, evidence=[_quote(fragment)]))
    card, _ = learn_chip_spec_card(_COMP, _datasheet(tmp_path, f"3. Electrical Characteristics\n{fragment}\n"), llm)
    assert card.vref_v == value
    assert card.verification_notes == []
    assert len(llm.conversations) == 1


@pytest.mark.parametrize(
    "fragment",
    ["Maximum output current 1.5 A", "Switching frequency 1.5 MHz", "Duty cycle 1.5 %", "Ambient temperature 1.5 C"],
)
def test_a_number_in_another_unit_does_not_support_a_voltage(tmp_path: Path, fragment: str) -> None:
    llm = _ScriptedLlm(_reply(vref_v=1.5, evidence=[_quote(fragment)]))
    with pytest.raises(ValueError, match="没有一个能在已验证的引文中找到相同数值"):
        learn_chip_spec_card(_COMP, _datasheet(tmp_path, f"3. Electrical Characteristics\n{fragment}\n"), llm)


def test_value_with_no_quote_behind_it_is_cleared_and_reported(tmp_path: Path) -> None:
    llm = _ScriptedLlm(
        _reply(
            vref_v=0.8,
            dropout_v=0.3,
            vin_min_v=3.5,
            vin_max_v=28.0,
            evidence=[_quote(VREF_LINE), _quote(VIN_LINE)],
        )
    )
    card, _ = learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_ONE + "\n" + PAGE_TWO), llm)
    assert card.vref_v == 0.8
    assert (card.vin_min_v, card.vin_max_v) == (3.5, 28.0)
    assert card.dropout_v is None
    assert any("dropout_v=0.3" in note and "已置空" in note for note in card.verification_notes)
    # Each quote records the fields it supports.
    assert {ev.field for ev in card.evidence} == {"vref_v", "vin_min_v,vin_max_v"}
    # A number without a quote is worth one more request, not a rejection.
    assert len(llm.conversations) == 2


def test_value_outside_its_physical_range_is_still_rejected(tmp_path: Path) -> None:
    llm = _ScriptedLlm(_reply(vref_v=42.0, evidence=[_quote(VREF_LINE)]))
    with pytest.raises(ValueError, match="超出合理物理范围"):
        learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_TWO), llm)


# ------------------------------------------------------------------
# Asking the model once more
# ------------------------------------------------------------------


def test_second_answer_can_repair_a_rejected_first_answer(tmp_path: Path) -> None:
    llm = _ScriptedLlm(
        _reply(vref_v=0.8, evidence=[_quote(FABRICATED_LINE)]),
        _reply(vref_v=0.8, vin_min_v=3.5, vin_max_v=28.0, evidence=[_quote(VREF_LINE), _quote(VIN_LINE)]),
    )
    card, usage = learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_ONE + "\n" + PAGE_TWO), llm, cache_dir=tmp_path / "cache")
    assert (card.vref_v, card.vin_min_v, card.vin_max_v) == (0.8, 3.5, 28.0)
    assert card.verification_notes == []
    assert all(ev.verified for ev in card.evidence)
    assert (tmp_path / "cache" / "c000001.json").is_file()

    second = llm.conversations[1]
    assert len(llm.conversations) == 2
    assert [message["role"] for message in second[2:]] == ["assistant", "user"]
    assert "[STAGE_DATASHEET_LEARN_RECHECK]" in second[3]["content"]
    # Usage covers both requests.
    assert (usage.prompt_tokens, usage.completion_tokens) == (200, 100)


def test_a_worse_second_answer_falls_back_to_the_acceptable_first_one(tmp_path: Path) -> None:
    llm = _ScriptedLlm(
        # vref is quoted nowhere: dropped, the rest of the card stands.
        _reply(vref_v=0.8, vin_min_v=3.5, vin_max_v=28.0, evidence=[_quote(VIN_LINE)]),
        _reply(vref_v=0.8, vin_min_v=3.5, vin_max_v=28.0, evidence=[_quote(FABRICATED_LINE)]),
    )
    card, _ = learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_ONE + "\n" + PAGE_TWO), llm)
    assert card.vref_v is None
    assert card.vin_min_v == 3.5
    assert any("已采用首轮结果" in note for note in card.verification_notes)


def test_empty_first_answer_triggers_recheck_and_accepts_grounded_retry(tmp_path: Path) -> None:
    llm = _ScriptedLlm(
        _reply(evidence=[]),
        _reply(vref_v=0.8, evidence=[_quote(VREF_LINE, page=2)]),
    )
    card, usage = learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_ONE + "\n" + PAGE_TWO), llm)
    assert len(llm.conversations) == 2
    assert "[STAGE_DATASHEET_LEARN_RECHECK]" in llm.conversations[1][3]["content"]
    assert card.vref_v == pytest.approx(0.8)
    assert card.verification_notes == []
    assert (usage.prompt_tokens, usage.completion_tokens) == (200, 100)


def test_persistently_empty_answer_returns_empty_card_with_note(tmp_path: Path) -> None:
    llm = _ScriptedLlm(_reply(evidence=[]), _reply(evidence=[]))
    card, _ = learn_chip_spec_card(_COMP, _datasheet(tmp_path, PAGE_ONE + "\n" + PAGE_TWO), llm)
    assert len(llm.conversations) == 2
    assert card.vref_v is None
    assert card.evidence == []
    assert any("全部字段为空" in note for note in card.verification_notes)


def test_mock_provider_answer_passes_verification_on_the_real_case05_datasheet() -> None:
    case05 = Path(__file__).resolve().parents[2] / "examples" / "case05_unknown_ic_datasheet"
    comp = ComponentIR(unique_id="u1", designator="U1", name="TPS54332DDAR", mpn="TPS54332DDAR", lcsc_id="C41312")
    card, _ = learn_chip_spec_card(comp, case05 / "datasheets" / "TPS54332_datasheet_excerpt.pdf", LlmClient(build_provider_config("mock")))
    assert card.vref_v == pytest.approx(0.8)
    assert (card.vin_min_v, card.vin_max_v) == (pytest.approx(3.5), pytest.approx(28.0))
    assert card.verification_notes == []
    assert [(ev.page, ev.match) for ev in card.evidence] == [(2, "exact"), (1, "exact")]


def test_searching_a_full_length_page_for_an_absent_quote_stays_quick() -> None:
    filler = "\n".join(f"Note {index}: the converter keeps switching frequency 1000 kHz typical at this load." for index in range(260))
    assert len(filler) > 9000
    long_quote = " ".join([VREF_LINE] * 6)
    started = time.perf_counter()
    assert locate_quote(long_quote, [(1, filler)]) is None
    assert time.perf_counter() - started < 2.0


# ------------------------------------------------------------------
# `schguard learn`
# ------------------------------------------------------------------


def _run_learn(tmp_path: Path, monkeypatch: Any, datasheet: Path, llm: _ScriptedLlm) -> Any:
    monkeypatch.setattr(cli, "LlmClient", lambda cfg: llm)
    return CliRunner().invoke(app, ["learn", str(datasheet), "--mpn", "TESTCHIP", "--vendor", "mock"])


def test_learn_command_reports_a_rejected_card_without_a_traceback(tmp_path: Path, monkeypatch: Any) -> None:
    llm = _ScriptedLlm(_reply(vref_v=0.8, evidence=[_quote(FABRICATED_LINE)]))
    result = _run_learn(tmp_path, monkeypatch, _datasheet(tmp_path, PAGE_TWO), llm)
    assert result.exit_code == 1
    assert "未通过物理/引证校验" in result.output
    assert "Traceback" not in result.output
    assert llm.closed, "the model client is released when the card is rejected"


def test_learn_command_shows_each_quote_with_its_page_and_how_it_was_verified(tmp_path: Path, monkeypatch: Any) -> None:
    llm = _ScriptedLlm(_reply(vref_v=0.8, dropout_v=0.3, evidence=[_quote(VREF_LINE, page=9)]))
    result = _run_learn(tmp_path, monkeypatch, _datasheet(tmp_path, PAGE_TWO), llm)
    assert result.exit_code == 0, result.output
    assert llm.closed
    compact = re.sub(r"\s+", "", result.output)
    assert "[Page1]" in compact
    assert "页码已更正" in compact
    assert "dropout_v=0.3" in compact and "已置空" in compact
