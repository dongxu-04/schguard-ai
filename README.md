# SchGuard-AI

> **参赛话题**：`#嘉立创EDA AI生态热身赛`

**SchGuard-AI** 是面向 **嘉立创EDA「AI驱动硬件开发—工具生态热身赛」· AI Agent 赛道** 的开源作品：一款深度接入嘉立创 EDA `.eprj3` 工程格式与 `lceda-pro` CLI Source API 的**原理图深度体检、按需芯片数据手册学习、事务级可回滚自动改版（ECO）与许愿式原理图合成（Synth v2）AI Agent**。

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
| 嘉立创 EDA 专业版桌面端 | `>= 4.1.118`（支持 CLI Source API、`--headless`、双等待屏障与 `format validate`；实测环境 `4.1.126`–`4.1.128`） |
| 操作系统 | Windows / macOS / Linux |

## 快速安装

```bash
git clone https://github.com/dongxu-04/schguard-ai.git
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

# 9. 运行实机端到端集成测试（覆盖 examples/ 示例工程与实时窗口 --attach，需安装嘉立创 EDA 专业版 >= 4.1.118）
pytest tests/integration -v --run-eda
```

## 许愿式原理图合成（Synth v2）

用**无坐标 DSL**（`BoardSynthesisSpec`）描述功能块与引脚/网络意图，由确定性编译器完成选型、
网格对齐落图、零交叉布线、5 重质量闸门验真，并输出可读网表预览：

```bash
# 0. 查看支持的功能块、默认器件与可配置参数
schguard synth --list-blocks

# 1. 纯离线预检（零 EDA、零网络）：可行性、自动补全与结构化拒答
schguard synth --spec board.json --preflight-only --json

# 2. 从零生成并通过 5 重闸门验证
schguard synth --spec board.json --output-dir .my_new_board --json

# 3. 增量附着到已打开的本地 .eprj3 窗口的新图页
schguard synth --attach --new-page "3.3V电源模块" --spec power.json --json
```

- **许愿式选型收敛（宿主 Agent 闭环）**：宿主 LLM 负责与用户沟通并起草无坐标 spec，
  `schguard synth --spec ... --preflight-only --json` 作为事实与可行性裁判（返回 `refusal_reasons`/
  `alternatives`、`auto_completions`、`normalized_spec` 与规范 `selection_summary`）。仅在会改变
  主器件/架构或预检拒答需要选择时向用户提少量带推荐项的问题；确认单直接由 `normalized_spec` +
  `selection_summary` 生成，保证确认的选型即最终编译方案。终端独立使用 `--prompt` 时在 TTY 下
  默认提供有上限的本地多轮问答（`--interview` / `--no-interview` / `--max-rounds` / `--accept-defaults`）。
- **离线预检**：自动补全缺失稳压器（如 3V3）、将 >16V 输入自动路由到 36V LMR33630
  (`C2866787`)、保护 MCU Strapping/Flash/SWD 引脚、自动互连 USB-C D+/D- 与 USB-UART；
  不可行时返回 `status="REFUSED"` + 结构化原因 + 可行替代方案，**不打开任何 EDA 会话**。
- **硬件正确性**：同步 Buck 强制真实功率电感（`SW -> L -> VOUT`，拒绝 `add_inductor=False`
  直通短路）、默认免晶振 CH340C (`C84681`)、CH340G 自动补 12MHz 晶振 + 2×22pF 与 V3/R232
  去耦、LDO 压差/热耗散检查、USB-C CC 5.1kΩ 下拉。
- **全引脚 Gate 3**：每颗新器件的每个物理引脚都必须落在预期网络或显式/自动 no-connect 上；
  `pin_bindings` 匹配不到真实引脚时 fail-closed（`SYNTH_PIN_BINDING_UNMATCHED`），
  杜绝「静默丢弃绑定 -> 假绿」。
- **可读预览**：网表预览写入
  `<输出目录同级>/.schguard_synth_previews_<工程名>/schematic_preview.md`，不改变工程摘要。
- **图页/图框闭环**：从零合成的每个图页都离线克隆与 `spec.sheet_size` 匹配的模板（支持 **A4** 与 **A3**，`minimal_board` / `minimal_board_a3`；不支持或尺寸不符的图页会以 `SYNTH_PAGE_SIZE_MISMATCH` 拒绝，绝不静默用默认 A2）；
  模块图框默认显示中文主标题（可按 `BlockKind` 自动生成，或用 `FunctionalBlockSpec.title_zh`
  覆盖，`title` 作为可选副标题），并完全包住该模块所有器件。`extra_passives` 会在分区块内
  自动换行排布，放不下时以 `SYNTH_BLOCK_ZONE_OVERFLOW` fail-closed，绝不静默截断或越界。
- **中文内容总结图页命名**：从零合成时 `page_hint` 可留空（不再使用 `P1/P2/P3` 作为最终页名），
  编译器会在预规划阶段按每页实际落到的功能块内容自动生成简洁中文总结页名（如
  `USB-C供电、3.3V稳压`、`STM32F103主控最小系统`、`UART串口接口`），并同步写入 EDA 页签、
  `.eprj3` 索引、`.esch2` 文件名/`@Page Name` 标题栏及 PNG 预览文件名；增量 `--new-page` 仍可显式指定页名。

### 示例：STM32F103C8T6 最小系统板（`examples/case07_stm32f103_minsys_synth`）

该案例由 6 个无坐标功能块 `BoardSynthesisSpec` 从零生成 2 页 A4 原理图（25 颗真实立创器件、82 条预期连接 / 118 个物理引脚），覆盖 USB Type-C 5V 输入、AMS1117-3.3 LDO、STM32F103C8T6 + 8MHz HSE 最小系统、复位按键、SWD/UART 排针，并自动显示全部器件具体值（如 `C5=100nF`、`C8/C9=22pF`、`U1=AMS1117-3.3`、`Y1=8MHz`），5 重质量闸门全部 `PASS`（其中 G5 直接复用 R1–R6 体检闭环）：

```bash
# 1. 坏需求离线拒答演示（24V 直进 AMS1117 -> 超压 + 5.17W 过热拒答 + 3 条替代方案，零 EDA / 零网络）
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/specs/refusal_24v_ldo.json \
  --preflight-only

# 2. 离线预检：查看归一化 spec 与规范 selection_summary（零 EDA / 零网络）
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/board_spec.json \
  --preflight-only --json

# 3. 从零合成并通过 5 重闸门（输出到临时目录，不覆盖仓库示例）
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/board_spec.json \
  --output-dir .tmp_case07_stm32_min_sys --json

# 4. 增量补页示例规格离线预检（附着打开的 A4 工程可追加一页 3.3V 电源模块，已有图页 0 字节改动）
schguard synth \
  --spec examples/case07_stm32f103_minsys_synth/specs/power_module_3v3.json \
  --preflight-only
```

| 图页（自动中文总结页名） | 主要内容 |
| :--- | :--- |
| `电源稳压、复位与接口` | USB Type-C 5V 输入、AMS1117-3.3 LDO、复位按键、SWD 调试排针与 UART 串口排针 |
| `STM32F103主控最小系统` | STM32F103C8T6 MCU、8MHz HSE 晶振 + 2×22pF 负载电容、NRST RC、BOOT0/BOOT1 下拉、3.3V 去耦、电源 LED |

| 第 1 页 · 电源稳压、复位与接口 | 第 2 页 · STM32F103 主控最小系统 |
| :---: | :---: |
| ![电源稳压、复位与接口](examples/case07_stm32f103_minsys_synth/previews/schematic_电源稳压、复位与接口.png) | ![STM32F103主控最小系统](examples/case07_stm32f103_minsys_synth/previews/schematic_STM32F103主控最小系统.png) |

- 案例说明：[examples/case07_stm32f103_minsys_synth/README.md](examples/case07_stm32f103_minsys_synth/README.md)
- 全部预览图：[电源稳压、复位与接口](examples/case07_stm32f103_minsys_synth/previews/schematic_电源稳压、复位与接口.png) · [STM32F103主控最小系统](examples/case07_stm32f103_minsys_synth/previews/schematic_STM32F103主控最小系统.png)
- 选型/网表预览：[schematic_preview.md](examples/case07_stm32f103_minsys_synth/previews/schematic_preview.md)

## 项目架构

```text
schguard-ai/
├── src/schguard/
│   ├── eda/          # lceda-pro CLI 跨平台探测、多页无头会话、Source API 与双等待屏障
│   ├── core/         # .eprj3(含BBOX与L1电气属性)/Netlist 融合 IR、三级芯片知识库与 R1-R6 规则
│   ├── eco/          # 异常必回滚快照、AABB 避障、悬空脚拉线、耐压功率防降级与四重质量闸门
│   ├── synth/        # 许愿式合成（Synth v2）：无坐标 DSL、离线预检拒答、中文页名、落图布线与五重闸门
│   ├── agent/        # 安全多厂商适配层、按需 Datasheet PDF 学习器与单会话 Agent 编排循环
│   └── bench/        # 同版本同样例多厂商模型自动化兼容矩阵评测器
├── skills/schguard-ai/SKILL.md  # 跨宿主 Agent Skill（支持宿主免二次配 Key 直驱）
├── examples/         # 可复现示例：case01–case06（审查/ECO/手册学习）+ case07（STM32F103 合成/拒答/增量规格）
├── docs/             # 立项书、目标验收表与多模型兼容性实测报告
└── tests/            # 离线单元测试与实机集成测试
```

## 目标验收表与现有限制

详见 [docs/proposal.md](docs/proposal.md)。

| 验收项 | 量化目标 | 状态 |
| :--- | :--- | :--- |
| EDA 深度接入与双屏障闭环 | 支持 `.eprj3` 多页无头打开、实时窗口 `--attach`、Source API 读写、双等待屏障与 `format validate` 校验 | 已验证（`v4.1.126`–`4.1.128` 实机闭环通过） |
| 6 大电路/BOM 规则 + 手册知识卡 | 覆盖 R1–R6、L1 立创电气属性与 L3 按需读手册 PDF 抽取带引证 `ChipSpecCard` | 已验证（离线全覆盖 + 真实工程全检出） |
| 事务级可回滚 ECO 闭环 | 增量 DRC=0、多页重叠=0、锁定网表穿透 0 变更、异常/故障必回滚 SHA-256 100% 一致 | 已验证（`case01`–`case05` 实机全绿，含悬空脚拉线与故障原子回滚） |
| 许愿式原理图合成与增量改版（Synth v2） | 坏需求离线拒答、无坐标多页合成、中文内容页名、5 重闸门（G5 直接复用 R1–R6 体检）及精准增量补页 | 已验证（`case07` 2 页 25 器件全绿 + 增量补页原图页 0 字节改动） |
| ≥ 3 个可复现测试工程 | 提供标准 `.eprj3` 测试工程与无损复现命令 | 已交付（`examples/case01`–`case06` 为审查/ECO/手册学习，`case07` 含从零合成、24V 拒答与增量补页规格；均通过格式校验） |
| 多模型厂商兼容实测 | 同版本同样例跑通 ≥ 6 家主流厂商（目标 8–12 家） | **已达标（6 家 7/7 全绿，47/49 通过）**：`6d00e60` 核心代码（`agent`/`core`/`eco`/`eda`/`synth`/`bench` 与 HEAD 一致）× 7 组样例（新增反事实手册 `0.765V` 与 `LMR33630` `1.0V` 校验）实测通过 **6 家独立真实厂商**（DeepSeek、xAI、Anthropic、Google、智谱 AI、月之暗面 `kimi-k3.1-pro`）；OpenAI（`gpt-5.6-sol`）5/7（`case02` 因候选电容规格描述不足保守拒批，`case06` 抽取返回空 `vref_v` 后 fail-closed 为安全 `NO_OP`），均经中转 `openai_compat` 协议实测。详见 [多模型兼容性实测报告](docs/model-compatibility-report.md)（历史参考：`cfb3132` × 5 组样例曾通过 7 家 35/35） |

> **现有限制**：图页模板包支持 **A4 与 A3**（其余或尺寸不符的图页会以 `SYNTH_PAGE_SIZE_MISMATCH` 拒绝，绝不静默降级为默认 A2）；当前聚焦**原理图层**，PCB 自动设计已终止、不再纳入本项目。

## 开源协议

MIT License
