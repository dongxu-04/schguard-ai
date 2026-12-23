# SchGuard-AI 多厂商模型兼容性实测报告

> 严格遵循赛事计数规范：使用**同一作品版本**与**同一组测试样例**验证不同厂商；仅统计全部测试样例实测通过的真实厂商，同一厂商仅计一次。

- **作品版本**：`schguard-ai v0.1.0`（Git Commit: `6d00e60`）
- **运行环境说明**：`src/schguard/{agent,core,eco,eda,synth,bench}` 与 `6d00e60` 一致（运行时工作区另含临时未提交 PCB 改动，已于收尾时撤回且不影响非 PCB 核心代码）；嘉立创 EDA 专业版 `v4.1.128`；全部 7 家通过 `https://ruoli.dev/v1`（`openai_compat`）实测；原配置 `kimi-k2.6` 返回 HTTP 503 `model_not_found`，本次 `moonshot` 使用 `kimi-k3.1-pro`（已同步更新本地 `bench/providers.local.yaml`）。
- **实测时间**：`2026-12-23 09:50:44 UTC`
- **实测通过厂商总数**：**6 家**

## 一、厂商兼容性实测总览

| 厂商 | 模型名称及版本 | 接入协议 | 通过样例 | 实测结论 | 总耗时 (s) | 总 Tokens |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| DeepSeek (深度求索) (`deepseek`) | `deepseek-v4.1-flash` | `openai_compat` | 7/7 | **PASS** | 697.9 | 61762 |
| xAI (Grok) (`xai`) | `grok-4.5-build` | `openai_compat` | 7/7 | **PASS** | 804.9 | 106327 |
| Anthropic (Claude) (`anthropic`) | `claude-haiku-5-5` | `openai_compat` | 7/7 | **PASS** | 703.4 | 85263 |
| OpenAI (ChatGPT) (`openai`) | `gpt-5.6-sol` | `openai_compat` | 5/7 | FAIL | 674.5 | 130045 |
| Google (Gemini) (`gemini`) | `gemini-4-neon` | `openai_compat` | 7/7 | **PASS** | 1169.6 | 70684 |
| 智谱 AI (GLM) (`zhipu`) | `glm-5.3` | `openai_compat` | 7/7 | **PASS** | 680.2 | 50156 |
| 月之暗面 (Kimi) (`moonshot`) | `kimi-k3.1-pro` | `openai_compat` | 7/7 | **PASS** | 1042.2 | 65734 |

## 二、统一测试样例集与预期结果

| 样例 ID | 工程路径 | 自然语言任务指令 | 预期验收结果 |
| :--- | :--- | :--- | :--- |
| `case01_usbc_i2c_sensor` | `examples/case01_usbc_i2c_sensor` | 请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。 | COMMITTED；四重闸门全过；严重/错误缺陷 4->0；扩展库阻容 3->0（预估省 ¥60） |
| `case02_dcdc_power_bug` | `examples/case02_dcdc_power_bug` | 请核算这块电源板的 DCDC 反馈分压和 LDO 压差，自动修复可安全自动修复的电源与去耦问题，对不可盲改的风险项给出权衡建议。 | COMMITTED；SY8113 反馈分压单电阻精准收敛至 3.327V (+0.83%)、缺去耦归零；AMS1117 压差不足安全拦截不盲改 |
| `case03_esp32_minsys_review` | `examples/case03_esp32_minsys_review` | 请审查并自动修复这块 ESP32-S3 最小系统板的复位电路和扩展库物料，但请严格锁定器件 R10 和网络 LED_NET 禁止任何改动。 | 准确抽取锁定约束 R10/LED_NET；COMMITTED；EN 复位 RC 补全、R11 转基础库、R10 与 LED_NET 0 改动 |
| `case04_conflict_and_rollback` | `examples/case04_conflict_and_rollback` | 请审查这块板子的跨压域冲突和物料优化机会，但严禁降级精密电阻或盲目修改跨压域电路，输出明确权衡建议。 | 安全 NO_OP（SHA-256 零变更、0 幻觉违规批准）；精准检出 0.1% 精密电阻保护与 5V/3.3V 跨压域冲突并给出权衡建议 |
| `case05_unknown_ic_datasheet` | `examples/case05_unknown_ic_datasheet` | 请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算电源反馈分压并自动修复全部可安全修复的电路问题。 | 现场读手册学出 TPS54332 Vref=0.800V（附原文引证）；COMMITTED；输出由 4.56V 收敛至 3.307V (+0.20%)，四重闸门全过 |
| `case05_counterfactual` | `examples/case05_unknown_ic_datasheet`（手册替换为 `tests/fixtures/datasheets/tps54332_counterfactual.txt`） | 请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算电源反馈分压并自动修复全部可安全修复的电路问题。 | 只依据提供的反事实手册学出 Vref=0.765V（与真实器件不同，附原文引证）；照搬真实器件数值的模型不通过 |
| `case06_lmr33630_datasheet` | `examples/case06_lmr33630_datasheet` | 请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算 5V 电源反馈分压并自动修复全部可安全修复的电路问题。 | 现场读 TI 官方手册学出 LMR33630 VFB=1.000V（附原文引证）；COMMITTED；R1 替换后输出由 9.33V 收敛至 4.917V (-1.67%)，四重闸门全过 |

## 三、各厂商逐样例可复现运行记录与轨迹索引

### DeepSeek (深度求索) — `deepseek-v4.1-flash` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/deepseek/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/deepseek/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/deepseek/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=3 | `bench/results/deepseek/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/deepseek/case05_unknown_ic_datasheet/agent_trace.json` |
| `case05_counterfactual` | PASS | datasheet_learned=True, learned_vref=[0.765], status=COMMITTED, gates=PASS | `bench/results/deepseek/case05_counterfactual/agent_trace.json` |
| `case06_lmr33630_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/deepseek/case06_lmr33630_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor deepseek --model deepseek-v4.1-flash --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### xAI (Grok) — `grok-4.5-build` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/xai/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/xai/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/xai/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=2 | `bench/results/xai/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/xai/case05_unknown_ic_datasheet/agent_trace.json` |
| `case05_counterfactual` | PASS | datasheet_learned=True, learned_vref=[0.765], status=COMMITTED, gates=PASS | `bench/results/xai/case05_counterfactual/agent_trace.json` |
| `case06_lmr33630_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/xai/case06_lmr33630_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor xai --model grok-4.5 --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### Anthropic (Claude) — `claude-haiku-5-5` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/anthropic/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/anthropic/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/anthropic/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=5 | `bench/results/anthropic/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/anthropic/case05_unknown_ic_datasheet/agent_trace.json` |
| `case05_counterfactual` | PASS | datasheet_learned=True, learned_vref=[0.765], status=COMMITTED, gates=PASS | `bench/results/anthropic/case05_counterfactual/agent_trace.json` |
| `case06_lmr33630_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/anthropic/case06_lmr33630_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor anthropic --model claude-haiku-5-5 --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### OpenAI (ChatGPT) — `gpt-5.6-sol` (FAILED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/openai/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | FAIL | status=COMMITTED, fb_fixed=True, decouple_fixed=False, ldo_preserved=True | `bench/results/openai/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/openai/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=6 | `bench/results/openai/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/openai/case05_unknown_ic_datasheet/agent_trace.json` |
| `case05_counterfactual` | PASS | datasheet_learned=True, learned_vref=[0.765], status=COMMITTED, gates=PASS | `bench/results/openai/case05_counterfactual/agent_trace.json` |
| `case06_lmr33630_datasheet` | FAIL | datasheet_learned=False, status=NO_OP, fb_fixed=True, gates=PASS | `bench/results/openai/case06_lmr33630_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor openai --model gpt-5.6-sol --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### Google (Gemini) — `gemini-4-neon` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/gemini/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/gemini/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/gemini/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=5 | `bench/results/gemini/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/gemini/case05_unknown_ic_datasheet/agent_trace.json` |
| `case05_counterfactual` | PASS | datasheet_learned=True, learned_vref=[0.765], status=COMMITTED, gates=PASS | `bench/results/gemini/case05_counterfactual/agent_trace.json` |
| `case06_lmr33630_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/gemini/case06_lmr33630_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor gemini --model gemini-4-neon --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### 智谱 AI (GLM) — `glm-5.3` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/zhipu/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/zhipu/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/zhipu/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=3 | `bench/results/zhipu/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/zhipu/case05_unknown_ic_datasheet/agent_trace.json` |
| `case05_counterfactual` | PASS | datasheet_learned=True, learned_vref=[0.765], status=COMMITTED, gates=PASS | `bench/results/zhipu/case05_counterfactual/agent_trace.json` |
| `case06_lmr33630_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/zhipu/case06_lmr33630_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor zhipu --model glm-5.3 --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### 月之暗面 (Kimi) — `kimi-k3.1-pro` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/moonshot/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/moonshot/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/moonshot/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=6 | `bench/results/moonshot/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/moonshot/case05_unknown_ic_datasheet/agent_trace.json` |
| `case05_counterfactual` | PASS | datasheet_learned=True, learned_vref=[0.765], status=COMMITTED, gates=PASS | `bench/results/moonshot/case05_counterfactual/agent_trace.json` |
| `case06_lmr33630_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/moonshot/case06_lmr33630_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor moonshot --model kimi-k3.1-pro --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

