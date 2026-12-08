---
name: schguard-ai
description: >-
  Inspect EasyEDA Pro / JLCEDA Pro (.eprj3) schematics for functional circuit
  and BOM defects (USB-C CC pull-downs, I2C pull-ups, DCDC divider math,
  voltage-domain conflicts, JLCPCB Basic Part cost optimization, MCU reset/boot)
  and execute transactional, auto-verified, rollback-safe ECO revisions via
  the lceda-pro CLI Source API and multi-vendor AI Agent orchestration.
---

# SchGuard-AI Skill

Use this skill when working on a local EasyEDA Pro / 嘉立创EDA专业版 `.eprj3`
folder project to perform pre-fab engineering review and rollback-safe ECO
revisions.

## Prerequisites

1. EasyEDA Pro / JLCEDA Pro desktop client `v4.1.118+` installed locally.
2. `schguard-ai` installed in Python `>=3.11` (`pip install -e .`).

## Standard Workflow

1. **Check local EDA environment & model providers**:
   ```bash
   schguard doctor
   schguard providers
   ```
   Verify `ok: true` and `version >= 4.1.118`.

2. **Inspect schematic & run R1–R6 deterministic rules** (read-only):
   ```bash
   schguard check <path/to/project.eprj3> --json
   ```

3. **Run multi-vendor AI Agent end-to-end (natural language -> review -> transactional ECO)**:
   ```bash
   schguard agent <path/to/project.eprj3> \
     --vendor deepseek --model deepseek-chat \
     --prompt "请修复电源与接口缺陷并替换为嘉立创基础库，但锁定 R10 与 LED_NET 禁止修改"
   ```
   Every write is protected by a SHA-256 directory snapshot and four verification gates:
   `waitForAllDocsConsistent()` -> `sch_Drc.check()` -> `checkComponentOverlaps()`
   -> locked & non-target netlist invariance diff -> `waitForPersistReady()` ->
   `lceda-pro format validate`. Any failure triggers an automatic atomic rollback.

4. **Run multi-vendor compatibility benchmark (same version, same test cases)**:
   ```bash
   schguard bench --config bench/providers.local.yaml --out docs/model-compatibility-report.md
   ```
