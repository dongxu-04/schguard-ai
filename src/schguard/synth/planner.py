"""Natural-language Wish-to-DSL planner translating user intent into coordinate-free BoardSynthesisSpec."""

from __future__ import annotations

import json
from typing import Any

from schguard.agent.providers import LlmClient, LlmResponse
from schguard.core.ir import SchematicIR

from .spec import BlockKind, BoardSynthesisSpec

_ALLOWED_KINDS = ", ".join(k.value for k in BlockKind)


def build_wish_spec_guide(
    *,
    project_name: str = "schguard_board",
    target_page: str = "",
) -> str:
    """Shared DSL conventions/schema hint reused by planner and the clarification interviewer."""
    schema_hint = {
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
                "page_hint": target_page,
                "primary_lcsc": "C2765186",
                "part_query": "TYPE-C 16P",
                "params": {"vbus_rail": "VBUS", "cc1_net": "USB_CC1", "cc2_net": "USB_CC2"},
                "pin_bindings": {},
                "extra_passives": [],
                "no_connect": [],
            }
        ],
    }
    return f"""可用的功能模块 `kind` 枚举：[{_ALLOWED_KINDS}]
分页说明：从零合成时 `page_hint` 可留空（省略或填 ""），编译器会按每页实际包含的功能块内容自动生成中文页名总结；
仅使用 `--new-page` 指定增量图页名时填写 `page_hint`。
各模块常用 `params` 约定：
- `usbc_power_in`: `{{"vbus_rail": "VBUS", "cc1_net": "USB_CC1", "cc2_net": "USB_CC2", "usb_dp_net": "USB_DP", "usb_dm_net": "USB_DM", "add_vbus_cap": true}}`
- `buck_regulator`: `{{"vin_rail": "12V"|"24V"|"VBUS", "vout_rail": "3V3"|"5V", "vout_v": 3.3, "fb_net": "BUCK_FB", "sw_net": "BUCK_SW", "bst_net": "BUCK_BST", "inductor_lcsc": "", "load_current_ma": 500}}`（同步 Buck 默认且必须经功率电感 SW->L->VOUT；24V 输入可留空 primary_lcsc 由预检自动路由 36V LMR33630）
- `ldo_regulator`: `{{"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3, "load_current_ma": 200}}`（仅用于低压差/小电流；压差不足会被拒答）
- `mcu_core`: `{{"vdd_rail": "3V3", "reset_net": "MCU_EN", "boot_net": "MCU_BOOT", "uart_tx_net": "MCU_UART_TX", "uart_rx_net": "MCU_UART_RX", "i2c_scl_net": "I2C_SCL", "i2c_sda_net": "I2C_SDA"}}`（I2C 自动从安全 GPIO 池分配，避让 Strapping/Flash/SWD）
- `usb_uart_bridge`: `{{"vdd_rail": "3V3", "usb_dp_net": "USB_DP", "usb_dm_net": "USB_DM", "mcu_tx_net": "MCU_UART_TX", "mcu_rx_net": "MCU_UART_RX"}}`（默认 CH340C 免晶振；CH340G 自动补 12MHz 晶振 + 2x22pF 并正确处理 V3/R232）
- `i2c_peripheral`: `{{"vdd_rail": "3V3", "scl_net": "I2C_SCL", "sda_net": "I2C_SDA", "add_pullups": true, "pullup_ohms": 4700}}`
- `generic_ic_module`: `{{"vdd_rail": "3V3"}}` + `pin_bindings` 映射引脚名到网络名
- `header_io`: `{{"signals": ["3V3", "GND", "I2C_SCL", "I2C_SDA"]}}`
- `liion_charger`: `{{"vin_rail": "VBUS", "bat_net": "VBAT", "charge_current_ma": 500}}`（TP4056，自动生成 PROG 电阻与 VIN/BAT 10uF）
- `mosfet_driver`: `{{"control_net": "MCU_CTRL", "drain_net": "LOAD_NEG", "source_net": "GND", "gate_resistor_ohms": 100, "pulldown_ohms": 10000, "add_flyback": false, "load_rail": "12V"}}`
- `button_bank`: `{{"buttons": [{{"signal_net": "BTN1"}}], "add_pullup": true, "add_debounce_cap": true}}`（4 脚轻触开关自动同极短接保护）
- `custom_subcircuit`: `{{"sub_parts": [{{"ref": "U1", "lcsc": "C123"}}], "nets": [{{"name": "VCC", "pins": ["U1.1", "U1.2"]}}]}}`（坐标自由小网表；未列引脚自动 no_connect）

引脚级约束：
- `pin_bindings` 的键必须是真实符号引脚编号或精确引脚名；任何无法匹配的键会导致 `SYNTH_PIN_BINDING_UNMATCHED` 拒答。
- `no_connect` 所列引脚会被断言必须悬空；其余未绑定引脚自动声明为 no_connect，并在 Gate 3 全引脚审计中校验无杂散网络。
- `extra_passives` 支持 `decoupling_cap` / `pull_up` / `pull_down` / `series_resistor` / `led_indicator` / `crystal`；LED 极性读取真实符号 A/K，绝不盲猜。

严格按照以下 JSON Schema 结构输出（禁止额外字段、禁止坐标）：
{json.dumps(schema_hint, ensure_ascii=False, indent=2)}"""


def build_wish_plan_messages(
    prompt: str,
    *,
    existing_ir: SchematicIR | None = None,
    project_name: str = "schguard_board",
    target_page: str = "",
) -> list[dict[str, str]]:
    """Build strict coordinate-free prompt for converting a natural-language hardware wish into DSL."""
    existing_ctx = ""
    if existing_ir is not None:
        rails = sorted(
            f"{n.name}({n.inferred_voltage}V)" if n.inferred_voltage is not None else n.name
            for n in existing_ir.nets.values()
            if n.is_power or n.is_ground
        )
        designators = sorted(c.designator for c in existing_ir.components)
        existing_ctx = (
            "\n当前已打开工程上下文（增量添加模式，新增模块请复用既有电源轨和地网络命名，不要重复已有位号）：\n"
            f"- 既有电源/地网络: {', '.join(rails[:20]) or 'GND'}\n"
            f"- 已有器件数量: {len(designators)}（样例位号: {', '.join(designators[:15])}）\n"
        )
        if target_page:
            existing_ctx += f"- 目标新图页提示: {target_page}\n"

    sys_msg = (
        "你是 SchGuard-AI 硬件架构编译器前端。你的唯一任务是将用户的自然语言硬件需求，"
        "精确翻译为严格合法、完全不含坐标（禁止出现 x/y/wire 等几何字段）的 `BoardSynthesisSpec` JSON。\n"
        "核心工程铁律：\n"
        "1. 严禁输出任何绝对坐标、导线点或包围盒；所有布局、引脚网格对齐与连线均由后端确定性编译器完成。\n"
        "2. 优先使用嘉立创常见可买器件（若未确定精确 LCSC 编号，可将 primary_lcsc 留空并填写准确的 part_query）。\n"
        "3. 电源树必须物理自洽：如 VBUS(5V) -> 3V3(3.3V) 需匹配压差或采用同步 Buck；"
        "3.3V MCU 与 USB-UART 桥接芯片统一工作在 3V3 域避免跨压域直连，UART TX/RX 由后端自动交叉防呆。\n"
        "4. 只输出一个合法 JSON 对象，不要输出任何 Markdown 解释文字。"
    )

    user_msg = f"""[STAGE_SYNTH_WISH_PLAN]
用户许愿需求：
\"\"\"
{prompt.strip()}
\"\"\"
{existing_ctx}
{build_wish_spec_guide(project_name=project_name, target_page=target_page)}
"""
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg},
    ]


def plan_board_from_wish(
    prompt: str,
    llm_client: LlmClient,
    *,
    existing_ir: SchematicIR | None = None,
    project_name: str = "schguard_board",
    target_page: str = "",
) -> tuple[BoardSynthesisSpec, LlmResponse]:
    """Use an LLM to compile a natural-language hardware wish into a validated BoardSynthesisSpec."""
    messages = build_wish_plan_messages(
        prompt,
        existing_ir=existing_ir,
        project_name=project_name,
        target_page=target_page,
    )
    spec, resp = llm_client.complete_structured(messages, BoardSynthesisSpec, max_retries=2)
    return spec, resp


def load_spec_file(path_or_text: str | Any) -> BoardSynthesisSpec:
    """Load a BoardSynthesisSpec from a `.json` or `.yaml`/`.yml` file path."""
    from pathlib import Path

    import yaml

    p = Path(path_or_text)
    raw_text = p.read_text(encoding="utf-8")
    if p.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.safe_load(raw_text)
    else:
        data = json.loads(raw_text)
    return BoardSynthesisSpec.model_validate(data)
