# Case 06 · 未知宽压 Buck（LMR33630）按需读手册与 5V 反馈修正

本工程为可直接在 **嘉立创 EDA 专业版（v4.1.118+）** 中打开编辑的标准 `.eprj3` 文件夹工程，作为 `case05` 之外的第二颗**非内置字典**真实芯片测试样例，验证 `SchGuard-AI` 在面对不同基准电压（$V_{\text{FB}} = 1.000\text{V}$）、不同目标电源轨（`5V`）及**上分压电阻替换**分支时的按需手册学习与事务级改版闭环。

## 真实工程故事

工程师在 `12V -> 5V` 工业电源级选用 TI **`LMR33630ADDA`**（`C2866787`，3.8V~36V 3A 同步 Buck），但沿用了老方案的 `100kΩ / 12kΩ` 反馈分压，忽略了 `LMR33630` 的内部反馈基准电压为 **$V_{\text{FB}} = 1.000\text{V}$**：
- 若错误假设 $V_{\text{ref}} = 0.6\text{V}$：误判输出为 $0.6 \times (1 + 100/12) = 5.6\text{V}$ 而严重低估风险；
- 真实芯片 $V_{\text{FB}} = 1.000\text{V}$：实际输出高达 **$1.000 \times (1 + 100/12) = 9.333\text{V}$**（超 `5V` 标称值 **`+86.7%`**），上电将直接击穿后级 5V 器件！

## 工程组成（全部采用真实立创系统库器件）

| 位号 | 型号 / 规格 | 立创编号 | 预设工程故障 / 规格依据 |
| :--- | :--- | :--- | :--- |
| `U1` | `LMR33630ADDA` (TI 3.8V~36V 3A Buck) | `C2866787` | **未收录在内置静态字典**；随工程附带 TI 官方手册关键页 `datasheets/LMR33630_datasheet_excerpt.pdf` |
| `R1` | 100kΩ ±1% 0603 (上分压 $R_{\text{top}}$) | `C25803` | Basic Part；与 `R2=12kΩ` 构成 $9.33\text{V}$ 严重过压 |
| `R2` | 12kΩ ±1% 0603 (下分压 $R_{\text{bot}}$) | `C22790` | Basic Part；保持不变 |
| `C1` | 10uF 0603 输出滤波电容 | `C19702` | Basic Part；已正常配置 |

## 一键复现命令

```bash
# 1. 纯离线/静态规则体检：绝不盲猜 Vref，安全发出 R3_DCDC_VREF_UNKNOWN
schguard check examples/case06_lmr33630_datasheet

# 2. 运行 AI Agent：读取 TI 官方手册切片学出 VFB=1.000V 并精确修复 R1
schguard agent examples/case06_lmr33630_datasheet \
  --output-dir .tmp_case06_fixed \
  --vendor deepseek --model deepseek-chat \
  --prompt "请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算 5V 电源反馈分压并自动修复全部可安全修复的电路问题。"
```

## 预期验收结果

- **不盲猜底线**：首次扫描检出 `R3_DCDC_VREF_UNKNOWN`（`INFO`，`auto_fixable=false`）；
- **L3 按需读手册学习**：自动从 `LMR33630_datasheet_excerpt.pdf` 抽取 `ChipSpecCard(vref_v=1.0)` 并通过逐字引证与数值绑定校验；
- **精确单电阻修复**：重跑确定性核算检出 `9.333V (+86.7%)` 严重过压，将上分压电阻 `R1` 原地替换为 `47kΩ` 基础库电阻（`C25819`），输出精准收敛至 **`4.917V (-1.67%)`**；
- 四重闸门全部 `PASS`，`status = COMMITTED`。
