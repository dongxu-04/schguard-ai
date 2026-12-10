# SchGuard-AI 工程改版（ECO）量化对照报告 · `case03_esp32_minsys_review`

- **事务状态**：`COMMITTED`
- **基线快照 SHA-256**：`bbb4d04357dfc335...`
- **最终状态 SHA-256**：`9c452e8e1e731e05...`
- **锁定约束**：器件 `['R10']` | 网络 `['LED_NET']`

## 一、改版前后量化指标对比

| 指标 | 改版前 (Before) | 改版后 (After) | 变化 |
| :--- | :---: | :---: | :---: |
| 严重 / 错误缺陷数 | 2 | 1 | -1 |
| 警告项数量 | 3 | 2 | -1 |
| 可自动修复残留项 | 2 | 0 | -2 |
| 嘉立创扩展库通用阻容种数 | 2 | 1 | -1 |
| 预估节省 SMT 扩展库换料费 | ¥0 | **¥20** | +¥20 |
| 原生 DRC ERROR | 0 | 0 | +0 |
| 疑似重叠器件数 | 0 | 0 | +0 |

## 二、四重确定性质量闸门复验

| 闸门 | 检验项 | 状态 | 详细证据 |
| :--- | :--- | :---: | :--- |
| `G1_DRC` | 原理图原生 DRC 增量零新增门禁 | PASS | DRC ERROR: 0 -> 0（新增 0 项） |
| `G2_OVERLAP` | 器件防重叠门禁（多页全检） | PASS | 疑似重叠器件: 0 -> 0 |
| `G3_NETLIST` | 锁定约束与原有连接不变性门禁 | PASS | 锁定器件(1)/锁定网络(1) 0 变更，原有 4 颗器件全部引脚连接 100% 完整保留。 |
| `G4_FORMAT_VALIDATE` | 官方 format validate 磁盘源码门禁 | PASS | P1.esch2: OK (1067 records) |

## 三、ECO 工程变更明细

| 编号 | 触发规则 | 动作类型 | 目标 | 状态 | 变更详情 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `ECO-01` | `R6_MCU_RESET_MISSING_PULLUP` | `add_reset_rc` | `MCU_EN` | **APPLIED** | 为复位网络 MCU_EN 补全 RC 上拉(3V3)与滤波(GND): R901, C901 |
| `ECO-02` | `R5_BOM_EXTENDED_TO_BASIC` | `replace_component` | `R11` | **APPLIED** | 原地无损替换 R11 (P1) -> 0603WAF1001T5E (C21190, Basic Part) |

## 四、保留项与人工权衡建议

- **[ERROR] ⚖️ 人工权衡 `R2_UART_TX_TO_TX`**：UART 疑似直连冲突：网络 UART_BAD_TX 同时连接多个 TX 引脚 (U1.TXD0, U2.TXD)
  - 拦截说明：UART 交叉互换需工程师确认哪一端命名基准正确及对应 RX 网络位置，严禁盲目重命名网络。
- **[WARNING] 🔒 已锁定 `R5_BOM_EXTENDED_TO_BASIC`**：通用扩展库物料 R10 (C98220, 10kΩ 0603) 可等效替换为嘉立创基础库
  - 拦截说明：命中用户锁定器件(R10)与锁定网络(LED_NET)约束，保留诊断但禁止自动修改。
- **[WARNING] ⚖️ 人工权衡 `R6_MCU_BOOT_FLOATING`**：MCU U1 (ESP32-S3) 启动引脚 IO0 悬空
