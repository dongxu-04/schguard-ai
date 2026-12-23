# Case 07 · 许愿式原理图合成示例：STM32F103C8T6 最小系统板

本工程是由 `schguard synth` 从无坐标 `BoardSynthesisSpec`（`board_spec.json`）**从零自动合成**的 2 页 STM32F103C8T6 最小系统板案例，可直接在 **嘉立创 EDA 专业版（v4.1.118+）** 中打开编辑，也可用于复现：

- 自然语言/无坐标 spec → 真实 LCSC 器件选型 → 网格对齐落图 → 自动连线与打标 → **5 重确定性质量闸门**（DRC/零重叠/全引脚拓扑同构/官方格式校验/R1–R6 体检）的完整闭环；
- 合成器自动补齐所有器件具体值标签（如 `C5=100nF`、`C8/C9=22pF`、`U1=AMS1117-3.3`、`Y1=8MHz`），并在交付前展示/确认选型；
- 按每页实际内容自动生成中文页名总结（EDA 页签、工程索引、`.esch2` 文件名与标题栏“图页”一致），不使用 `P1/P2` 占位名；
- 绿色 LED（`D1`，`C9900005570`）与自动吸附基础库的 680Ω 限流电阻（`R6`，`C23228` Basic Part）从零即可通过 Gate 5，不需要 Auto-ECO 自愈。

## 工程组成

`board_spec.json` 共 6 个功能块、2 页图纸（A4 / 自动多页），最终合成 **25 颗器件、118 个物理引脚、82 条预期连接**：

| 功能块 (`block_id`) | 类型 (`kind`) | 主器件 / 选型 | 关键电路内容 | 所在图页（中文内容总结） |
| :--- | :--- | :--- | :--- | :--- |
| `usbc_in` | `usbc_power_in` | Type-C 16P `C2765186` | USB-C 5V 输入、CC1/CC2 5.1kΩ 下拉、VBUS 10uF 滤波 | `电源稳压、复位与接口` |
| `ldo_3v3` | `ldo_regulator` | `AMS1117-3.3` `C6186` | 5V → 3.3V LDO 及输入/输出 10uF + 100nF 去耦 | `电源稳压、复位与接口` |
| `mcu_core` | `mcu_core` | `STM32F103C8T6` `C8734` | 8MHz HSE 晶振 + 2×22pF、NRST RC、BOOT0/BOOT1 10kΩ 下拉、3V3 去耦、电源指示灯 | `STM32F103主控最小系统` |
| `reset_btn` | `button_bank` | `TS-1187A-B-A-B` `C318884` | NRST → GND 复位按键 | `电源稳压、复位与接口` |
| `swd_header` | `header_io` | 1x4P 2.54mm `C124378` | `3V3 / SWDIO / SWCLK / GND` 调试排针 | `电源稳压、复位与接口` |
| `uart_header` | `header_io` | 1x4P 2.54mm `C124378` | `3V3 / UART_TX / UART_RX / GND` 串口排针 | `电源稳压、复位与接口` |

主要电气网络：`VBUS`、`3V3`、`GND`、`NRST`、`BOOT0`、`BOOT1`、`OSC_IN`、`OSC_OUT`、`SWDIO`、`SWCLK`、`UART_TX`、`UART_RX`、`USB_CC1/2`、`MCU_CORE_LED_A`。

## 文件说明

| 路径 | 说明 |
| :--- | :--- |
| `board_spec.json` | 无坐标功能块规格（可直接供 `schguard synth --spec` 复现） |
| `specs/refusal_24v_ldo.json` | 坏需求离线拒答示例规格（24V 工业输入直进 AMS1117-3.3 → 超压 + 5.17W 过热拒答） |
| `specs/power_module_3v3.json` | 增量补页示例规格（USB-C 5V 输入 + AMS1117-3.3 电源模块，可附加至已打开的 A4 工程新图页） |
| `case07_stm32f103_minsys_synth.eprj3` | 已合成并通过 5 重闸门的标准 `.eprj3` 文件夹工程索引 |
| `sch/Schematic1/电源稳压、复位与接口.esch2` | 第 1 页原理图源文件（USB-C 输入、LDO、复位按键、SWD 与 UART 排针） |
| `sch/Schematic1/STM32F103主控最小系统.esch2` | 第 2 页原理图源文件（STM32F103C8T6 最小系统、8MHz 晶振与电源指示灯） |
| `previews/schematic_<中文页名>.png` | 2 页高清 PNG 预览图，文件名与中文页名一致 |
| `previews/schematic_preview.md` | 自动生成的选型清单、预期网表、质量闸门与备注 |

## 一键复现命令

```bash
# 1. 纯离线预检（零 EDA / 零网络）：可行性 + normalized_spec + selection_summary
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/board_spec.json \
  --preflight-only --json

# 2. 从零合成并通过 5 重闸门验真（输出到临时目录，不覆盖仓库示例）
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/board_spec.json \
  --output-dir .tmp_case07_stm32_min_sys --json

# 3. 对已提交示例工程直接做静态体检（可选）
schguard check examples/case07_stm32f103_minsys_synth --with-plan

# 4. 坏需求结构化拒答演示（零 EDA / 零网络：返回 REFUSED + PART_OVERVOLTAGE + LDO_THERMAL_RISK 5.17W）
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/specs/refusal_24v_ldo.json \
  --preflight-only

# 5. 增量补页规格离线预检（附着到已打开的 A4 工程可追加一页 3.3V 电源模块，已有图页 0 字节改动）
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/specs/power_module_3v3.json \
  --preflight-only
```

## 预期验收结果

- `status = COMMITTED`，共 2 页（`电源稳压、复位与接口` / `STM32F103主控最小系统`）、25 颗器件、82 条预期连接；
- 5 重质量闸门全部 `PASS`：
  - `G1_DRC_GRID`：增量 DRC 0 错误、0 离格；
  - `G2_OVERLAP`：多页器件零重叠、所有器件与路由包络均在图纸安全区及模块图框内、**网络标签遮挡 0 处**、**电源/地符号重叠 0 处**；
  - `G3_TOPOLOGY`：25 颗器件、118 个物理引脚与实读 JLCEDA 网表 **100% 同构**（0 虚连、0 短接、0 意外连接），**直接连线比例 20.7%（17/82 引脚）**；
  - `G4_FORMAT`：2 页中文名 `.esch2` 官方格式静态校验通过；
  - `G5_SCHGUARD_AUDIT`：`Critical/Error = 0`，`Auto-ECO = NO`（仅 1 条 info 级 `R1_USBC_VBUS_NO_PROTECTION` 提示，无 Error/Critical）；
- 器件与标注：`D1` 为真实绿色 LED（`C9900005570`），`R6` 为 680Ω 基础库电阻（`C23228`，Basic Part），`Y1` 显示简洁频率 `8MHz`；
- `previews/schematic_preview.md` 中的器件值标签完整显示：`C5=100nF`、`C8/C9=22pF`、`C10/C11=100nF`、`U1=AMS1117-3.3` 等；
- 合成输出包含每页 PNG 预览与 Markdown 网表预览，且不改变 `.eprj3` 工程摘要。

预览图：[电源稳压、复位与接口](previews/schematic_电源稳压、复位与接口.png) · [STM32F103主控最小系统](previews/schematic_STM32F103主控最小系统.png)
