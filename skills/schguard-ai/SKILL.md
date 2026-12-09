---
name: schguard-ai
description: >-
  Inspect EasyEDA Pro / JLCEDA Pro (.eprj3) schematics for functional circuit
  and BOM defects (USB-C CC pull-downs, I2C pull-ups, DCDC divider math,
  L1 supply-range & LDO dropout, voltage-domain conflicts, JLCPCB Basic Part
  cost optimization, MCU reset/boot), learn unknown IC specs on-demand from
  local datasheets, and execute transactional, auto-verified, rollback-safe ECO
  revisions via the lceda-pro CLI Source API.
---

# SchGuard-AI Skill

Use this skill when working on a local EasyEDA Pro / 嘉立创EDA专业版 `.eprj3`
folder project to perform pre-fab engineering review, on-demand chip datasheet
verification, and rollback-safe ECO revisions.

## Prerequisites

1. EasyEDA Pro / JLCEDA Pro desktop client `v4.1.118+` installed locally.
2. `schguard-ai` installed in Python `>=3.11` (`pip install -e .`).

## Mode A: Host-Native Agent Workflow (Recommended — Zero Extra API Key!)

When running inside an AI coding host (Claude Code, Cursor, Codex, Antigravity),
**the host model itself acts as the reasoning brain** — no secondary LLM API key
is needed:

1. **Verify local EDA CLI environment**:
   ```bash
   schguard doctor --json
   ```
   Confirm `"ok": true` and `version >= 4.1.118`.

2. **Run deterministic R1–R6 audit + pre-compiled candidate ECO list (read-only)**:
   ```bash
   schguard check <path/to/project.eprj3> --with-plan --json
   ```
   - Inspect `audit.findings` and `candidate_eco_ops` (`ECO-01`, `ECO-02`, ...).
   - If `R3_DCDC_VREF_UNKNOWN` appears and a datasheet PDF/text exists under
     `<project>/datasheets/`, read the datasheet to extract the official `Vref`
     and save a quoted `ChipSpecCard` JSON under `<project>/.schguard_cache/chips/`.
   - Review every candidate `op_id` against the user's natural-language
     constraints (locked components/nets, semantic restrictions, tradeoffs).

3. **Execute ONLY host-approved ECO operations under snapshot & 4 gates**:
   ```bash
   # Use --output-dir to keep the original project untouched when testing
   schguard fix <path/to/project.eprj3> \
     --output-dir <path/to/revised_copy> \
     --lock-component R10 --lock-net LED_NET \
     --approve-op ECO-01 --approve-op ECO-02
   ```
   Every write runs inside a guaranteed-rollback SHA-256 directory snapshot with
   4 deterministic gates:
   `waitForAllDocsConsistent()` -> incremental new-DRC error diff (`0` new errors)
   -> multi-page `checkComponentOverlaps()` -> locked & non-target netlist invariance
   -> `waitForPersistReady()` -> `lceda-pro format validate`. Any gate failure or
   mid-transaction crash triggers an automatic SHA-256 verified rollback.

## Mode B: Standalone Multi-Model CLI Agent & Benchmark Matrix

Use standalone mode when running headless automation or multi-vendor benchmarking:

```bash
# 1. Inspect available model vendors & API key readiness
schguard providers

# 2. Run end-to-end single-session Agent (auto-learns local datasheets when needed)
schguard agent examples/case05_unknown_ic_datasheet \
  --output-dir /tmp/case05_fixed \
  --vendor deepseek --model deepseek-chat \
  --prompt "请先学习芯片数据手册并修复电源反馈分压问题"

# 3. Run same-version, same-case multi-vendor compatibility benchmark
schguard bench --config bench/providers.local.yaml \
  --include-datasheet-case \
  --out docs/model-compatibility-report.md
```
