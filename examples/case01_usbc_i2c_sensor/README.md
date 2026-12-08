# Case 01 · USB-C + I2C 传感器板（接口排雷 + 嘉立创基础库降本）

本工程为可直接在 **嘉立创 EDA 专业版（v4.1.118+）** 中打开编辑的标准 `.eprj3` 文件夹工程，用于验收 `SchGuard-AI` 的正常体检与自动改版闭环。

## 工程组成（全部采用真实立创商城系统库器件）

| 位号 | 型号 / 规格 | 立创编号 | 嘉立创贴片库类别 | 预设工程故障 |
| :--- | :--- | :--- | :--- | :--- |
| `J1` | TYPE-C 16PIN 2MD(073) | `C2765186` | Extended Part | `CC1` (`USB_CC1`) 与 `CC2` (`USB_CC2`) 漏接独立 5.1kΩ 下拉电阻；`VBUS` 未接 ESD/TVS 保护 |
| `U1` | AT24C256C-SSHL-T (I2C) | `C6482` | Extended Part | `I2C_SDA` 与 `I2C_SCL` 缺失上拉电阻 |
| `R1` | 10kΩ ±1% 0603 | `C98220` | **Extended Part** | 通用阻容误选扩展库，可等效替换为基础库 `C25804` |
| `R2` | 1kΩ ±1% 0603 | `C22548` | **Extended Part** | 通用阻容误选扩展库，可等效替换为基础库 |
| `C1` | 100nF ±10% 50V 0603 | `C1591` | **Extended Part** | 通用电容误选扩展库，可等效替换为基础库 `C14663` |

## 一键复现命令

```bash
# 1. 静态格式校验
schguard validate examples/case01_usbc_i2c_sensor/sch/Schematic1/P1.esch2

# 2. 全量 R1–R6 实机深度体检
schguard check examples/case01_usbc_i2c_sensor

# 3. 施加锁定约束体检（验证锁定项仅诊断、禁止自动 ECO）
schguard check examples/case01_usbc_i2c_sensor --lock-component R1 --lock-net I2C_SDA
```

## 预期体检结果

- `R1_USBC_CC_MISSING_PULLDOWN` × 2（`CRITICAL`，`auto_fixable=true`）
- `R1_USBC_VBUS_NO_PROTECTION` × 1（`INFO`）
- `R2_I2C_MISSING_PULLUP` × 2（`ERROR`，`auto_fixable=true`）
- `R5_BOM_EXTENDED_TO_BASIC` × 3（`WARNING`，`auto_fixable=true`，`R1`/`R2`/`C1` 共 3 种扩展库通用阻容可降本替换）
- 当传入 `--lock-component R1 --lock-net I2C_SDA` 时，`R1` 与 `I2C_SDA` 对应条目自动转为 `locked=true, auto_fixable=false`。
