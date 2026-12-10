# SchGuard-AI 工程改版（ECO）量化对照报告 · `case02_dcdc_power_bug`

- **事务状态**：`COMMITTED`
- **基线快照 SHA-256**：`cea64209c4665fc5...`
- **最终状态 SHA-256**：`a1477a33d87c9bb9...`

## 一、改版前后量化指标对比

| 指标 | 改版前 (Before) | 改版后 (After) | 变化 |
| :--- | :---: | :---: | :---: |
| 严重 / 错误缺陷数 | 2 | 1 | -1 |
| 警告项数量 | 2 | 0 | -2 |
| 可自动修复残留项 | 3 | 0 | -3 |
| 嘉立创扩展库通用阻容种数 | 0 | 0 | +0 |
| 预估节省 SMT 扩展库换料费 | ¥0 | **¥0** | +¥0 |
| 原生 DRC ERROR | 0 | 0 | +0 |
| 疑似重叠器件数 | 0 | 0 | +0 |

## 二、四重确定性质量闸门复验

| 闸门 | 检验项 | 状态 | 详细证据 |
| :--- | :--- | :---: | :--- |
| `G1_DRC` | 原理图原生 DRC 增量零新增门禁 | PASS | DRC ERROR: 0 -> 0（新增 0 项） |
| `G2_OVERLAP` | 器件防重叠门禁（多页全检） | PASS | 疑似重叠器件: 0 -> 0 |
| `G3_NETLIST` | 锁定约束与原有连接不变性门禁 | PASS | 锁定器件(0)/锁定网络(0) 0 变更，原有 4 颗器件全部引脚连接 100% 完整保留。 |
| `G4_FORMAT_VALIDATE` | 官方 format validate 磁盘源码门禁 | PASS | P1.esch2: OK (697 records) |

## 三、ECO 工程变更明细

| 编号 | 触发规则 | 动作类型 | 目标 | 状态 | 变更详情 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `ECO-01` | `R3_DCDC_FB_DIVIDER_ERROR` | `update_resistor_value` | `R2` | **APPLIED** | 原地无损替换 R2 (P1) -> 0603WAF2202T5E (C31850, Basic Part) |
| `ECO-02` | `R3_POWER_MISSING_DECOUPLING` | `add_decoupling_cap` | `3V3` | **APPLIED** | 新增基础库滤波/去耦电容 C901 (10uF, C19702) 连接 3V3 <-> GND @ (200,160) |
| `ECO-03` | `R3_POWER_MISSING_DECOUPLING` | `add_decoupling_cap` | `3V3_AUX` | **APPLIED** | 新增基础库滤波/去耦电容 C902 (100nF, C14663) 连接 3V3_AUX <-> GND @ (330,160) |

## 四、保留项与人工权衡建议

- **[CRITICAL] ⚖️ 人工权衡 `R3_LDO_DROPOUT_INSUFFICIENT`**：LDO U2 (AMS1117-3.3) 压差裕量不足：VBAT(3.7V) -> 3V3_AUX(3.3V)
  - 拦截说明：解决 LDO 压差不足需更换低压差型号（如 ME6211/AP2112，引脚可能不同）或提高输入电压。
