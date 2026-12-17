"""Bounded multi-round wish clarification / component-selection convergence loop.

The LLM proposes a draft `BoardSynthesisSpec`, a small set of concrete component-selection
questions with recommended defaults, or declares itself ready. Deterministic offline preflight
(`run_preflight`) acts as the convergence judge: any refusal becomes actionable follow-up
questions, and repeated/answered questions are suppressed. The loop is always bounded by
`max_rounds` / `max_questions`, so a vague prompt can never trap the user in endless Q&A.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from schguard.agent.providers import LlmClient, LlmResponse
from schguard.core.ir import SchematicIR

from .planner import build_wish_spec_guide
from .preflight import (
    PreflightReport,
    RefusalReason,
    run_preflight,
)
from .preflight import summarize_spec_selection as _summarize_preflight_selection
from .spec import BoardSynthesisSpec


class ClarificationOption(BaseModel):
    """One concrete answer choice for a clarification question."""

    label: str
    value: str = ""
    impact: str = ""
    recommended: bool = False


class ClarificationQuestion(BaseModel):
    """Structured, answerable question targeting a component/parameter decision."""

    id: str = ""
    header: str = ""
    question: str = ""
    options: list[ClarificationOption] = Field(default_factory=list)
    allow_custom: bool = True


class ComponentChoiceSummary(BaseModel):
    """Human-readable summary of the primary component selected for a functional block."""

    block_id: str = ""
    kind: str = ""
    primary_lcsc: str = ""
    part_query: str = ""
    mpn: str = ""
    key_params: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class WishClarifyTurn(BaseModel):
    """Structured LLM response for one clarification round."""

    understood: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    draft_spec: BoardSynthesisSpec | None = None
    selection: list[ComponentChoiceSummary] = Field(default_factory=list)
    questions: list[ClarificationQuestion] = Field(default_factory=list)
    ready: bool = False


class WishInterviewAnswer(BaseModel):
    """One recorded user answer (option choice, custom text, or accepted default)."""

    question_id: str
    header: str = ""
    question: str = ""
    answer_label: str
    answer_value: str = ""
    source: Literal["option", "custom", "default", "accept_defaults"] = "option"


class ClarifyStep(BaseModel):
    """One deterministic step returned by `WishInterviewSession`."""

    phase: Literal["questions", "confirm", "refused"]
    questions: list[ClarificationQuestion] = Field(default_factory=list)
    turn: WishClarifyTurn
    preflight: PreflightReport | None = None
    spec: BoardSynthesisSpec | None = None
    notes: list[str] = Field(default_factory=list)
    round_index: int = 0


def normalize_questions(
    questions: list[ClarificationQuestion],
    *,
    answered_ids: set[str] | None = None,
    limit: int = 3,
    fallback_prefix: str = "clarify",
) -> list[ClarificationQuestion]:
    """Drop blank/duplicate/already-answered questions, normalize defaults, and cap the count."""
    answered = {str(q).strip() for q in (answered_ids or set())}
    out: list[ClarificationQuestion] = []
    seen: set[str] = set()
    for raw in questions:
        if not raw.question.strip():
            continue
        qid = raw.id.strip() or f"{fallback_prefix}.q{len(seen) + 1}"
        if qid in answered or qid in seen:
            continue
        opts: list[ClarificationOption] = []
        for opt in raw.options:
            label = opt.label.strip()
            if not label:
                continue
            value = (opt.value or "").strip() or label
            rec = bool(opt.recommended)
            opts.append(
                ClarificationOption(
                    label=label,
                    value=value,
                    impact=opt.impact.strip(),
                    recommended=rec,
                )
            )
        if opts:
            rec_idx = next((i for i, o in enumerate(opts) if o.recommended), 0)
            for i, o in enumerate(opts):
                o.recommended = i == rec_idx
        header = raw.header.strip() or "选型确认"
        q = ClarificationQuestion(
            id=qid,
            header=header,
            question=raw.question.strip(),
            options=opts,
            allow_custom=bool(raw.allow_custom),
        )
        seen.add(qid)
        out.append(q)
        if len(out) >= limit:
            break
    return out


def questions_from_refusal_reasons(
    reasons: list[RefusalReason],
    *,
    limit: int = 3,
    round_index: int = 0,
    answered_ids: set[str] | None = None,
) -> list[ClarificationQuestion]:
    """Turn structured preflight refusals into deterministic multiple-choice questions."""
    answered = {str(q).strip() for q in (answered_ids or set())}
    out: list[ClarificationQuestion] = []
    used: set[str] = set()
    for reason in reasons:
        code = (reason.code or "PREFLIGHT").strip().lower()
        base = f"preflight.{code}"
        qid = base
        if qid in answered or qid in used:
            qid = f"{base}.r{round_index}"
        suffix = 2
        while qid in answered or qid in used:
            qid = f"{base}.r{round_index}.{suffix}"
            suffix += 1
        opts: list[ClarificationOption] = []
        for i, alt in enumerate((reason.alternatives or [])[:4]):
            label = alt.strip()
            if not label:
                continue
            opts.append(
                ClarificationOption(
                    label=label,
                    value=label,
                    impact=f"解决 {reason.code}",
                    recommended=(i == 0),
                )
            )
        if opts:
            opts[0].recommended = True
        out.append(
            ClarificationQuestion(
                id=qid,
                header="预检冲突",
                question=f"当前方案未通过离线预检：{reason.detail}。请选择调整方向：",
                options=opts,
                allow_custom=True,
            )
        )
        used.add(qid)
        if len(out) >= limit:
            break
    return out


def summarize_spec_selection(spec: BoardSynthesisSpec) -> list[ComponentChoiceSummary]:
    """Build an accurate selection summary from the actual draft spec (not LLM prose)."""
    return [
        ComponentChoiceSummary(**row.model_dump(), reason="")
        for row in _summarize_preflight_selection(spec)
    ]


def _existing_ctx(existing_ir: SchematicIR | None, target_page: str) -> str:
    if existing_ir is None:
        return ""
    rails = sorted(
        f"{n.name}({n.inferred_voltage}V)" if n.inferred_voltage is not None else n.name
        for n in existing_ir.nets.values()
        if n.is_power or n.is_ground
    )
    designators = sorted(c.designator for c in existing_ir.components)
    text = (
        "\n当前已有工程上下文（增量添加模式，新增模块请复用既有电源轨和地网络命名，不要重复已有位号）：\n"
        f"- 既有电源/地网络: {', '.join(rails[:20]) or 'GND'}\n"
        f"- 已有器件数量: {len(designators)}（样例位号: {', '.join(designators[:15])}）\n"
    )
    if target_page:
        text += f"- 目标新图页提示: {target_page}\n"
    return text


def build_wish_clarify_messages(
    prompt: str,
    *,
    answers: list[WishInterviewAnswer],
    assumptions: list[str],
    draft_spec: BoardSynthesisSpec | None,
    preflight: PreflightReport | None,
    existing_ir: SchematicIR | None = None,
    project_name: str = "schguard_board",
    target_page: str = "",
    round_index: int = 1,
    force_defaults: bool = False,
) -> list[dict[str, str]]:
    """Build the structured prompt for one clarification / convergence turn."""
    sys_msg = (
        "你是 SchGuard-AI 的需求澄清与元件选型收敛助手。用户只给了模糊的硬件许愿描述，"
        "你需要一边输出尽量完整的候选 `BoardSynthesisSpec`，一边只针对真正影响主器件选型或关键参数的"
        "决策提出少量结构化问题，直到可以用推荐默认值收敛出可编译方案。\n"
        "硬性规则：\n"
        "1. 只输出一个合法 JSON 对象，字段严格匹配 `WishClarifyTurn`；禁止坐标、导线点、包围盒。\n"
        "2. 每轮最多 3 个问题，按影响大小排序。每个问题 `id` 使用稳定英文点分标识（如 `power.input`、"
        "`mcu.model`、`ldo.solution`），每个问题给 2~4 个具体选项，每个选项写明具体器件/参数与影响，"
        "且恰有一个 `recommended=true`；允许自由输入时 `allow_custom=true`。\n"
        "3. 只问会改变架构、主器件型号或关键参数（供电输入与电压/电流、LDO vs Buck、MCU 型号、"
        "USB-UART 桥接芯片、特殊外设芯片、接口数量等）的问题；不要问坐标、连线、网络名、"
        "被动阻容的具体料号——后端会用确定性 Basic Part 选型器自动补齐。\n"
        "4. 不要重复询问已回答记录里的问题 id 或等价问题。用户回答应被视为已确认约束，"
        "必须反映到 `draft_spec`、`assumptions` 与 `understood` 中。\n"
        "5. 当剩余不确定项可以安全采用推荐默认值，或所有关键决策已确认时，必须设置 `ready=true`、"
        "`questions=[]`，输出完整 `draft_spec`，并在 `assumptions` 列出所有采用默认/推测的项。\n"
        "6. `selection` 列出每个功能块的主器件摘要（block_id、kind、primary_lcsc、MPN、关键参数、reason），"
        "且必须与 `draft_spec` 保持一致。\n"
        "7. 如果上下文中提供了上一轮离线预检拒答（preflight.feasible=false），必须修正 `draft_spec` "
        "或围绕拒答原因给出可执行的选项，不得忽略。\n"
        "8. 优先使用嘉立创常见可买器件；未确定精确 LCSC 时可把 `primary_lcsc` 留空并填 `part_query`。"
    )
    if force_defaults:
        sys_msg += (
            "\n9. 【收敛轮】本轮必须 `ready=true`、`questions=[]`，禁止继续提问；"
            "其余不确定项全部采用推荐默认值完成可编译的 `draft_spec`，并逐条写入 `assumptions`。"
        )

    guide = build_wish_spec_guide(project_name=project_name, target_page=target_page or "P1")
    answered_json = json.dumps(
        [
            {
                "question_id": a.question_id,
                "question": a.question,
                "answer": a.answer_value or a.answer_label,
                "source": a.source,
            }
            for a in answers
        ],
        ensure_ascii=False,
        indent=2,
    )
    assumptions_txt = "\n".join(f"- {a}" for a in assumptions) or "- (尚无)"
    draft_txt = draft_spec.model_dump_json(indent=2) if draft_spec is not None else "null"
    preflight_obj: dict[str, Any] | None = None
    if preflight is not None:
        preflight_obj = {
            "feasible": preflight.feasible,
            "refusal_reasons": [r.model_dump(mode="json") for r in preflight.refusal_reasons],
            "auto_completions": list(preflight.auto_completions),
        }
    preflight_txt = (
        json.dumps(preflight_obj, ensure_ascii=False, indent=2) if preflight_obj is not None else "null"
    )
    turn_skeleton = {
        "understood": ["已理解的用户需求要点"],
        "assumptions": ["采用默认值的假设，例如：输入为 USB Type-C 5V，LDO 选 AMS1117-3.3"],
        "draft_spec": {
            "project_name": project_name,
            "description": "一句话架构摘要",
            "sheet_size": "A4",
            "multi_page_strategy": "auto",
            "power_rails": {"VBUS": 5.0, "3V3": 3.3},
            "ground_net": "GND",
            "prefer_basic_parts": True,
            "draw_zone_frames": True,
            "blocks": [
                {
                    "block_id": "usbc_in",
                    "title": "[01] USB Type-C 5V Power Input",
                    "kind": "usbc_power_in",
                    "primary_lcsc": "C2765186",
                    "part_query": "",
                    "params": {"vbus_rail": "VBUS"},
                    "pin_bindings": {},
                    "extra_passives": [],
                    "no_connect": [],
                }
            ],
        },
        "selection": [
            {
                "block_id": "usbc_in",
                "kind": "usbc_power_in",
                "primary_lcsc": "C2765186",
                "part_query": "",
                "mpn": "TYPE-C 16PIN 2MD(073)",
                "key_params": {"vbus_rail": "VBUS"},
                "reason": "推荐默认",
            }
        ],
        "questions": [
            {
                "id": "power.input",
                "header": "供电输入",
                "question": "板子准备从哪里取电？",
                "options": [
                    {"label": "USB Type-C 5V", "value": "USB Type-C 5V", "impact": "最简单，适合 5V 小功率", "recommended": True},
                    {"label": "DC 12V 适配器", "value": "DC 12V", "impact": "需 Buck 降压", "recommended": False},
                ],
                "allow_custom": True,
            }
        ],
        "ready": False,
    }
    user_msg = f"""[STAGE_SYNTH_WISH_CLARIFY]
第 {round_index} 轮需求澄清。
用户原始许愿需求：
\"\"\"
{prompt.strip()}
\"\"\"
{_existing_ctx(existing_ir, target_page)}
已确认的用户回答（必须遵守，禁止重复询问）：
{answered_json}

已记录的默认假设：
{assumptions_txt}

上一轮候选方案 draft_spec：
{draft_txt}

上一轮离线预检结果 preflight：
{preflight_txt}

请结合以上信息，输出 `WishClarifyTurn` JSON。参考结构（不是固定答案）：
{json.dumps(turn_skeleton, ensure_ascii=False, indent=2)}

{guide}
"""
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg},
    ]


class WishInterviewSession:
    """Stateful bounded clarification loop over a vague natural-language hardware wish."""

    def __init__(
        self,
        prompt: str,
        *,
        project_name: str = "schguard_board",
        target_page: str = "",
        existing_ir: SchematicIR | None = None,
        max_rounds: int = 4,
        max_questions: int = 3,
    ) -> None:
        self.prompt = prompt.strip()
        self.project_name = project_name
        self.target_page = target_page
        self.existing_ir = existing_ir
        self.max_rounds = max(1, int(max_rounds))
        self.max_questions = max(1, int(max_questions))
        self.round_index = 0
        self.answers: list[WishInterviewAnswer] = []
        self.answered_ids: set[str] = {a.question_id for a in self.answers}
        self.assumptions: list[str] = []
        self.understood: list[str] = []
        self.draft_spec: BoardSynthesisSpec | None = None
        self.preflight: PreflightReport | None = None
        self.last_turn: WishClarifyTurn | None = None
        self.pending_questions: list[ClarificationQuestion] = []
        self.defaults_applied = False

    def _messages(self, *, force_defaults: bool) -> list[dict[str, str]]:
        return build_wish_clarify_messages(
            self.prompt,
            answers=self.answers,
            assumptions=self.assumptions,
            draft_spec=self.draft_spec,
            preflight=self.preflight,
            existing_ir=self.existing_ir,
            project_name=self.project_name,
            target_page=self.target_page,
            round_index=self.round_index,
            force_defaults=force_defaults,
        )

    def _run_turn(
        self,
        llm_client: LlmClient,
        *,
        force_defaults: bool = False,
    ) -> tuple[ClarifyStep, LlmResponse]:
        messages = self._messages(force_defaults=force_defaults)
        turn, resp = llm_client.complete_structured(messages, WishClarifyTurn, max_retries=2)
        self.last_turn = turn
        if turn.understood:
            self.understood = list(dict.fromkeys([*self.understood, *turn.understood]))
        for item in turn.assumptions:
            text = item.strip()
            if text and text not in self.assumptions:
                self.assumptions.append(text)

        if turn.draft_spec is not None:
            self.draft_spec = turn.draft_spec
            self.preflight = run_preflight(turn.draft_spec)
        elif self.draft_spec is not None and self.preflight is None:
            self.preflight = run_preflight(self.draft_spec)

        spec = self.draft_spec
        preflight = self.preflight
        notes: list[str] = []
        if force_defaults:
            self.defaults_applied = True
            notes.append("已达到最大追问轮数或用户选择采用默认，剩余未决项按推荐默认收敛。")

        raw_questions = [] if force_defaults else normalize_questions(
            turn.questions,
            answered_ids=self.answered_ids,
            limit=self.max_questions,
            fallback_prefix=f"r{self.round_index}",
        )
        effective_ready = bool(force_defaults or turn.ready)

        if spec is None:
            if force_defaults:
                notes.append("收敛轮模型未返回 draft_spec，无法生成可编译方案。")
                self.pending_questions = []
                return (
                    ClarifyStep(
                        phase="refused",
                        questions=[],
                        turn=turn,
                        preflight=preflight,
                        spec=None,
                        notes=notes,
                        round_index=self.round_index,
                    ),
                    resp,
                )
            questions = raw_questions
            if not questions:
                questions = [
                    ClarificationQuestion(
                        id=f"clarify.general.r{self.round_index}",
                        header="补充需求",
                        question=(
                            "能再补充一下这块板子的主要用途吗？例如供电方式与电压、主控芯片偏好、"
                            "需要哪些接口/外设，以及是否有指定型号的器件。"
                        ),
                        options=[],
                        allow_custom=True,
                    )
                ]
            self.pending_questions = questions
            return (
                ClarifyStep(
                    phase="questions",
                    questions=questions,
                    turn=turn,
                    preflight=preflight,
                    spec=None,
                    notes=notes,
                    round_index=self.round_index,
                ),
                resp,
            )

        if preflight is None:
            preflight = run_preflight(spec)
            self.preflight = preflight

        if preflight.feasible and (effective_ready or (not raw_questions and not turn.ready)):
            if not effective_ready:
                notes.append("离线预检已通过，无剩余高影响选型问题，进入确认单。")
            self.pending_questions = []
            final_spec = preflight.normalized_spec or spec
            if final_spec is not None and not turn.selection:
                turn = turn.model_copy(update={"selection": summarize_spec_selection(final_spec)})
            return (
                ClarifyStep(
                    phase="confirm",
                    questions=[],
                    turn=turn,
                    preflight=preflight,
                    spec=final_spec,
                    notes=notes,
                    round_index=self.round_index,
                ),
                resp,
            )

        if not preflight.feasible and (effective_ready or not raw_questions):
            if force_defaults:
                notes.append("采用默认方案后仍无法通过离线预检，已停止继续追问并返回结构化拒答。")
                return (
                    ClarifyStep(
                        phase="refused",
                        questions=[],
                        turn=turn,
                        preflight=preflight,
                        spec=preflight.normalized_spec or spec,
                        notes=notes,
                        round_index=self.round_index,
                    ),
                    resp,
                )
            questions = questions_from_refusal_reasons(
                preflight.refusal_reasons,
                limit=self.max_questions,
                round_index=self.round_index,
                answered_ids=self.answered_ids,
            )
            if not questions:
                questions = [
                    ClarificationQuestion(
                        id=f"preflight.override.r{self.round_index}",
                        header="预检冲突",
                        question=(
                            f"当前方案未通过离线预检（{'；'.join(preflight.refusal_reasons and [r.detail for r in preflight.refusal_reasons] or ['未知冲突'])}）。"
                            "请说明希望如何调整（更换器件、修改电压/电流或改用其他方案）。"
                        ),
                        options=[],
                        allow_custom=True,
                    )
                ]
            self.pending_questions = questions
            return (
                ClarifyStep(
                    phase="questions",
                    questions=questions,
                    turn=turn,
                    preflight=preflight,
                    spec=spec,
                    notes=notes,
                    round_index=self.round_index,
                ),
                resp,
            )

        questions = raw_questions
        if not questions:
            # Not ready and no questions: ask one safe catch-all question instead of silently stopping.
            questions = [
                ClarificationQuestion(
                    id=f"clarify.remaining.r{self.round_index}",
                    header="剩余选型",
                    question="是否还有指定型号、成本/封装偏好或接口数量要求？没有的话可以直接采用推荐默认方案。",
                    options=[
                        ClarificationOption(
                            label="没有，全部按推荐默认方案",
                            value="全部按推荐默认方案生成",
                            impact="使用后端验证过的默认器件与参数",
                            recommended=True,
                        )
                    ],
                    allow_custom=True,
                )
            ]
        self.pending_questions = questions
        return (
            ClarifyStep(
                phase="questions",
                questions=questions,
                turn=turn,
                preflight=preflight,
                spec=spec,
                notes=notes,
                round_index=self.round_index,
            ),
            resp,
        )

    def start(self, llm_client: LlmClient) -> ClarifyStep:
        """Run round 1: draft a candidate spec and produce the first targeted questions."""
        self.round_index = 1
        step, _resp = self._run_turn(llm_client)
        return step

    def converge_with_defaults(self, llm_client: LlmClient) -> ClarifyStep:
        """Skip user interaction and ask the LLM to converge immediately using recommended defaults."""
        self.round_index = max(1, self.round_index)
        step, _resp = self._run_turn(llm_client, force_defaults=True)
        return step

    def record_answers(self, answers: list[WishInterviewAnswer]) -> None:
        """Append already-collected answers to the session state (used before early defaults)."""
        for ans in answers:
            self.answers.append(ans)
            self.answered_ids.add(ans.question_id)

    def submit_answers(
        self,
        llm_client: LlmClient,
        answers: list[WishInterviewAnswer],
    ) -> ClarifyStep:
        """Record user answers, then generate the next clarification turn (or converge)."""
        self.record_answers(answers)
        self.round_index += 1
        force = self.round_index > self.max_rounds
        step, _resp = self._run_turn(llm_client, force_defaults=force)
        return step

    def accept_defaults(self, llm_client: LlmClient) -> ClarifyStep:
        """User chose 'everything else by recommended defaults': converge immediately."""
        self.answers.append(
            WishInterviewAnswer(
                question_id=f"user.accept_defaults.r{self.round_index}",
                header="采用推荐默认",
                question="其余不确定项全部按推荐默认方案",
                answer_label="全部按推荐默认方案",
                answer_value="其余不确定项全部采用推荐默认方案直接生成可行方案",
                source="accept_defaults",
            )
        )
        self.round_index += 1
        step, _resp = self._run_turn(llm_client, force_defaults=True)
        return step

    def revise(self, llm_client: LlmClient, feedback: str) -> ClarifyStep:
        """At the confirmation step the user asked for a modification; continue the loop."""
        text = feedback.strip()
        if not text:
            raise ValueError("修改意见不能为空")
        self.answers.append(
            WishInterviewAnswer(
                question_id=f"user.feedback.r{self.round_index}",
                header="用户修改要求",
                question="用户对确认单提出修改",
                answer_label=text,
                answer_value=text,
                source="custom",
            )
        )
        self.round_index += 1
        self.max_rounds = max(self.max_rounds, self.round_index)
        step, _resp = self._run_turn(llm_client, force_defaults=False)
        return step


def default_answer_for_question(question: ClarificationQuestion) -> WishInterviewAnswer:
    """Return the recommended/default answer for an unanswered question."""
    rec = next((o for o in question.options if o.recommended), None) or (
        question.options[0] if question.options else None
    )
    label = rec.label if rec else "采用推荐默认"
    value = (rec.value if rec else "") or "采用推荐默认"
    return WishInterviewAnswer(
        question_id=question.id,
        header=question.header,
        question=question.question,
        answer_label=label,
        answer_value=value,
        source="default",
    )


def resolve_answer_choice(
    question: ClarificationQuestion,
    raw_answer: str,
) -> WishInterviewAnswer:
    """Interpret a user-typed answer (option number, option label/value, or free text)."""
    text = raw_answer.strip()
    if not text:
        ans = default_answer_for_question(question)
        return ans
    if text.isdigit():
        idx = int(text)
        if 1 <= idx <= len(question.options):
            opt = question.options[idx - 1]
            return WishInterviewAnswer(
                question_id=question.id,
                header=question.header,
                question=question.question,
                answer_label=opt.label,
                answer_value=opt.value or opt.label,
                source="option",
            )
    for opt in question.options:
        if text == opt.label or text.lower() == opt.value.lower():
            return WishInterviewAnswer(
                question_id=question.id,
                header=question.header,
                question=question.question,
                answer_label=opt.label,
                answer_value=opt.value or opt.label,
                source="option",
            )
    return WishInterviewAnswer(
        question_id=question.id,
        header=question.header,
        question=question.question,
        answer_label=text,
        answer_value=text,
        source="custom",
    )


__all__ = [
    "ClarificationOption",
    "ClarificationQuestion",
    "ClarifyStep",
    "ComponentChoiceSummary",
    "WishClarifyTurn",
    "WishInterviewAnswer",
    "WishInterviewSession",
    "build_wish_clarify_messages",
    "default_answer_for_question",
    "normalize_questions",
    "questions_from_refusal_reasons",
    "resolve_answer_choice",
    "summarize_spec_selection",
]
