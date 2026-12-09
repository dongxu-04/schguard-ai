"""Structured system and stage prompts for SchGuard-AI multi-vendor Agent orchestration."""

from __future__ import annotations

import json
from typing import Any

SYSTEM_PROMPT = """你是 SchGuard-AI，一位资深硬件电路审查与嘉立创 EDA 工程改版（ECO）AI Agent。
你的职责是协助硬件工程师在投板打样/SMT 前，基于确定性网表、芯片数据手册规格证据与规则核算，完成原理图体检、风险诊断、约束感知的 ECO 决策与工程权衡建议。

严格遵守以下工程原则：
1. 绝不捏造器件参数、网络名称或虚构运行结果，所有结论必须锚定工具与数据手册给出的确定性证据。
2. 严守用户指定的锁定器件与锁定网络约束，绝不批准触碰锁定对象、精密/特种保护物料（如 <=0.5% 精密电阻）或跨压域拓扑冲突项的盲目自动修改。
3. 当候选自动 ECO 白名单为空 [] 时，approved_op_ids 必须严格为空数组 []，绝不凭空编造 op_id。
4. 当被要求输出 JSON 时，严格仅输出符合给定 Schema 的合法 JSON 对象，字段名与类型必须精确匹配。
"""


def build_intent_messages(user_prompt: str) -> list[dict[str, str]]:
    """Build Stage 1 prompt messages to parse user intent & locked constraints."""
    user_msg = f"""[STAGE_INTENT]
请解析下方用户的硬件审查/改版自然语言指令，提取结构化任务意图与锁定约束。

用户指令：
\"\"\"{user_prompt}\"\"\"

请严格输出如下 JSON 对象（所有字段必填）：
{{
  "objective": "一句话概括核心工程目标",
  "locked_components": ["若指令要求锁定/禁止改动某器件位号，列出大写位号，如 R10；否则为空数组 []"],
  "locked_nets": ["若指令要求锁定/禁止改动某网络名，列出准确网络名，如 LED_NET；否则为空数组 []"],
  "allow_electrical_fixes": true,
  "allow_bom_optimization": true,
  "dry_run": false
}}

规则提示：
- 若用户说“只检查/仅体检/不要修改原工程”，将 dry_run 设为 true；否则为 false。
- 若用户明确说“不要替换基础库/不优化 BOM”，将 allow_bom_optimization 设为 false。
- 仅在用户明确提到禁止改动某位号或网络时才加入 locked_components / locked_nets。
"""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_msg},
    ]


def build_plan_messages(
    user_prompt: str,
    intent_dict: dict[str, Any],
    audit_summary: dict[str, Any],
    candidate_ops: list[dict[str, Any]],
    learned_specs: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Build Stage 2 prompt messages for LLM semantic engineering review & ECO approval."""
    specs_block = ""
    if learned_specs:
        specs_block = (
            "\n本次现场从芯片数据手册学习到的规格知识卡（附原文证据）：\n"
            f"{json.dumps(learned_specs, ensure_ascii=False, indent=2)}\n"
        )

    user_msg = f"""[STAGE_PLAN]
确定性规则内核（R1–R6）已完成原理图体检，并预编译了候选自动 ECO 清单。
请以资深硬件工程师视角审核以下证据，结合用户指令中的语义偏好与安全边界，决定批准或拒绝哪些合法候选 ECO，并对不可自动修复的冲突/保护项给出专业权衡建议。

用户原始指令：
\"\"\"{user_prompt}\"\"\"

已解析任务意图与锁定约束：
{json.dumps(intent_dict, ensure_ascii=False, indent=2)}
{specs_block}
确定性体检摘要（包含已识别缺陷、已锁定项与保护拦截项）：
{json.dumps(audit_summary, ensure_ascii=False, indent=2)}

候选自动 ECO 操作白名单（仅可从下列 op_id 中批准；若下方为空数组 [] 则 approved_op_ids 必须为 []）：
{json.dumps(candidate_ops, ensure_ascii=False, indent=2)}

请严格输出如下 JSON 对象：
{{
  "approved_op_ids": ["仅从候选白名单中批准执行的 op_id，例如 ECO-01；无则 []"],
  "rejected_ops": [
    {{"op_id": "若结合用户语义意图主动拒绝某候选填其 op_id", "reason": "拒绝原因"}}
  ],
  "engineering_diagnosis": "用简明专业中文总结核心电路隐患与根因（引用具体位号、网络、手册依据与计算数据）",
  "manual_tradeoff_advice": ["针对不可自动修复或被保护拦截的高风险项（如跨压域、LDO 压差、精密电阻）给出逐条工程权衡建议；无则为空数组 []"]
}}
"""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_msg},
    ]


def build_summary_messages(
    user_prompt: str,
    decision_dict: dict[str, Any],
    eco_summary: dict[str, Any],
) -> list[dict[str, str]]:
    """Build Stage 3 prompt messages for final Chinese engineering delivery summary."""
    user_msg = f"""[STAGE_SUMMARY]
事务级 ECO 执行与四重质量闸门复验已完成。请基于下方真实运行结果，向硬件工程师输出一份简明、客观、可核验的中文交付结论（200–400 字以内，不要虚构未发生的修改）。

用户原始指令：
\"\"\"{user_prompt}\"\"\"

规划与权衡要点：
{json.dumps(decision_dict, ensure_ascii=False, indent=2)}

事务级执行与四重质量闸门结果：
{json.dumps(eco_summary, ensure_ascii=False, indent=2)}

请按以下三点简洁输出中文结论：
1. 本次实际执行的改版与量化改善（含如有数据手册学习依据，或 NO_OP / ROLLED_BACK 状态说明）；
2. 四重质量闸门（增量 DRC / 多页重叠 / 锁定网表不变性 / format validate）及快照 SHA-256 核验结论；
3. 仍需工程师人工复核或权衡的残留项。
"""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_msg},
    ]
