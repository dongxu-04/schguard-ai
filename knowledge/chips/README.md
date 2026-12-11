# knowledge/chips — 芯片知识卡

本目录存放 `ChipSpecCard` 知识卡，每张卡是一个 JSON 文件。体检命令和 `schguard agent` 运行时都会加载本目录下的全部 `*.json`，以及工程目录下的 `.schguard_cache/chips`（加载位置见 `src/schguard/cli.py` 的 `_build_knowledge_store` 和 `src/schguard/agent/loop.py`）。运行 `schguard learn <数据手册> --mpn <型号> --cache-dir knowledge/chips` 可以生成一张卡。

## 文件名与匹配

文件名是立创商城编号或型号的小写形式，由 `sanitize_chip_key` 生成，例如 `c41312.json`、`tps54332ddar.json`。加载时按卡片里的 `lcsc_id` 和 `mpn` 匹配原理图上的器件，与文件名无关。

## 数值的取值顺序

器件的规格由 `ChipKnowledgeStore.resolve_spec` 逐字段合成，后面的来源会覆盖前面的来源已经给出的值：

1. 原理图器件属性：人工标注的 `Vref`、`VREF` 或 `FB_Vref`，以及立创商城参数（`Voltage - Supply`、`Voltage Dropout`、`Output Voltage`）。
2. 本目录或工程缓存里的知识卡。
3. 内置表（`CURATED_DCDC_VREF`、`CURATED_LDO_DROPOUT`、`CURATED_MCU_SPECS`），只补仍然为空的字段。

报告里的“来源”按字段注明实际提供该数值的那一层，例如压差取自内置表而供电范围取自立创参数时，两条发现分别写“内置资料”和“LCSC 参数”。注意：知识卡里有 Vref 时，它同样会覆盖原理图上人工标注的 Vref。

## 卡片字段

字段与 `schguard.core.knowledge.ChipSpecCard` 一致，电压类字段的单位都是伏特（V）。

| 字段 | 类型 | 单位 | 含义 |
| :--- | :--- | :--- | :--- |
| `mpn` | 字符串 | - | 芯片型号 |
| `lcsc_id` | 字符串 | - | 立创商城编号，没有则留空 |
| `vref_v` | 数值或 null | V | 反馈基准电压（VREF、VFB 或参考电压）的典型值 |
| `vref_formula` | 字符串 | - | 手册给出的输出电压计算公式 |
| `vin_min_v` | 数值或 null | V | 推荐工作输入电压范围的下限 |
| `vin_max_v` | 数值或 null | V | 推荐工作输入电压范围的上限 |
| `dropout_v` | 数值或 null | V | 稳压器的最小压差 |
| `output_voltage_v` | 数值或 null | V | 固定输出电压；输出可调时为 null |
| `io_5v_tolerant` | true、false 或 null | - | IO 引脚是否耐 5 V |
| `reset_pin` | 字符串 | - | 复位引脚的名称 |
| `reset_needs_external_pullup` | true、false 或 null | - | 复位引脚是否需要外部上拉 |
| `boot_pins` | 字符串数组 | - | 启动模式选择引脚的名称 |
| `special_pin_notes` | 字符串数组 | - | 关键外围电路或引脚约束 |
| `evidence` | 对象数组 | - | 引文列表，字段见下表 |
| `verification_notes` | 字符串数组 | - | 因缺少引文支撑而被置空的字段及原因 |

每条 `evidence` 引文包含：

| 字段 | 类型 | 含义 |
| :--- | :--- | :--- |
| `source` | 字符串 | 资料来源，取值见“来源代码” |
| `page` | 整数或 null | 引文所在的手册页码 |
| `quote` | 字符串 | 手册原文的逐字摘录 |
| `field` | 字符串或 null | 这条引文支撑的字段名；支撑多个字段时用逗号分隔。`ChipSpecCard.source_for` 据此判断某个字段的来源，没有填写时按第一张引文的来源计 |
| `verified` | true、false 或 null | 引文是否已在提供给模型的手册切片中核对到 |
| `match` | `exact`、`fuzzy`、`page_fixed` 或 null | 引文是怎样核对到的：逐字一致；允许断行和表格错位的近似一致；在其他页找到并更正了页码 |

## 引证要求

1. 每个数值字段都必须能在某条引文的 `quote` 里找到相同的数值。数值按单位换算后比较，`0.8 V`、`0.800 V` 和 `800 mV` 视为相同。
2. `quote` 必须是手册原文的逐字摘录，不得改写或拼接。
3. 由 `schguard learn` 或 Agent 生成的卡片只保留核对到的引文；模型给出、但在手册切片中找不到出处的数值会被置空，并记入 `verification_notes`。
4. 手工维护的卡片可以不填 `verified` 和 `match`，但数值同样必须能追溯到引文。
5. 内置表（`CURATED_DCDC_VREF`、`CURATED_LDO_DROPOUT`、`CURATED_MCU_SPECS`）的数值没有逐条标注手册文档编号和页码。报告中把它们的来源显示为“内置资料”，它们不属于带引证的数据手册知识。

## 来源代码

| `source` | 报告中的名称 | 含义 |
| :--- | :--- | :--- |
| `datasheet_pdf` | 数据手册 PDF | 从 PDF 手册的切片中抽取 |
| `datasheet_text` | 数据手册文本 | 从文本或 Markdown 手册中抽取 |
| `curated_verified` | 内置资料 | 程序内置的核对表 |
| `esch2_lcsc_attr` | LCSC 参数 | 原理图器件属性中携带的立创商城参数 |
| `esch2_explicit_attr` | 原理图标注 | 原理图器件属性中人工填写的 Vref |
| `unknown` | 来源未知 | 卡片没有任何引文，数值无从追溯；这种卡片不应提交到本目录 |
