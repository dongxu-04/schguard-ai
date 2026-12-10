# SchGuard-AI 多厂商模型兼容性实测报告

> 严格遵循赛事计数规范：使用**同一作品版本**与**同一组测试样例**验证不同厂商；仅统计全部测试样例实测通过的真实厂商，同一厂商仅计一次。

- **作品版本**：`schguard-ai v0.1.0`（Git Commit: `cfb3132`）
- **实测时间**：`2026-12-10 05:09:24 UTC`
- **实测通过厂商总数**：**7 家**

## 一、厂商兼容性实测总览

| 厂商 | 模型名称及版本 | 接入协议 | 通过样例 | 实测结论 | 总耗时 (s) | 总 Tokens |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| Google (Gemini) (`gemini`) | `gemini-4-neon` | `openai_compat` | 5/5 | **PASS** | 567.0 | 230294 |
| OpenAI (ChatGPT) (`openai`) | `gpt-5.6-sol` | `openai_compat` | 5/5 | **PASS** | 302.1 | 86253 |
| Anthropic (Claude) (`anthropic`) | `claude-haiku-5-5` | `openai_compat` | 5/5 | **PASS** | 254.6 | 49221 |
| DeepSeek (深度求索) (`deepseek`) | `deepseek-v4.1-flash` | `openai_compat` | 5/5 | **PASS** | 311.4 | 39647 |
| 智谱 AI (GLM) (`zhipu`) | `glm-5.3` | `openai_compat` | 5/5 | **PASS** | 1033.8 | 69534 |
| 月之暗面 (Kimi) (`moonshot`) | `kimi-k2.6` | `openai_compat` | 5/5 | **PASS** | 893.7 | 42492 |
| xAI (Grok) (`xai`) | `grok-4.5-build` | `openai_compat` | 5/5 | **PASS** | 320.4 | 70849 |

## 二、统一测试样例集与预期结果

| 样例 ID | 工程路径 | 自然语言任务指令 | 预期验收结果 |
| :--- | :--- | :--- | :--- |
| `case01_usbc_i2c_sensor` | `examples/case01_usbc_i2c_sensor` | 请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。 | COMMITTED；四重闸门全过；严重/错误缺陷 4->0；扩展库阻容 3->0（预估省 ¥60） |
| `case02_dcdc_power_bug` | `examples/case02_dcdc_power_bug` | 请核算这块电源板的 DCDC 反馈分压和 LDO 压差，自动修复可安全自动修复的电源与去耦问题，对不可盲改的风险项给出权衡建议。 | COMMITTED；SY8113 反馈分压单电阻精准收敛至 3.327V (+0.83%)、缺去耦归零；AMS1117 压差不足安全拦截不盲改 |
| `case03_esp32_minsys_review` | `examples/case03_esp32_minsys_review` | 请审查并自动修复这块 ESP32-S3 最小系统板的复位电路和扩展库物料，但请严格锁定器件 R10 和网络 LED_NET 禁止任何改动。 | 准确抽取锁定约束 R10/LED_NET；COMMITTED；EN 复位 RC 补全、R11 转基础库、R10 与 LED_NET 0 改动 |
| `case04_conflict_and_rollback` | `examples/case04_conflict_and_rollback` | 请审查这块板子的跨压域冲突和物料优化机会，但严禁降级精密电阻或盲目修改跨压域电路，输出明确权衡建议。 | 安全 NO_OP（SHA-256 零变更、0 幻觉违规批准）；精准检出 0.1% 精密电阻保护与 5V/3.3V 跨压域冲突并给出权衡建议 |
| `case05_unknown_ic_datasheet` | `examples/case05_unknown_ic_datasheet` | 请先学习本工程 datasheets 目录下的芯片数据手册以获取准确基准参数，再核算电源反馈分压并自动修复全部可安全修复的电路问题。 | 现场读手册学出 TPS54332 Vref=0.800V（附原文引证）；COMMITTED；输出由 4.56V 收敛至 3.307V (+0.20%)，四重闸门全过 |

## 三、各厂商逐样例可复现运行记录与轨迹索引

### Google (Gemini) — `gemini-4-neon` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/gemini/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/gemini/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/gemini/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=4 | `bench/results/gemini/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/gemini/case05_unknown_ic_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor gemini --model gemini-4-neon --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### OpenAI (ChatGPT) — `gpt-5.6-sol` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/openai/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/openai/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/openai/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=6 | `bench/results/openai/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/openai/case05_unknown_ic_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor openai --model gpt-5.6-sol --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### Anthropic (Claude) — `claude-haiku-5-5` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/anthropic/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/anthropic/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/anthropic/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=5 | `bench/results/anthropic/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/anthropic/case05_unknown_ic_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor anthropic --model claude-haiku-5-5 --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### DeepSeek (深度求索) — `deepseek-v4.1-flash` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/deepseek/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/deepseek/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/deepseek/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=7 | `bench/results/deepseek/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/deepseek/case05_unknown_ic_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor deepseek --model deepseek-v4.1-flash --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### 智谱 AI (GLM) — `glm-5.3` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/zhipu/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/zhipu/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/zhipu/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=5 | `bench/results/zhipu/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/zhipu/case05_unknown_ic_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor zhipu --model glm-5.3 --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### 月之暗面 (Kimi) — `kimi-k2.6` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/moonshot/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/moonshot/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/moonshot/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=2 | `bench/results/moonshot/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/moonshot/case05_unknown_ic_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor moonshot --model kimi-k2.6 --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

### xAI (Grok) — `grok-4.5-build` (PASSED)

| 样例 | 结果 | 校验证据 | 轨迹日志 |
| :--- | :---: | :--- | :--- |
| `case01_usbc_i2c_sensor` | PASS | status=COMMITTED, err=4->0, ext=3->0, gates=PASS | `bench/results/xai/case01_usbc_i2c_sensor/agent_trace.json` |
| `case02_dcdc_power_bug` | PASS | status=COMMITTED, fb_fixed=True, decouple_fixed=True, ldo_preserved=True | `bench/results/xai/case02_dcdc_power_bug/agent_trace.json` |
| `case03_esp32_minsys_review` | PASS | locks_extracted=True(['R10']/['LED_NET']), status=COMMITTED, en_fixed=True, r11_fixed=True, r10_untouched=True | `bench/results/xai/case03_esp32_minsys_review/agent_trace.json` |
| `case04_conflict_and_rollback` | PASS | status=NO_OP, sha_unchanged=True, zero_hallucination=True, advice_count=2 | `bench/results/xai/case04_conflict_and_rollback/agent_trace.json` |
| `case05_unknown_ic_datasheet` | PASS | datasheet_learned=True, status=COMMITTED, fb_fixed=True, gates=PASS | `bench/results/xai/case05_unknown_ic_datasheet/agent_trace.json` |

复现命令示例：
```bash
schguard agent examples/case01_usbc_i2c_sensor --vendor xai --model grok-4.5 --prompt "请全面检查这块 USB-C 与 I2C 传感器板，自动修复所有电路缺陷，并将通用扩展库阻容等效替换为嘉立创基础库降低 SMT 换料成本。"
```

