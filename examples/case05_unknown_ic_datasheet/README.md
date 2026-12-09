# Case 05 · 未知芯片按需学习数据手册 PDF 与精确改版（Neuro-Symbolic 闭环）

本工程为可直接在 **嘉立创 EDA 专业版（v4.1.118+）** 中打开编辑的标准 `.eprj3` 文件夹工程，用于验收 `SchGuard-AI` 的核心差异化能力：**面对内置字典未收录的未知芯片，拒绝盲猜参数，先按需阅读本地数据手册 PDF 抽取带原文引证的 `ChipSpecCard`，再驱动确定性数学内核精确修复分压。**

## 真实工程故事

工程师从 `SY8113`（$V_{\text{ref}} = 0.6\text{V}$）方案直接照搬 `47kΩ / 10kΩ` 反馈分压电阻到 TI **`TPS54332DDAR`**（`C41312`），忽略了 `TPS54332` 的官方基准电压为 **$V_{\text{ref}} = 0.800\text{V}$**：
- 若错误假设 $V_{\text{ref}} = 0.6\text{V}$：误以为输出是 $0.6 \times (1 + 47/10) = 3.42\text{V}$ 而漏报！
- 真实芯片 $V_{\text{ref}} = 0.800\text{V}$：实际输出高达 **$0.800 \times (1 + 47/10) = 4.56\text{V}$**（超 3.3V 标称值 **`+38.2%`**），上电即烧毁后级 3.3V 芯片！

## 工程组成（全部采用真实立创系统库器件）

| 位号 | 型号 / 规格 | 立创编号 | 预设工程故障 / 规格依据 |
| :--- | :--- | :--- | :--- |
| `U1` | `TPS54332DDAR` (TI 3.5V~28V Buck) | `C41312` | **未收录在内置静态字典**；随工程附带 `datasheets/TPS54332_datasheet_excerpt.pdf` |
| `R1` | 47kΩ ±1% 0603 (上分压 $R_{\text{top}}$) | `C25819` | Basic Part；保持不变 |
| `R2` | 10kΩ ±1% 0603 (下分压 $R_{\text{bot}}$) | `C25804` | 与 `R1=47kΩ` 构成 $4.56\text{V}$ 严重过压隐患 |
| `C1` | 10uF 0603 输出滤波电容 | `C19702` | Basic Part；已正常配置 |

## 一键复现命令

```bash
# 1. 纯离线/静态规则体检：确认系统绝不盲猜 Vref=0.6V，安全发出 R3_DCDC_VREF_UNKNOWN 提示
schguard check examples/case05_unknown_ic_datasheet

# 2. 运行 AI Agent：自动读取 datasheets/TPS54332_datasheet_excerpt.pdf 学出 Vref=0.800V 并精确修复
schguard agent examples/case05_unknown_ic_datasheet \
  --output-dir .tmp_case05_fixed \
  --vendor deepseek --model deepseek-chat \
  --prompt "请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算电源反馈分压并自动修复问题。"
```

## 预期验收结果

- **不盲猜安全底线**：首次扫描检出 `R3_DCDC_VREF_UNKNOWN`（`INFO`，`auto_fixable=false`）；
- **L3 按需读手册学习**：Agent 自动切片读取 `TPS54332_datasheet_excerpt.pdf`，抽取 `ChipSpecCard(vref_v=0.8)` 并附带页码与原文逐字引证（`"VSENSE Reference Voltage (VREF): Typ 0.800 V"`）；
- **精确单电阻修复**：重跑确定性核算检出 `4.56V (+38.2%)` 严重过压，将 `R2` 原地替换为 `15kΩ` 基础库电阻（`C22809`），输出精准收敛至 **`3.307V (+0.20%)`**；
- 四重闸门全部 `PASS`，`status = COMMITTED`。
