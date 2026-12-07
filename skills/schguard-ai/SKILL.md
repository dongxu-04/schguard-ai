---
name: schguard-ai
description: >-
  Inspect EasyEDA Pro / JLCEDA Pro (.eprj3) schematics for functional circuit
  and BOM defects (USB-C CC pull-downs, I2C pull-ups, DCDC divider math,
  voltage-domain conflicts, JLCPCB Basic Part cost optimization, MCU reset/boot)
  and execute transactional, auto-verified, rollback-safe ECO revisions via
  the lceda-pro CLI Source API.
---

# SchGuard-AI Skill

Use this skill when working on a local EasyEDA Pro / 嘉立创EDA专业版 `.eprj3`
folder project to perform pre-fab engineering review and rollback-safe ECO
revisions.

## Prerequisites

1. EasyEDA Pro / JLCEDA Pro desktop client `v4.1.118+` installed locally.
2. `schguard-ai` installed in Python `>=3.11` (`pip install -e .`).

## Standard Workflow

1. **Check local EDA environment**:
   ```bash
   schguard doctor
   ```
   Verify `ok: true` and `version >= 4.1.118`. Never proceed on broken paths
   containing unsupported characters or missing CLI binaries.

2. **Inspect schematic & run deterministic rules** (read-only):
   ```bash
   schguard inspect <path/to/project.eprj3> --json
   ```

3. **Run transactional ECO revision with guardrails**:
   ```bash
   schguard fix <path/to/project.eprj3> --goal "<engineering goal>" \
     --lock-component "<R_PREC>" --lock-net "<LOCKED_NET>"
   ```
   Every write is protected by a directory snapshot and four verification gates:
   `waitForAllDocsConsistent()` -> `sch_Drc.check()` -> `checkComponentOverlaps()`
   -> non-target netlist invariance diff -> `waitForPersistReady()` ->
   `lceda-pro format validate`. Any failure triggers an automatic atomic rollback.

4. **Review report**:
   Inspect the generated Markdown/HTML ECO diff report and before/after PNG
   snapshots before handing off to manufacturing.
