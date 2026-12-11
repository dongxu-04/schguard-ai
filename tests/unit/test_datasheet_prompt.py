"""The datasheet-learning prompt must not tell the model what to answer."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from schguard.agent import DatasheetLearnOutput, extract_datasheet_excerpts
from schguard.agent.datasheet import build_datasheet_learn_messages
from schguard.core import ComponentIR

# Reference voltage and input range values of the example datasheets. A prompt that shows them
# hands the model the expected answer, whether or not it reads the datasheet it is given.
ANCHORS = (Decimal("0.8"), Decimal("0.800"), Decimal("3.5"), Decimal("28.0"), Decimal("0.765"))
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_DECIMAL_RE = re.compile(r"(?<![\w.])\d+\.\d+(?![\w.])")
_EXCERPT_BLOCK_RE = re.compile(r'"""[\s\S]*?"""')


def _messages(excerpts: list[tuple[int, str]]) -> list[dict[str, str]]:
    comp = ComponentIR(unique_id="u1", designator="U1", name="TESTCHIP", mpn="TESTCHIP")
    return build_datasheet_learn_messages(comp, Path("TESTCHIP_datasheet.txt"), excerpts)


def _numbers(text: str) -> set[Decimal]:
    return {Decimal(token) for token in _NUMBER_RE.findall(text)}


def _assert_no_anchor(text: str) -> None:
    assert _numbers(text).isdisjoint(set(ANCHORS)), f"prompt shows a datasheet value: {text}"
    assert not _DECIMAL_RE.search(text), f"prompt shows a decimal number: {_DECIMAL_RE.findall(text)}"


def test_prompt_built_without_a_datasheet_shows_no_datasheet_value() -> None:
    messages = _messages([(1, "PLACEHOLDER")])
    for message in messages:
        _assert_no_anchor(message["content"])


def test_instructions_around_the_real_case05_excerpt_show_no_datasheet_value() -> None:
    datasheet = Path(__file__).resolve().parents[2] / "examples" / "case05_unknown_ic_datasheet" / "datasheets" / "TPS54332_datasheet_excerpt.pdf"
    messages = _messages(extract_datasheet_excerpts(datasheet))
    user_msg = messages[1]["content"]
    # The excerpt itself carries the values; nothing around it may.
    assert "0.800" in user_msg
    _assert_no_anchor(messages[0]["content"])
    _assert_no_anchor(_EXCERPT_BLOCK_RE.sub("", user_msg, count=1))


def _placeholders_only(value: Any) -> bool:
    if isinstance(value, dict):
        return all(_placeholders_only(item) for item in value.values())
    if isinstance(value, list):
        return all(_placeholders_only(item) for item in value)
    return value is None or value == ""


def test_json_template_contains_placeholders_only_and_matches_the_output_schema() -> None:
    user_msg = _messages([(1, "PLACEHOLDER")])[1]["content"]
    template_text = user_msg.split("JSON 结构：\n", 1)[1].split("\n\n要求：", 1)[0]
    template = json.loads(template_text)
    assert set(template) == set(DatasheetLearnOutput.model_fields)
    assert _placeholders_only(template), template
    # The shape of an evidence item is still shown.
    assert list(template["evidence"][0]) == ["field", "page", "quote", "source"]


def test_field_table_describes_every_output_field() -> None:
    user_msg = _messages([(1, "PLACEHOLDER")])[1]["content"]
    for name in DatasheetLearnOutput.model_fields:
        assert f"`{name}`" in user_msg, name
    for name in ("field", "page", "quote", "source"):
        assert f"`evidence[].{name}`" in user_msg, name


def test_stage_marker_and_excerpt_block_are_where_the_mock_provider_expects_them() -> None:
    user_msg = _messages([(3, "PLACEHOLDER")])[1]["content"]
    assert user_msg.startswith("[STAGE_DATASHEET_LEARN]\n")
    block = _EXCERPT_BLOCK_RE.search(user_msg)
    assert block is not None
    assert block.group(0) == f'"""\n--- [Page 3] ---\nPLACEHOLDER\n"""'
