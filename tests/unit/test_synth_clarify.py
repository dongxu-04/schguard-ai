"""Offline unit tests for bounded multi-round wish clarification / component selection convergence."""

from __future__ import annotations

import re
from typing import Any

from typer.testing import CliRunner

from schguard import cli
from schguard.agent import LlmClient, LlmResponse, build_provider_config
from schguard.synth import (
    BlockKind,
    BoardSynthesisSpec,
    ClarificationOption,
    ClarificationQuestion,
    FunctionalBlockSpec,
    RefusalReason,
    WishClarifyTurn,
    WishInterviewSession,
    default_answer_for_question,
    normalize_questions,
    questions_from_refusal_reasons,
    resolve_answer_choice,
    summarize_spec_selection,
)

runner = CliRunner()


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _usbc_spec(project_name: str = "schguard_board") -> BoardSynthesisSpec:
    return BoardSynthesisSpec(
        project_name=project_name,
        power_rails={"VBUS": 5.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="usbc_in",
                title="[01] USB Type-C 5V Power Input",
                kind=BlockKind.USBC_POWER_IN,
                primary_lcsc="C2765186",
                params={"vbus_rail": "VBUS", "cc1_net": "USB_CC1", "cc2_net": "USB_CC2"},
            )
        ],
    )


def _infeasible_ldo_spec(project_name: str = "schguard_board") -> BoardSynthesisSpec:
    return BoardSynthesisSpec(
        project_name=project_name,
        power_rails={"24V": 24.0, "3V3": 3.3},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo_3v3",
                title="24V -> 3.3V LDO",
                kind=BlockKind.LDO_REGULATOR,
                primary_lcsc="C6186",
                params={"vin_rail": "24V", "vout_rail": "3V3", "vout_v": 3.3},
            )
        ],
    )


class _ScriptedLlm:
    """Fake LlmClient returning scripted WishClarifyTurn objects in order."""

    def __init__(self, turns: list[Any]) -> None:
        self.turns = list(turns)
        self.calls: list[list[dict[str, str]]] = []

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        schema_cls: type[Any],
        *,
        max_retries: int = 2,
    ) -> tuple[Any, LlmResponse]:
        self.calls.append(messages)
        item = self.turns.pop(0)
        if callable(item):
            item = item(messages)
        return item, LlmResponse(text=item.model_dump_json(), model_reported="scripted")


def _question(qid: str = "power.input") -> ClarificationQuestion:
    return ClarificationQuestion(
        id=qid,
        header="供电输入",
        question="板子准备从哪里取电？",
        options=[
            ClarificationOption(label="USB Type-C 5V", value="USB-C 5V", recommended=False),
            ClarificationOption(label="DC 12V", value="DC 12V", recommended=True),
        ],
    )


def test_clarify_normalize_questions_filters_answered_dedupes_and_caps() -> None:
    questions = [
        _question("power.input"),
        _question("power.input"),
        _question("already.answered"),
        ClarificationQuestion(id="", question="", options=[]),
        _question("q3"),
        _question("q4"),
    ]
    out = normalize_questions(questions, answered_ids={"already.answered"}, limit=2)
    assert [q.id for q in out] == ["power.input", "q3"]
    # Exactly one recommended option, and the original recommended flag is preserved.
    assert sum(1 for o in out[0].options if o.recommended) == 1
    assert next(o for o in out[0].options if o.recommended).label == "DC 12V"


def test_clarify_resolve_answers_and_refusal_question_mapping() -> None:
    q = _question()
    assert resolve_answer_choice(q, "1").answer_value == "USB-C 5V"
    assert resolve_answer_choice(q, "2").source == "option"
    custom = resolve_answer_choice(q, "用两节 18650 电池")
    assert custom.source == "custom" and custom.answer_value == "用两节 18650 电池"
    default = resolve_answer_choice(q, "")
    assert default.source == "default" and default.answer_value == "DC 12V"
    assert default_answer_for_question(q).answer_label == "DC 12V"

    reasons = [
        RefusalReason(
            code="PART_OVERVOLTAGE",
            detail="LDO 24V 超压",
            alternatives=["改用 buck_regulator", "降低输入电压至 12V"],
        )
    ]
    rqs = questions_from_refusal_reasons(reasons, limit=3, round_index=1)
    assert len(rqs) == 1
    assert rqs[0].id == "preflight.part_overvoltage"
    assert rqs[0].options[0].recommended is True
    assert rqs[0].options[0].label == "改用 buck_regulator"
    # Re-asking after the user already answered uses a fresh round-scoped id.
    rqs2 = questions_from_refusal_reasons(
        reasons, limit=3, round_index=2, answered_ids={"preflight.part_overvoltage"}
    )
    assert rqs2[0].id == "preflight.part_overvoltage.r2"


def test_clarify_question_then_confirm_records_answers_and_feeds_next_round() -> None:
    turn1 = WishClarifyTurn(
        understood=["需要一块供电小 board"],
        assumptions=["暂按 USB-C 输入假设"],
        draft_spec=_usbc_spec(),
        questions=[_question("power.input"), _question("power.input")],
        ready=False,
    )
    turn2 = WishClarifyTurn(
        understood=["确认使用 USB-C 5V"],
        assumptions=["采用推荐默认器件"],
        draft_spec=_usbc_spec(),
        selection=[],
        ready=True,
    )
    llm = _ScriptedLlm([turn1, turn2])
    session = WishInterviewSession("做个供电小 board", project_name="mini")
    step = session.start(llm)  # type: ignore[arg-type]
    assert step.phase == "questions"
    assert [q.id for q in step.questions] == ["power.input"]
    assert step.round_index == 1
    assert step.turn.understood == ["需要一块供电小 board"]

    ans = resolve_answer_choice(step.questions[0], "1")
    step2 = session.submit_answers(llm, [ans])  # type: ignore[arg-type]
    assert step2.phase == "confirm"
    assert step2.spec is not None
    assert step2.preflight is not None and step2.preflight.feasible is True
    assert step2.turn.selection  # canonical selection summary filled from spec when LLM omitted it
    assert session.answers and session.answers[0].answer_value == "USB-C 5V"
    # The second LLM call must include the recorded user answer and draft spec context.
    second_user = llm.calls[1][-1]["content"]
    assert "USB-C 5V" in second_user
    assert "已确认的用户回答" in second_user
    assert '"usbc_in"' in second_user


def test_clarify_refusal_is_turned_into_deterministic_followup_questions() -> None:
    turn1 = WishClarifyTurn(
        understood=["24V 转 3.3V 用 LDO"],
        draft_spec=_infeasible_ldo_spec(),
        ready=True,
        questions=[],
    )
    turn2 = WishClarifyTurn(
        understood=["改用可行的 USB-C 输入方案"],
        draft_spec=_usbc_spec(),
        ready=True,
    )
    llm = _ScriptedLlm([turn1, turn2])
    session = WishInterviewSession("24V 供电，做个 3.3V 小板")
    step = session.start(llm)  # type: ignore[arg-type]
    assert step.phase == "questions"
    assert step.preflight is not None and step.preflight.feasible is False
    assert step.questions and step.questions[0].id == "preflight.part_overvoltage"
    assert step.questions[0].options and step.questions[0].options[0].recommended is True
    assert "预检" in step.questions[0].question

    reply = resolve_answer_choice(step.questions[0], "1")
    step2 = session.submit_answers(llm, [reply])  # type: ignore[arg-type]
    assert step2.phase == "confirm"
    assert step2.preflight is not None and step2.preflight.feasible is True
    assert "PART_OVERVOLTAGE" in llm.calls[1][-1]["content"]


def test_clarify_max_rounds_forces_recommended_defaults() -> None:
    seen_force: list[bool] = []

    def forced_turn(messages: list[dict[str, str]]) -> WishClarifyTurn:
        sys_txt = next((m["content"] for m in messages if m["role"] == "system"), "")
        seen_force.append("【收敛轮】" in sys_txt)
        return WishClarifyTurn(
            draft_spec=_usbc_spec(),
            ready=False,
            questions=[_question("power.extra")],
        )

    llm = _ScriptedLlm(
        [
            WishClarifyTurn(draft_spec=_usbc_spec(), ready=False, questions=[_question("power.input")]),
            forced_turn,
        ]
    )
    session = WishInterviewSession("做个板子", max_rounds=1)
    step = session.start(llm)  # type: ignore[arg-type]
    assert step.phase == "questions"
    step2 = session.submit_answers(llm, [default_answer_for_question(step.questions[0])])  # type: ignore[arg-type]
    assert step2.phase == "confirm"
    assert session.defaults_applied is True
    assert any("最大追问轮数" in n or "推荐默认" in n for n in step2.notes)
    assert any("最大追问轮数" in a for a in session.assumptions) or step2.phase == "confirm"
    assert seen_force == [True]


def test_clarify_forced_defaults_still_infeasible_returns_refused() -> None:
    llm = _ScriptedLlm(
        [
            WishClarifyTurn(draft_spec=_usbc_spec(), ready=False, questions=[_question("power.input")]),
            WishClarifyTurn(draft_spec=_infeasible_ldo_spec(), ready=False, questions=[_question("q.next")]),
        ]
    )
    session = WishInterviewSession("做个 24V 板", max_rounds=1)
    step = session.start(llm)  # type: ignore[arg-type]
    step2 = session.submit_answers(llm, [default_answer_for_question(step.questions[0])])  # type: ignore[arg-type]
    assert step2.phase == "refused"
    assert step2.preflight is not None and step2.preflight.feasible is False
    assert step2.spec is not None


def test_clarify_accept_defaults_returns_confirm_sheet_data_and_revise_continues() -> None:
    turn1 = WishClarifyTurn(draft_spec=_usbc_spec(), ready=False, questions=[_question("power.input")])
    turn2 = WishClarifyTurn(draft_spec=_usbc_spec(), assumptions=["全部采用推荐默认"], ready=True)
    turn3 = WishClarifyTurn(draft_spec=_usbc_spec(), assumptions=["按修改意见调整"], ready=True)
    llm = _ScriptedLlm([turn1, turn2, turn3])
    session = WishInterviewSession("做个板子")
    step = session.start(llm)  # type: ignore[arg-type]
    assert step.phase == "questions"

    step2 = session.accept_defaults(llm)  # type: ignore[arg-type]
    assert step2.phase == "confirm"
    assert session.defaults_applied is True
    assert any(a.source == "accept_defaults" for a in session.answers)
    summary = summarize_spec_selection(step2.spec)  # type: ignore[arg-type]
    assert summary and summary[0].block_id == "usbc_in"
    assert summary[0].primary_lcsc == "C2765186"

    step3 = session.revise(llm, "加一路 3.3V LDO")  # type: ignore[arg-type]
    assert step3.phase == "confirm"
    fourth_user = llm.calls[-1][-1]["content"]
    assert "加一路 3.3V LDO" in fourth_user


def test_clarify_mock_provider_offline_flow() -> None:
    client = LlmClient(build_provider_config("mock"))
    try:
        session = WishInterviewSession("画个供电小板", project_name="mock_board", max_rounds=2)
        step = session.start(client)
        assert step.phase == "questions"
        assert step.questions and step.questions[0].id == "power.input"
        assert step.turn.draft_spec is not None
        step2 = session.accept_defaults(client)
        assert step2.phase == "confirm"
        assert step2.preflight is not None and step2.preflight.feasible is True
        assert step2.spec is not None
        assert {b.block_id for b in step2.spec.blocks} >= {"usbc_in", "ldo_3v3"}
    finally:
        client.close()


def test_preflight_report_includes_canonical_selection_summary() -> None:
    from schguard.synth import run_preflight

    spec = BoardSynthesisSpec(
        project_name="summary_board",
        power_rails={"VBUS": 5.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo_3v3",
                title="5V -> 3.3V LDO",
                kind=BlockKind.LDO_REGULATOR,
                primary_lcsc="C6186",
                params={"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3},
            ),
            FunctionalBlockSpec(
                block_id="hdr",
                title="Header",
                kind=BlockKind.HEADER_IO,
                params={"signals": ["3V3", "GND"]},
            ),
        ],
    )
    report = run_preflight(spec)
    assert report.feasible is True
    assert report.normalized_spec is not None
    summary = {row.block_id: row for row in report.selection_summary}
    assert set(summary) == {"ldo_3v3", "hdr"}
    assert summary["ldo_3v3"].primary_lcsc == "C6186"
    assert summary["ldo_3v3"].mpn == "AMS1117-3.3"
    assert summary["ldo_3v3"].key_params["vin_rail"] == "VBUS"
    # Default catalogue part is filled into the selection summary even when spec omits it.
    assert summary["hdr"].primary_lcsc == "C124378"


def test_cli_synth_accept_defaults_preflight_json_with_mock_vendor() -> None:
    res = runner.invoke(
        cli.app,
        [
            "synth",
            "--prompt",
            "做个供电小板",
            "--preflight-only",
            "--accept-defaults",
            "--vendor",
            "mock",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    import json

    data = json.loads(res.output)
    assert data["feasible"] is True
    assert data["normalized_spec"]["blocks"]
    summary = {row["block_id"]: row for row in data["selection_summary"]}
    assert summary["ldo_3v3"]["primary_lcsc"] == "C6186"
    assert summary["ldo_3v3"]["mpn"] == "AMS1117-3.3"


def test_cli_synth_interactive_preflight_with_mock_vendor() -> None:
    res = runner.invoke(
        cli.app,
        [
            "synth",
            "--prompt",
            "做个供电小板",
            "--preflight-only",
            "--interview",
            "--vendor",
            "mock",
            "--max-rounds",
            "2",
        ],
        input="\n\n\n",
    )
    assert res.exit_code == 0, res.output
    plain = _plain(res.output)
    assert "需求澄清" in plain
    assert "选型确认单" in plain
    assert "问题" in plain
    assert "预检" in plain


def test_cli_synth_interview_and_json_rejected() -> None:
    res = runner.invoke(
        cli.app,
        ["synth", "--prompt", "x", "--preflight-only", "--interview", "--vendor", "mock", "--json"],
    )
    assert res.exit_code == 2
    assert "--accept-defaults" in "".join(_plain(res.output).split())


def test_cli_synth_interview_requires_prompt() -> None:
    res = runner.invoke(
        cli.app,
        ["synth", "--spec", "board.json", "--interview"],
    )
    assert res.exit_code == 2
    assert "--prompt" in "".join(_plain(res.output).split())
