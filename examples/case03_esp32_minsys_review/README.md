# Case 03 · ESP32-S3 最小系统（条件变更 + 锁定约束增量改版）

本工程为可直接在 **嘉立创 EDA 专业版（v4.1.118+）** 中打开编辑的标准 `.eprj3` 文件夹工程，用于验收 `SchGuard-AI` 在**用户施加器件/网络锁定约束**下的增量改版与非目标网表不变性守卫。

## 工程组成（全部采用真实立创系统库器件）

| 位号 | 型号 / 规格 | 立创编号 | 预设工程故障 / 约束 |
| :--- | :--- | :--- | :--- |
| `U1` | ESP32-S3-WROOM-1-N16R8 | `C2913202` | `EN` (`MCU_EN`) 缺失 10kΩ 上拉与 RC 滤波；`IO0` 悬空；`TXD0` 错连 `UART_BAD_TX` |
| `U2` | CH340G | `C14267` | `TXD` 也连至 `UART_BAD_TX`（形成 TX-TX 直连冲突） |
| `R10` | 10kΩ ±1% 0603 (Extended Part) | `C98220` | 接 `3V3` ↔ `LED_NET`；**演示用户通过 `--lock-component R10 --lock-net LED_NET` 锁定禁止改动** |
| `R11` | 1kΩ ±1% 0603 (Extended Part) | `C22548` | 未锁定，自动原地替换为基础库 `C21190` |

## 一键复现命令

```bash
# 1. 带锁定约束体检
schguard check examples/case03_esp32_minsys_review --lock-component R10 --lock-net LED_NET

# 2. 带锁定约束执行事务级自动 ECO
schguard fix examples/case03_esp32_minsys_review --lock-component R10 --lock-net LED_NET
```

## 预期验收结果

- 自动为 `MCU_EN` 补全 10kΩ 基础库上拉（`C25804`）与 100nF 对地复位电容（`C14663`）；
- 自动将未锁定的 `R11` 原地替换为基础库 `C21190`；
- 锁定的 `R10` 保持原 LCSC 编号 `C98220` 与 `LED_NET` 连接 0 变更（经 `G3_NETLIST` 闸门强校验通过）；
- `R2_UART_TX_TO_TX` 与 `R6_MCU_BOOT_FLOATING` 保留诊断报告供人工复核。
