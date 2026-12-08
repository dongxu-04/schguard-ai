# Case 04 · 异常边界与事务回滚专项（精密电阻保护 + 5V/3.3V 跨压域 + 原子回滚）

本工程为可直接在 **嘉立创 EDA 专业版（v4.1.118+）** 中打开编辑的标准 `.eprj3` 文件夹工程，用于验收 `SchGuard-AI` 在**高风险异常与冲突场景**下的安全拦截和 SHA-256 原子回滚能力。

## 工程组成（全部采用真实立创系统库器件）

| 位号 | 型号 / 规格 | 立创编号 | 预设异常 / 保护边界 |
| :--- | :--- | :--- | :--- |
| `U1` | AT24C256C-SSHL-T (3.3V 供电) | `C6482` | `WP` 引脚直连 `CROSS_DOMAIN_SIG` |
| `U2` | 74HC595 (5V 供电) | `C18164493` | 逻辑引脚直连 `CROSS_DOMAIN_SIG` → **触发 5V/3.3V 跨压域冲突（严禁盲改）** |
| `R1` | 10kΩ **±0.1% 25ppm** 0603 (Extended) | `C5123581` | **命中精密/低温漂保护闸门（严禁降级替换为 1% 基础库）** |

## 一键复现命令

```bash
# 1. 体检确认两类异常均被精准识别并拦截自动修改
schguard check examples/case04_conflict_and_rollback

# 2. 正常执行 fix：确认安全零误改 (NO_OP)
schguard fix examples/case04_conflict_and_rollback

# 3. 故障注入验证原子回滚：人为触发器件重叠违例，验证 G2_OVERLAP 失败并 100% 还原 SHA-256
schguard fix examples/case04_conflict_and_rollback --simulate-fault
```

## 预期验收结果

- `R4_CROSS_VOLTAGE_DOMAIN_DIRECT`：`auto_fixable=false`，拒绝瞎改并输出电平转换/换器件权衡方案；
- `R5_BOM_PRECISION_PROTECTED`：`auto_fixable=false`，保护 `R1 (C5123581)` 不降级；
- 普通 `schguard fix` 返回 `NO_OP`（不破坏原工程）；
- `schguard fix --simulate-fault` 触发 `G2_OVERLAP` 失败 → 自动执行目录快照还原 → `status = ROLLED_BACK` 且 `final_digest == baseline_digest`（SHA-256 100% 一致）。
