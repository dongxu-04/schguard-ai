# SchGuard-AI

> **参赛话题**：`#嘉立创EDA AI生态热身赛`

**SchGuard-AI** 是面向 **嘉立创EDA「AI驱动硬件开发—工具生态热身赛」· AI Agent 赛道** 的开源作品：一款深度接入嘉立创 EDA `.eprj3` 工程格式与 `lceda-pro` CLI Source API 的**原理图深度体检、按需芯片数据手册学习与事务级可回滚自动改版（ECO）AI Agent**。

## 为什么做 SchGuard-AI？

嘉立创 EDA 自带的 ERC 主要检查显式的连线开路与冲突，难以拦截真实打样中的高频工程隐患（例如 Type-C CC 引脚漏接 5.1kΩ 下拉导致 C-to-C 不供电、I2C 缺上拉或上拉电源域错配、DCDC 反馈分压电阻算错电压、5V/3.3V 跨压域直连、以及通用阻容误选嘉立创扩展库导致 SMT 换料费飙升）。

**SchGuard-AI 采用「三级芯片知识金字塔 + 厚确定性工程内核 + 瘦多模型 AI 编排」架构**：
- **L1/L2/L3 知识金字塔（绝不盲猜芯片参数）**：
  - **L1**：直接解析 `.esch2` 内嵌立创结构化参数（`Voltage - Supply`、`Voltage Dropout`、`Voltage Rated`、`Power(Watts)`、`PART.BBOX`）与国际接口物理规范；
  - **L2/L3**：遇到字典未收录的未知关键 IC（如冷门可调 DCDC），拒绝瞎猜 `Vref`，按需切片读取本地 `datasheets/` 手册 PDF，由大模型抽取附带**原文引证与页码**的 `ChipSpecCard` 知识卡并落盘缓存，再交回确定性数学引擎精确核算；
- **事务级可回滚 ECO（异常必回滚，0 破坏）**：任何原理图自动修改均受目录 SHA-256 快照保护（含中途崩溃强回滚），支持多页 `.eprj3`、悬空引脚自动拉线打标、AABB 包围盒防重叠避障、以及**耐压/功率/介质/精度全项校验**（原件参数未知时按电路与封装推导下限，无法推导则拒绝替换）；写后强制通过 **增量 DRC 零新增 → 多页重叠检查 → 锁定与原有网表不变性 → `format validate` 磁盘静态校验** 四重闸门；
- **多模型厂商无缝兼容 + 双形态交付**：单会话贯穿编排 + 模型无关适配层（Gemini Header 鉴权、推理模型参数自适应、HTTP 429/5xx 重试），同时提供 **独立 CLI Agent (`schguard`)** 与 **免二次配 Key 跨宿主 Skill (`skills/schguard-ai/SKILL.md`)**。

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

# 3. 画完原理图直接体检（不关软件！附着当前打开的嘉立创 EDA 窗口，自动锁定当前板子全部原理图页）
schguard sessions
schguard check --attach --with-plan
schguard context --attach --json

# 3b. 按需从立创/原厂拉取缺失的关键芯片数据手册并写入全局缓存（本地 -> 缓存 -> 远端三级解析）
schguard datasheet fetch C511310 C19271988
schguard datasheet fetch --attach
schguard datasheet cache

#    下载的数据手册缓存在 ~/.cache/schguard/datasheets（Windows 下是 C:\Users\<用户名>\.cache\schguard\datasheets）。
#    C 盘空间紧张时，用环境变量 SCHGUARD_DATASHEET_CACHE 把缓存放到其他盘，例如（PowerShell）：
#      $env:SCHGUARD_DATASHEET_CACHE = "E:\SchGuardData\datasheets"
#    设置后重新打开终端，schguard datasheet cache 会显示当前缓存目录。

# 4. 对本地 .eprj3 工程执行 R1–R6 深度电路与 BOM 体检（--with-plan 可一并查看候选 ECO ID）
schguard check examples/case01_usbc_i2c_sensor --with-plan
schguard check examples/case03_esp32_minsys_review --lock-component R10 --lock-net LED_NET

# 5. 在快照保护与四重质量闸门下执行事务级自动 ECO 改版（使用 --output-dir 避免修改原始示例）
schguard fix examples/case01_usbc_i2c_sensor --output-dir .tmp_case01_fixed
schguard fix examples/case02_dcdc_power_bug --output-dir .tmp_case02_fixed
# 异常与原子回滚演示（故障注入触发 G2_OVERLAP 失败并 100% 还原 SHA-256）：
schguard fix examples/case04_conflict_and_rollback --output-dir .tmp_case04_rb --simulate-fault

# 6. 查看支持的全球主流模型厂商与本机 API Key 就绪状态
schguard providers

# 7. 运行自然语言多模型 AI Agent（单会话贯穿：意图解析 -> 体检/按需学手册 -> 审批与事务 ECO）
schguard agent examples/case03_esp32_minsys_review \
  --output-dir .tmp_case03_agent \
  --vendor deepseek --model deepseek-chat \
  --prompt "请审查并修复这块 ESP32-S3 最小系统板的复位电路和扩展库物料，但请严格锁定器件 R10 和网络 LED_NET 禁止任何改动。"

# 未知芯片按需读手册 PDF 演示（自动学出 TPS54332 Vref=0.800V 原文引证并收敛至 3.307V）：
schguard agent examples/case05_unknown_ic_datasheet \
  --output-dir .tmp_case05_agent \
  --vendor deepseek --model deepseek-chat \
  --prompt "请先学习芯片数据手册获取准确基准参数，再修复电源反馈分压问题。"

# 8. 同版本同样例多厂商兼容性矩阵实测（自动输出 docs/model-compatibility-report.md）
#    先将 bench/providers.example.yaml 复制为 bench/providers.local.yaml 并在 .env 中配置 API Key
schguard bench --config bench/providers.local.yaml --include-datasheet-case --out docs/model-compatibility-report.md

# 9. 运行实机端到端集成测试（覆盖全部 5 块真实 .eprj3 工程与实时窗口 --attach，需安装嘉立创 EDA 专业版 >= 4.1.118）
pytest tests/integration -v --run-eda
```

## 项目架构

```text
schguard-ai/
├── src/schguard/
│   ├── eda/          # lceda-pro CLI 跨平台探测、多页无头会话、Source API 与双等待屏障
│   ├── core/         # .eprj3(含BBOX与L1电气属性)/Netlist 融合 IR、三级芯片知识库与 R1-R6 规则
│   ├── eco/          # 异常必回滚快照、AABB 避障、悬空脚拉线、耐压功率防降级与四重质量闸门
│   ├── agent/        # 安全多厂商适配层、按需 Datasheet PDF 学习器与单会话 Agent 编排循环
│   └── bench/        # 同版本同样例多厂商模型自动化兼容矩阵评测器
├── skills/schguard-ai/SKILL.md  # 跨宿主 Agent Skill（支持宿主免二次配 Key 直驱）
├── examples/         # 5 个可复现 .eprj3 测试工程（含未知芯片读手册 PDF 专项 case05）
├── docs/             # 立项书、目标验收表与多模型兼容性实测报告
└── tests/            # 离线单元测试与实机集成测试
```

## 目标验收表（开发中持续更新）

详见 [docs/proposal.md](docs/proposal.md)。

| 验收项 | 量化目标 | 状态 |
| :--- | :--- | :--- |
| EDA 深度接入与双屏障闭环 | 支持 `.eprj3` 多页无头打开、Source API 读写、双等待屏障与 `format validate` 校验 | 已验证（v4.1.126 实机闭环通过） |
| 6 大电路/BOM 规则 + 手册知识卡 | 覆盖 R1–R6、L1 立创电气属性与 L3 按需读手册 PDF 抽取带引证 `ChipSpecCard` | 已验证（离线全覆盖 + 5 块真板全检出） |
| 事务级可回滚 ECO 闭环 | 增量 DRC=0、多页重叠=0、锁定网表穿透 0 变更、异常/故障必回滚 SHA-256 100% 一致 | 已验证（`case01`–`case05` 实机全绿，含悬空脚拉线与故障原子回滚） |
| ≥ 3 个可复现测试工程 | 提供 5 个标准 `.eprj3` 测试工程与 `--output-dir` 无损复现命令 | 已交付（`examples/case01`–`case05` 全部通过 `format validate` 0 ERROR） |
| 多模型厂商兼容实测 | 同版本同样例跑通 ≥ 6 家主流厂商（目标 8–12 家） | **证据对应 `cfb3132`，当前 HEAD 待复测**：同版本 `cfb3132` × 5 组 `.eprj3` 工程实测通过 **7 家独立真实厂商（35/35 全绿，含 `case05` 现场读 PDF）**，详见 [多模型兼容性实测报告](docs/model-compatibility-report.md)；`cfb3132` 之后的提交尚未重新运行该基准 |

## 开源协议

MIT License
