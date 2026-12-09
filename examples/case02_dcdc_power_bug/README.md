# Case 02 · DCDC 降压电源与 LDO 压差审查（定量计算 + 原地参数修正）

本工程为可直接在 **嘉立创 EDA 专业版（v4.1.118+）** 中打开编辑的标准 `.eprj3` 文件夹工程，用于验收 `SchGuard-AI` 的定量电路数学核算、原地改电阻值、补充去耦电容与 LDO 压差权衡拦截能力。

## 工程组成（全部采用真实立创系统库器件）

| 位号 | 型号 / 规格 | 立创编号 | 预设工程故障 |
| :--- | :--- | :--- | :--- |
| `U1` | SY8113BADC (同步 Buck, $V_{ref}=0.6\text{V}$) | `C78989` | 标称 `3V3` 轨反馈分压电阻配错；输出轨 `3V3` 缺失滤波电容 |
| `R1` | 100kΩ ±1% 0603 (上分压 $R_{top}$) | `C25803` | 与 $R_2=10\text{k}\Omega$ 组成 $V_{out} = 0.6 \times (1 + 100/10) = 6.60\text{V}$（误差 `+100%`） |
| `R2` | 10kΩ ±1% 0603 (下分压 $R_{bot}$) | `C25804` | 正常下分压电阻，改版时保持不变 |
| `U2` | AMS1117-3.3 (最小压差 ~1.1V) | `C6186` | `VBAT` (3.7V) → `3V3_AUX` (3.3V) 压差仅 0.4V，无法稳压（人工权衡项） |

## 一键复现命令

```bash
# 1. 深度体检（输出定量误差推导与建议阻值）
schguard check examples/case02_dcdc_power_bug

# 2. 事务级自动 ECO 改版与复验
schguard fix examples/case02_dcdc_power_bug
```

## 预期验收结果

- `R3_DCDC_FB_DIVIDER_ERROR`（`CRITICAL`）：智能对比单改上/下分压阻值后，保持 `R1=100kΩ` 不变，自动将下分压电阻 `R2` 原地替换为 `22kΩ` 基础库电阻（`C31850`），输出由 `6.60V` 收敛至 `3.327V`（误差降至 **`+0.83%`**，严格满足 `3.30V ± 1%` 精度目标）；
- `R3_POWER_MISSING_DECOUPLING`（`WARNING`）：自动为 `3V3` 与 `3V3_AUX` 轨补充基础库滤波/去耦电容；
- `R3_LDO_DROPOUT_INSUFFICIENT`（`CRITICAL`，`auto_fixable=false`）：由 L1 `.esch2` 立创属性直接解析 `Voltage Dropout=1.1V`，安全拦截不盲改并保留工程权衡建议；
- 四重闸门全部 `PASS`，`status = COMMITTED`。
