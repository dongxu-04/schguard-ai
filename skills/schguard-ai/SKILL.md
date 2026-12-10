---
name: schguard-ai
description: >-
  Inspect EasyEDA Pro / JLCEDA Pro schematics (both live already-open desktop
  windows via --attach and local .eprj3 folder projects) for functional circuit
  and BOM defects (USB-C CC pull-downs, I2C pull-ups, DCDC divider math,
  L1 supply-range & LDO dropout, voltage-domain conflicts, JLCPCB Basic Part
  cost optimization, MCU reset/boot), learn unknown IC specs on-demand from
  local datasheets, and execute transactional, auto-verified, rollback-safe ECO
  revisions via the lceda-pro CLI Source API.
---

# SchGuard-AI Skill

Use this skill when the user wants to inspect or safely revise a schematic in
EasyEDA Pro / 嘉立创EDA专业版 — **either right inside an already-open JLCEDA Pro
desktop window (after saving) or on a local `.eprj3` folder project**.

## Prerequisites

1. EasyEDA Pro / JLCEDA Pro desktop client `v4.1.118+` installed locally.
2. `schguard` CLI available on `PATH` (or via project venv `schguard-ai`).

## Mode A: Host-Native Agent Workflow (Recommended — Zero Extra API Key!)

When running inside an AI coding host (Antigravity, Claude Code, Cursor, Codex),
**the host model itself acts as the reasoning brain** — no secondary LLM API key
is needed.

### Fast Path: Live Inspection of an Already-Open JLCEDA Pro Window (`--attach`)

When the user says "检查我刚画完/正在打开的原理图有没有问题" without giving a path:

1. **Discover open desktop windows (never closes user windows)**:
   ```bash
   schguard sessions --json
   ```
   If multiple `origin: "user"` windows are open, ask the user which one or pick
   the one matching their mentioned board name (`--session <prefix>`).

2. **Run non-destructive read-only R1–R6 audit + DRC + overlap check directly on the live window**:
   ```bash
   schguard check --attach --with-plan --json
   # or when multiple windows are open:
   schguard check --session <session_prefix> --with-plan --json
   ```
   - Works for **both** local `.eprj3` folder projects and cloud/standard projects!
   - **Never closes or destroys the user's open JLCEDA Pro window.**
   - Inspect `audit.findings` and `candidate_eco_ops` (`ECO-01`, `ECO-02`, ...).
   - If `R3_DCDC_VREF_UNKNOWN` appears and a local datasheet PDF/text exists,
     read the datasheet to extract the official `Vref` and save a quoted
     `ChipSpecCard` JSON under `<project>/.schguard_cache/chips/`.
   - Present concrete engineering findings (root cause, affected designators/nets,
     and suggested fix) in clear Chinese.

3. **Execute ONLY user-approved ECO operations under snapshot & 4 gates**:
   - Note: Transactional auto-ECO with SHA-256 disk snapshot and `format validate`
     requires a **local `.eprj3` folder project**. If the open window is a cloud
     project (`local_eprj3: false`), stop after read-only diagnosis and instruct
     the user to save as a local `.eprj3` project if they want automated edits.
   - For a local `.eprj3` project, prefer `--output-dir` first (safe side-by-side
     copy that leaves the open window untouched), or `--attach` for live hot-sync:
     ```bash
     # Safe copy from an already-open local .eprj3 window (flushes edits first):
     schguard fix --attach --output-dir <path/to/revised_copy> \
       --lock-component R10 --lock-net LED_NET \
       --approve-op ECO-01 --approve-op ECO-02

     # Or direct project path workflow:
     schguard check <path/to/project.eprj3> --with-plan --json
     schguard fix <path/to/project.eprj3> --output-dir <path/to/revised_copy> \
       --approve-op ECO-01
     ```
   - Every write runs inside a guaranteed-rollback SHA-256 directory snapshot with
     4 deterministic gates:
     `waitForAllDocsConsistent()` -> incremental new-DRC error diff (`0` new errors)
     -> multi-page `checkComponentOverlaps()` -> locked & non-target netlist invariance
     -> `waitForPersistReady()` -> `lceda-pro format validate`. Any gate failure or
     mid-transaction crash triggers an automatic SHA-256 verified rollback without
     closing the user's GUI window.

## Mode B: Standalone Multi-Model CLI Agent & Benchmark Matrix

Use standalone mode when running headless automation or multi-vendor benchmarking:

```bash
# 1. Verify local EDA CLI environment & model vendors
schguard doctor --json
schguard providers

# 2. Live AI review of an already-open schematic window (read-only dry-run)
schguard agent --attach --dry-run --vendor deepseek \
  --prompt "请检查当前打开的原理图，列出所有电气隐患和 BOM 降本建议"

# 3. End-to-end single-session Agent on local .eprj3 (auto-learns local datasheets)
schguard agent examples/case05_unknown_ic_datasheet \
  --output-dir /tmp/case05_fixed \
  --vendor deepseek --model deepseek-chat \
  --prompt "请先学习芯片数据手册并修复电源反馈分压问题"

# 4. Same-version, same-case multi-vendor compatibility benchmark
schguard bench --config bench/providers.local.yaml \
  --include-datasheet-case \
  --out docs/model-compatibility-report.md
```
