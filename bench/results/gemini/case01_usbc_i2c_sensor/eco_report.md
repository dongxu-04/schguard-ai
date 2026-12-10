# SchGuard-AI 工程改版（ECO）量化对照报告 · `case01_usbc_i2c_sensor`

- **事务状态**：`COMMITTED`
- **基线快照 SHA-256**：`5eea378ebfc208e7...`
- **最终状态 SHA-256**：`212157466666158f...`

## 一、改版前后量化指标对比

| 指标 | 改版前 (Before) | 改版后 (After) | 变化 |
| :--- | :---: | :---: | :---: |
| 严重 / 错误缺陷数 | 4 | 0 | -4 |
| 警告项数量 | 3 | 0 | -3 |
| 可自动修复残留项 | 7 | 0 | -7 |
| 嘉立创扩展库通用阻容种数 | 3 | 0 | -3 |
| 预估节省 SMT 扩展库换料费 | ¥0 | **¥60** | +¥60 |
| 原生 DRC ERROR | 0 | 0 | +0 |
| 疑似重叠器件数 | 0 | 0 | +0 |

## 二、四重确定性质量闸门复验

| 闸门 | 检验项 | 状态 | 详细证据 |
| :--- | :--- | :---: | :--- |
| `G1_DRC` | 原理图原生 DRC 增量零新增门禁 | PASS | DRC ERROR: 0 -> 0（新增 0 项） |
| `G2_OVERLAP` | 器件防重叠门禁（多页全检） | PASS | 疑似重叠器件: 0 -> 0 |
| `G3_NETLIST` | 锁定约束与原有连接不变性门禁 | PASS | 锁定器件(0)/锁定网络(0) 0 变更，原有 5 颗器件全部引脚连接 100% 完整保留。 |
| `G4_FORMAT_VALIDATE` | 官方 format validate 磁盘源码门禁 | PASS | P1.esch2: OK (1167 records) |

## 三、ECO 工程变更明细

| 编号 | 触发规则 | 动作类型 | 目标 | 状态 | 变更详情 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `ECO-01` | `R1_USBC_CC_MISSING_PULLDOWN` | `add_pull_resistor` | `USB_CC1` | **APPLIED** | 新增基础库电阻 R901 (5.1kΩ, C23186) 连接 USB_CC1 <-> GND @ (200,160) |
| `ECO-02` | `R1_USBC_CC_MISSING_PULLDOWN` | `add_pull_resistor` | `USB_CC2` | **APPLIED** | 新增基础库电阻 R902 (5.1kΩ, C23186) 连接 USB_CC2 <-> GND @ (330,160) |
| `ECO-03` | `R2_I2C_MISSING_PULLUP` | `add_pull_resistor` | `I2C_SCL` | **APPLIED** | 新增基础库电阻 R903 (4.7kΩ, C23162) 连接 I2C_SCL <-> 3V3 @ (460,160) |
| `ECO-04` | `R2_I2C_MISSING_PULLUP` | `add_pull_resistor` | `I2C_SDA` | **APPLIED** | 新增基础库电阻 R904 (4.7kΩ, C23162) 连接 I2C_SDA <-> 3V3 @ (590,160) |
| `ECO-05` | `R5_BOM_EXTENDED_TO_BASIC` | `replace_component` | `R1` | **APPLIED** | 原地无损替换 R1 (P1) -> 0603WAF1002T5E (C25804, Basic Part) |
| `ECO-06` | `R5_BOM_EXTENDED_TO_BASIC` | `replace_component` | `R2` | **APPLIED** | 原地无损替换 R2 (P1) -> 0603WAF1001T5E (C21190, Basic Part) |
| `ECO-07` | `R5_BOM_EXTENDED_TO_BASIC` | `replace_component` | `C1` | **APPLIED** | 原地无损替换 C1 (P1) -> CC0603KRX7R9BB104 (C14663, Basic Part) |

## 四、保留项与人工权衡建议

- **[INFO] ⚖️ 人工权衡 `R1_USBC_VBUS_NO_PROTECTION`**：J1 的 VBUS 网络 (VBUS) 未检测到 ESD/TVS 或过流保护器件
