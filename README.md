# SchGuard-AI

> **参赛话题**：`#嘉立创EDA AI生态热身赛`

**SchGuard-AI** 是面向 **嘉立创EDA「AI驱动硬件开发—工具生态热身赛」· AI Agent 赛道** 的开源作品：一款深度接入嘉立创 EDA `.eprj3` 工程格式与 `lceda-pro` CLI Source API 的**原理图深度体检与事务级可回滚自动改版（ECO）AI Agent**。

## 为什么做 SchGuard-AI？

嘉立创 EDA 自带的 ERC 主要检查显式的连线开路与冲突，难以拦截真实打样中的高频工程隐患（例如 Type-C CC 引脚漏接 5.1kΩ 下拉导致 C-to-C 不供电、I2C 缺上拉或上拉电源域错配、DCDC 反馈分压电阻算错电压、5V/3.3V 跨压域直连、以及通用阻容误选嘉立创扩展库导致 SMT 换料费飙升）。

**SchGuard-AI 采用「厚确定性工程内核 + 瘦多模型 AI 编排」双层架构**：
- **确定性内核保下限（0 幻觉）**：直接解析 `.eprj3` / `.esch2` 与客户端网表/BOM，执行 6 大高频硬件规则扫描与立创基础库等效替代校验；
- **事务级可回滚 ECO（0 破坏）**：任何原理图自动修改均受目录快照保护，写后强制经由 **画布一致性屏障 → DRC 检查 → 器件重叠检查 → 非目标网表不变性比对 → 落盘屏障 → `format validate` 静态校验**，任一闸门失败即自动原子回滚；
- **多模型厂商无缝兼容**：模型无关的轻量适配层（OpenAI-compatible / Anthropic / Gemini / 本地 Ollama）+ 结构化容错重试，同时提供 **独立 CLI Agent (`schguard`)** 与 **标准跨宿主 Skill (`skills/schguard-ai/SKILL.md`)**。

## 环境要求

| 组件 | 要求 |
| :--- | :--- |
| Python | `>= 3.11` |
| 嘉立创 EDA 专业版桌面端 | `>= 4.1.118`（支持 CLI Source API、`--headless`、双等待屏障与 `format validate`；实测环境 `4.1.126`） |
| 操作系统 | Windows / macOS / Linux |

## 快速安装

```bash
git clone https://github.com/dongxuw40-alt/schguard-ai.git
cd schguard-ai
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -e ".[dev]"
```

## 快速验证本机环境

```bash
# 1. 探测本地嘉立创 EDA 专业版 CLI 版本、运行模式与路径合规性
schguard doctor

# 2. 运行离线单元测试
pytest tests/unit -v

# 3. 对 .eprj3 工程执行 R1–R6 深度电路与 BOM 体检（支持锁定约束）
schguard check examples/case01_usbc_i2c_sensor
schguard check examples/case03_esp32_minsys_review --lock-component R10 --lock-net LED_NET

# 4. 在快照保护与四重质量闸门下执行事务级自动 ECO 改版（产出 Markdown/HTML 对比报告与前后 PNG 截图）
schguard fix examples/case01_usbc_i2c_sensor
# 异常与原子回滚演示（故障注入触发 G2_OVERLAP 失败并 100% 还原 SHA-256）：
schguard fix examples/case04_conflict_and_rollback --simulate-fault

# 5. 查看支持的全球主流模型厂商与本机 API Key 就绪状态
schguard providers

# 6. 运行自然语言多模型 AI Agent（意图与锁定约束抽取 -> 确定性体检与审批 -> 事务级 ECO 与中文汇报）
schguard agent examples/case03_esp32_minsys_review \
  --vendor deepseek --model deepseek-chat \
  --prompt "请审查并修复这块 ESP32-S3 最小系统板的复位电路和扩展库物料，但请严格锁定器件 R10 和网络 LED_NET 禁止任何改动。"

# 7. 同版本同样例多厂商兼容性矩阵实测（自动输出 docs/model-compatibility-report.md）
#    先将 bench/providers.example.yaml 复制为 bench/providers.local.yaml 并在 .env 中配置 API Key
schguard bench --config bench/providers.local.yaml --out docs/model-compatibility-report.md

# 8. 运行实机端到端集成测试（覆盖全部 4 块真实 .eprj3 工程，需安装嘉立创 EDA 专业版 >= 4.1.118）
pytest tests/integration -v --run-eda
```

## 项目架构

```text
schguard-ai/
├── src/schguard/
│   ├── eda/          # lceda-pro CLI 跨平台探测、无头会话、Source API 与双等待屏障
│   ├── core/         # .eprj3 / Netlist / BOM 融合中间表示 (IR) 与 R1-R6 确定性规则引擎
│   ├── eco/          # 目录原子快照、锁定约束守卫、可回滚 ECO 执行器与量化对照报告
│   ├── agent/        # 模型无关 Provider 适配层与有界 ReAct 编排循环
│   └── bench/        # 同版本同样例多厂商模型自动化兼容矩阵评测器
├── skills/schguard-ai/SKILL.md  # 跨宿主 Agent Skill 封装
├── examples/         # 4 个可复现 .eprj3 测试工程（正常 / 量化改版 / 约束锁定 / 异常回滚）
├── docs/             # 立项书、目标验收表与多模型兼容性实测报告
└── tests/            # 离线单元测试与实机集成测试
```

## 目标验收表（开发中持续更新）

详见 [docs/proposal.md](docs/proposal.md)。

| 验收项 | 量化目标 | 状态 |
| :--- | :--- | :--- |
| EDA 深度接入与双屏障闭环 | 支持 `.eprj3` 无头打开、Source API 修改、双等待屏障与 `format validate` 校验 | 已验证（v4.1.126 实机闭环通过） |
| 6 大电路与 BOM 规则引擎 | 覆盖 USB-C / I2C&UART / 电源分压与去耦 / 跨压域 / 基础库替换 / MCU 复位 | 已验证（41 项离线单测 + 4 块真板全检出） |
| 事务级可回滚 ECO 闭环 | 改后新增 DRC=0、重叠=0、锁定网表 0 变更；异常自动回滚 SHA-256 一致 | 已验证（`case01`–`case04` 实机全绿，含前后 PNG 报告与故障原子回滚） |
| ≥ 3 个可复现测试工程 | 提供 4 个标准 `.eprj3` 测试工程与一键复现命令 | 已交付（`examples/case01`–`case04` 全部实机通过 `format validate` 0 ERROR） |
| 多模型厂商兼容实测 | 同版本同样例跑通 ≥ 6 家主流厂商（目标 8–12 家） | 适配层与矩阵评测器已完成（47 项单测通过），待填入 API Key 运行实测归档 |

## 开源协议

MIT License
