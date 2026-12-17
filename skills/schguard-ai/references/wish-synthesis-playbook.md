# Wish-to-Verified-Schematic Playbook (Mode C)

配套 `SKILL.md` 的 Mode C 使用。原则：**宿主 LLM 负责与用户沟通并起草 `BoardSynthesisSpec`；`schguard` 负责真实器件默认值、离线预检裁判、引脚契约、选型摘要和最终 5 重闸门验真。**

## 1. 宿主模式 vs 独立 CLI 模式

| 场景 | 推荐命令 | 说明 |
| --- | --- | --- |
| 宿主 Agent（OpenCode/Claude Code/Cursor 等）从零合成 | `schguard synth --spec <scratch>/board_spec.json --preflight-only --json` → `schguard synth --spec <scratch>/board_spec.json --output-dir <dir> --json` | 宿主用自己的 `question` 工具问用户，不要嵌套调用 `--prompt` 的二次 LLM |
| 宿主 Agent 增量附着已打开本地 `.eprj3` | `schguard synth --attach --new-page "3.3V电源模块" --spec <scratch>/power_spec.json --json` | 新模块复用既有电源轨/地网络与位号；显式页名建议用中文内容总结 |
| 终端用户直接自然语言许愿 | `schguard synth --prompt "..." --output-dir <dir>` | TTY 下默认开启有上限的多轮澄清（`--interview`），结束展示选型确认单 |
| 终端非交互默认收敛 | `schguard synth --prompt "..." --preflight-only --accept-defaults --json` | 直接要求模型采用推荐默认值收敛；适合脚本/CI |
| 终端关闭澄清 | `schguard synth --prompt "..." --no-interview ...` | 保持旧的一次性规划行为 |
| 查看支持的块/默认器件/参数 | `schguard synth --list-blocks --json` | 不要凭空臆造 block kind 或参数 |
| 陌生芯片规格佐证 | `schguard datasheet fetch <LCSC_ID> [--json]` | 读官方数据手册后再写 Vref/引脚/电气极限 |

> 宿主模式下 `--interview` 与 `--json` 互斥；`--interview`/`--accept-defaults` 仅用于 `--prompt` 自然语言模式。

## 2. Spec ↔ Preflight Oracle 主循环

1. **先起草最小可行 spec**：只写功能块、电源轨、主器件 `primary_lcsc`/`part_query` 和关键参数；禁止坐标、导线点、包围盒。
2. **每轮调用离线预检**：
   ```bash
   schguard synth --spec <scratch>/board_spec.json --preflight-only --json
   ```
3. **按顺序读取返回字段**：
   - `feasible`：是否可编译；
   - `refusal_reasons[]`：`code` + `detail` + `alternatives`（≤3 个可行替代方案）；
   - `auto_completions[]`：预检自动注入/补全的决策，必须向用户如实披露；
   - `normalized_spec`：规范化后的实际方案（含自动补全的电源块、电压轨等）；
   - `selection_summary[]`：按 `normalized_spec` 生成的规范主器件摘要（`block_id` / `kind` / `primary_lcsc` / `part_query` / `mpn` / `key_params`），确认单以它为准。
4. **根据结果分支**：
   - `feasible=false` → 把 `refusal_reasons[].alternatives` 变成下一轮问题选项；
   - `feasible=true` 但有关键架构/主器件歧义 → 向用户提少量选择题；
   - `feasible=true` 且关键选型已确认/用户委托默认 → 生成选型确认单，用户确认后生成最终 spec 并合成。

## 3. 何时提问 / 何时不要提问

**应该提问**（每轮最多 3 题；每题 2~4 个具体选项、恰好一个推荐默认项、附影响说明）：

- 多个可行方案会改变架构或主器件：供电来源与电压/电流（USB-C 5V / DC 12V/24V / 电池）、LDO vs Buck 及型号（AMS1117-3.3 / SY8113BADC / LMR33630）、MCU 平台（ESP32-S3 / STM32F103）、USB-UART 桥（CH340C / CH340G）、特殊外设 IC、接口/连接器数量、新建工程还是 `--attach` 增量。
- 关键参数缺失且无法安全默认：负载电流、充电电流、目标输出电压、输入电压范围、是否有峰值/瞬态负载。
- 预检 `REFUSED` 需要用户在多个 `alternatives` 之间选择，或用户指定了陌生/未验证型号。

**不要提问**：

- 后端可安全用验证过的默认值补齐的项；用户已说“全部按推荐/默认/你定”；
- 已回答过的问题或等价问题；
- 坐标、布局、连线、网络命名、普通被动阻容的具体 LCSC 料号（确定性 Basic Part 选型器负责）；
- 用户已给出完整明确选型与参数：直接预检验证 + 展示确认单，不要多此一举再问。

**停止条件**：`feasible=true` 且关键选型已确认；或用户委托默认；或约 4 轮上限。到达上限仍未可行时，按结构化拒答停止，不硬造方案。

## 4. 常见预检拒答 → 下一轮问题方向

| `code` | 含义 | 常用追问/修复方向 |
| --- | --- | --- |
| `LDO_VOLTAGE_INVERSION` | 输入 ≤ 输出，无法升压 | 改用 Buck、提高输入轨、换拓扑 |
| `PART_OVERVOLTAGE` | 所选 LDO/器件输入超压（如 24V 进 AMS1117） | 改 Buck（>16V 自动路由 LMR33630 `C2866787`）/ 换高压 LDO / 降低输入 |
| `LDO_DROPOUT_INSUFFICIENT` | 压差 < LDO 最小压差 | 换低压差 LDO / 提高输入 / 改 Buck |
| `LDO_THERMAL_RISK` | 线性耗散过大 | 改 Buck / 降负载电流 / 换大封装并核算热阻 |
| `SYNTH_BUCK_INDUCTOR_REQUIRED` | `add_inductor=false` 直通短路 | 移除该参数或指定 `inductor_lcsc` |
| `BUCK_UNDERVOLTAGE` / `BUCK_OVERVOLTAGE` | Buck 超出输入范围 | 更换对应耐压/低压 Buck 或调整输入轨 |
| `BUCK_VOUT_IMPOSSIBLE` / `BUCK_FEEDBACK_IMPOSSIBLE` | 输出 ≥ 输入或输出 ≤ Vref | 调整输入/输出电压或更换芯片 |
| `BRIDGE_SUPPLY_RANGE` | USB-UART 桥供电超出 3.0–5.5V | 改 3V3 逻辑域或 VBUS 5V |
| `MCU_OVERVOLTAGE` | 默认 MCU 供电超 3.6V | 补 3.3V 稳压器并把 `vdd_rail` 设为 3V3 |
| `CHARGER_INPUT_RANGE` / `CHARGER_CURRENT_EXCEEDS_MAX` | 充电输入超 4–8V 或电流 >1000mA | 改 5V 输入 / 降充电电流 |
| `MOSFET_VDS_EXCEEDED` | 负载轨超默认 NMOS 30V | 换高耐压 NMOS（显式 `primary_lcsc`）或降负载电压 |
| `BLOCK_PART_UNSPECIFIED` | `generic_ic_module` 未指定器件 | 补 `primary_lcsc` / `part_query` |

## 5. 选型确认单模板（必须来自 `normalized_spec` / `selection_summary`）

```text
选型确认单
┌────────────┬──────────────────┬──────────────────────────┬───────────────────────────┐
│ 模块       │ 功能块           │ 主器件 (LCSC / MPN)      │ 关键参数                  │
├────────────┼──────────────────┼──────────────────────────┼───────────────────────────┤
│ usbc_in    │ usbc_power_in    │ C2765186 (TYPE-C 16PIN…) │ vbus_rail=VBUS            │
│ ldo_3v3    │ ldo_regulator    │ C6186 (AMS1117-3.3)      │ vin=VBUS, vout=3V3, 3.3V  │
└────────────┴──────────────────┴──────────────────────────┴───────────────────────────┘
自动补全决策（来自 preflight.auto_completions）：
  • ...
采用的推荐默认/假设（未逐项询问）：
  • ...
预检结论：FEASIBLE
请确认按以上选型生成原理图，或直接输入需要修改的选型/参数。
```

用户确认后：
- 若其修改了选型/参数 → 更新 spec → **重新运行 `--preflight-only --json`** → 再展示新确认单；
- 若确认 → 落盘最终 spec（可用 `--save-spec`）→ 执行正式合成命令并检查 5 重闸门与预览产物。

## 6. 关键边界与 fail-closed 规则

- **禁止臆造**：不得编造 LCSC 编号、MPN、引脚编号、Vref、耐压/额定电流/功率；陌生器件先 `schguard datasheet fetch` 并读规格；查不到的额定参数标记“未验证/需用户确认”，不要声称安全。
- **引脚契约**：`pin_bindings` 键必须是真实符号引脚编号或精确引脚名，匹配失败会 `SYNTH_PIN_BINDING_UNMATCHED` 拒答；`no_connect` 声明有意悬空，其余未绑定引脚自动 no-connect 并在 Gate 3 全引脚审计。
- **5 重闸门**：`G1_DRC_GRID`、`G2_OVERLAP`、`G3_TOPOLOGY`（每个物理引脚网表同构）、`G4_FORMAT`、`G5_SCHGUARD_AUDIT`。提交报告必须全部 PASS，不可用口头描述替代。
- **输出预览**：网表/选型 Markdown 预览位于 `<输出目录同级>/.schguard_synth_previews_<工程名>/schematic_preview.md`，不改变工程摘要；合成报告含各页 `png_paths`。
- **增量模式**：`--attach --new-page ...` 仅支持本地 `.eprj3` 工程；新增模块复用既有电源轨命名、避免重复位号。
- **合成参数**：`extra_passives` 支持 `decoupling_cap` / `pull_up` / `pull_down` / `series_resistor` / `led_indicator` / `crystal`；LED 极性读取真实符号 A/K；模块分区放不下会 `SYNTH_BLOCK_ZONE_OVERFLOW` 拒绝，绝不静默裁剪。
- **图页/图框**：从零合成的每个图页离线克隆 A4 模板并校验 `sheet_size`（不匹配以 `SYNTH_PAGE_SIZE_MISMATCH` 拒绝，A3 暂无模板）；模块图框默认显示由 `kind` 派生的中文主标题（可用 `title_zh` 覆盖，`title` 作为副标题），并完整包住该模块全部器件。

## 7. 典型场景走查

1. **模糊许愿**：“做个 ESP32 小板” → 起草最小 spec（或先确认核心项）→ 用 `question` 问供电方式/是否需要 USB-UART/接口数量（带推荐项）→ 更新 spec → `--preflight-only --json` → 展示确认单 → 用户确认 → 正式合成。
2. **明确但不可行**：“24V 输入，用 AMS1117-3.3 给 3.3V/200mA” → 预检返回 `PART_OVERVOLTAGE` → 下一题选项：1) 改 Buck（推荐，LMR33630）/ 2) 换高压 LDO（需给 LCSC）/ 3) 降到 ≤15V 输入 → 用户选 Buck → 更新 spec → 预检通过 → 确认单。
3. **陌生 IC**：“用 TPS54332 做 12V→5V” → 先 `schguard datasheet fetch <LCSC_ID>`，读官方 Vref/引脚/耐压后写 spec，不靠记忆猜参数；若 `input` 不匹配预检，按其 alternatives 追问。
4. **用户委托默认**：“你看着办，都按推荐” → 停止提问，采用默认值起草 spec → `--preflight-only --json` 必须 `feasible=true` → 展示确认单+默认假设+自动补全 → 用户确认后合成。
5. **用户已给完整选型**：尽量不问，直接写 spec 并预检；如有拒答，用具体 alternatives 提问或说明不可行，不要硬生成。
