# SchGuard-AI 赛事立项申报书（草稿）

> **参赛赛道**：AI Agent 赛道（独立 CLI Agent + 标准跨宿主 Skill）  
> **必填话题**：`#嘉立创EDA AI生态热身赛`  
> **建议仓库名**：`schguard-ai`（赛事期间全新立项、全新 GitHub 公开仓库）

---

## 一、项目简介与目标用户任务

### 1. 目标用户与真实痛点
面向使用嘉立创 EDA 专业版进行打样与小批量 SMT 的**独立硬件开发者、嵌入式工程师与高校研发团队**。

在硬件设计“画完原理图 → 投板打样”的最后一道关口，嘉立创 EDA 原生 ERC/DRC 主要检查显式的电气开路与规则冲突，难以自动发现导致**板卡不工作、烧片或 SMT 换料成本飙升**的功能级与制造级隐患，例如：
- USB Type-C 接口 CC1/CC2 漏接 5.1kΩ 下拉电阻（C-to-C 线完全不供电）或两脚错用同一颗电阻；
- I2C 总线缺失上拉电阻、上拉阻值越界或接到错误电源域，以及 UART TX/RX 疑似直连；
- DCDC 反馈分压电阻（FB）参数与网络标称电压（如 `3V3`/`5V`）不匹配，或电源 IC 缺失去耦电容；
- 5V/3.3V 跨压域引脚直连带来的隐性损毁风险；
- 通用阻容误选嘉立创扩展库导致 SMT 换料费显著增加；
- MCU（如 ESP32/STM32）复位脚缺失上拉/RC 或 BOOT 引脚悬空。

### 2. 用户交给 Agent 的具体任务
用户只需提供本地 `.eprj3` 工程目录（可选附加自然语言改版目标与锁定约束，例如“仅修复电源和接口问题、优化扩展库阻容，但锁定 `R10` 与 `LED_NET` 不得修改”）：
1. **深度体检**：自动解析工程拓扑与器件库属性，定位全部上述隐患并给出量化计算依据；
2. **智能规划与原地改版（ECO）**：由 AI Agent 解释根因并规划分步修复，对可安全自动修复项原地执行器件替换、参数更新、补件与连线；对涉及复杂权衡或受约束锁定的冲突项主动拦截并给出工程建议；
3. **自动复验与可视化交付**：改版后经由四重自动化闸门复验（DRC、器件重叠、非目标网表不变性、`format validate`），任一失败即原子回滚；通过则交付可直接继续编辑的 `.eprj3` 工程及前后对比量化报告。

---

## 二、嘉立创 EDA CLI API 与 `.eprj3` 深度接入方式

本项目采用 **「确定性工程内核 + 多模型 AI 编排」** 架构，实质深度接入嘉立创 EDA 专业版桌面客户端（实测基于 `v4.1.126`）与 `.eprj3` 文件夹工程：

1. **无头与双向同步接入**：通过 `lceda-pro open --path <project.eprj3> --headless true` 驱动本地 `.eprj3` 文件夹工程，支持与 GUI 编辑器磁盘双向热同步；通过 `--code-file -` 管道执行脚本，规避 Windows 命令行长度与 PowerShell stdout 捕获限制。
2. **双源语义提取**：结合磁盘 `.eprj3`/`.esch2` 源数据解析与运行期 `eda.sch_Netlist.getNetlist('JLCEDA')`、`eda.sch_SourcePrimitiveComponent.get`、`eda.lib_Device.getByLcscIds` / `batchSearchDevices`，提取器件封装、阻容/精度/耐压参数及 **嘉立创基础库/扩展库属性（`JLCPCB Part Class`）**。
3. **Source API 原地改版与双等待屏障**：
   - 使用 `eda.sch_SourcePrimitiveComponent.replace` 原地替换物料（完整保留 `Unique ID`、位号与导线连接，不破坏既有 PCB 关联）；
   - 使用 `eda.sch_SourcePrimitiveComponent.add`、`eda.sch_SourcePin.getGeometry`、`eda.sch_SourcePrimitiveWire.add`、`eda.sch_SourcePrimitiveAttribute.addNetLabel` 进行精准防重叠补件与连线；
   - 每次写入后严格依次执行画布一致性屏障 `eda.sch_Document.waitForAllDocsConsistent()` 与磁盘落盘屏障 `eda.sch_SourceDocument.waitForPersistReady()`。
4. **四重自动化质量闸门与原子回滚**：
   - 修改前自动建立 `.eprj3` 目录 SHA-256 快照；
   - 修改后依次复核：`eda.sch_Drc.check(true, false, true)`（新增 ERROR=0）→ `eda.sch_Document.checkComponentOverlaps()`（新增重叠=0）→ 非目标网表不变性 Diff → `lceda-pro format validate --file <page.esch2>`（磁盘源码 0 ERROR）；
   - 任一闸门不通过自动触发毫秒级快照回滚并校验 SHA-256 一致性。

---

## 三、核心立项目标与目标验收表（可量化核验）

| 编号 | 验收项 | 权重 | 核心量化验收标准 | 客观核验证据 |
| :--- | :--- | :--- | :--- | :--- |
| **G1** | **EDA CLI 与 `.eprj3` 双向闭环** | 20% | 支持跨平台自动探测 `lceda-pro`/`easyeda-pro` (`>=4.1.118`)、无头打开 `.eprj3`、Source API 读写、双等待屏障与 `format validate` 静态校验 | `schguard doctor` 输出 + `pytest tests/integration --run-eda` 全绿日志 |
| **G2** | **6 大确定性电路与 BOM 审查规则** | 25% | 实现 R1(USB-C)、R2(I2C/UART)、R3(DCDC/LDO 电源与分压)、R4(跨压域冲突)、R5(嘉立创基础库 BOM 优化)、R6(MCU 复位/BOOT)；在公开测试集上核心预设缺陷召回率 `100%` | 离线 `pytest tests/unit` 断言 + 结构化 JSON 体检报告 |
| **G3** | **事务级可回滚自动 ECO 闭环** | 25% | 针对可自动修复缺陷完成原地替换/补件/连线改版；改版后新增 DRC ERROR=`0`、新增重叠=`0`、锁定网络变更=`0`、`format validate`=`PASS`；输出前后量化对比报告 | 修改前后 `.esch2` Diff、四重闸门复验日志与 Markdown/HTML 对比报告 |
| **G4** | **异常场景安全拦截与原子回滚** | 15% | 面对锁定器件/网络、不可降级精密料（如 `<=0.1%`）、跨压域冲突能明确拒绝违规改版并输出工程权衡建议；写入失败或闸门未通过时 `.eprj3` 自动回滚且目录 SHA-256 与修改前 100% 一致 | `case04` 专项测试运行日志与回滚 SHA-256 校验输出 |
| **G5** | **多厂商模型兼容性与双形态交付** | 15% | 提供模型无关适配层（独立 CLI Agent + 标准 `SKILL.md`）；同一代码版本与同一组测试案例下，实测通过 **`>= 6` 家主流模型厂商**（实际冲刺 8–12 家） | `docs/model-compatibility-report.md`（注明厂商/模型版本/命令/样例/通过记录） |

---

## 四、正常与异常场景验收样例（4 个自带公开 `.eprj3` 工程）

仓库 `examples/` 内置 4 个完整可打开、可复现的 `.eprj3` 测试工程（高于最低 3 个样例要求）：

1. **正常场景 1（`examples/case01_usbc_i2c_sensor` · 接口排雷 + BOM 降本）**
   - **输入故障**：USB Type-C CC1/CC2 漏接 5.1kΩ 下拉；I2C 缺上拉；3 颗通用 0603 阻容为嘉立创扩展库。
   - **预期验收**：全部检出 → 自动补全两颗独立 5.1kΩ 下拉、4.7kΩ I2C 上拉并原地替换为等效基础库料 → 四重闸门通过，DRC ERROR=0，扩展库物料减少 3 种。
2. **正常场景 2（`examples/case02_dcdc_power_bug` · 定量分压修复）**
   - **输入故障**：标称 `3V3` 降压电源反馈分压电阻配错导致理论输出 `4.12V`（误差 +24.8%），且缺输出去耦电容。
   - **预期验收**：精准计算偏差并定位反馈电阻 → 原地替换标准阻值将输出收敛至 `3.30V ± 1%`、补全去耦电容 → 复验通过并输出量化误差对照。
3. **条件变更场景（`examples/case03_esp32_minsys_review` · 约束锁定下的增量改版）**
   - **输入约束**：ESP32 最小系统存在 EN 脚缺上拉、UART 疑似接反及扩展库物料；用户额外指定 `--lock-component R10 --lock-net LED_NET`。
   - **预期验收**：锁定器件与网络在网表 Diff 中保持 0 改动，其余缺陷自动完成增量改版并复验归零。
4. **异常与边界场景（`examples/case04_conflict_and_rollback` · 拒绝违规替换 + 故障原子回滚）**
   - **输入异常**：① 5V 器件直连 3.3V MCU 引脚（跨压域冲突）；② 0.1% 高精度低温漂电阻（不可降级为 1% 基础库）；③ 强制注入触发重叠/非法格式的写入故障。
   - **预期验收**：Agent 明确拒绝降级精密电阻、对跨压域冲突给出电平转换/换器件权衡方案而非盲改；故障注入触发自动回滚，工程目录 SHA-256 校验与运行前 100% 一致。

---

## 五、与已有同类工具的实质性差异

- 相比单纯“一句话从零画原理图”的生成式脚本或官方 `easyeda-eprj3-skill`（偏新工程几何构造），**SchGuard-AI 专注存量真实工程的打样前功能电路审查、SMT 降本改版与工程安全兜底**；
- 引入软件工程的 **事务快照 + 双等待屏障 + 四重确定性复验闸门**，解决 AI 直接修改硬件工程“幻觉误改、破坏已有连接、改坏文件难回退”的核心痛点；
- 采用厚确定性工具内核 + 弱模型容错 JSON Schema 编排，让多厂商不同能力层级的模型均可稳定复现同一套真实硬件改版任务。
