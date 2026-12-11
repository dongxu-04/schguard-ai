---
name: schguard-ai
description: >-
  Deep hardware audit and rollback-safe ECO revision for EasyEDA Pro / JLCEDA Pro
  schematics (already-open live desktop windows via --attach for .eprj2, cloud, or
  local .eprj3 projects, scoped cleanly to the active board). Combines a deterministic
  R1–R6 engine (USB-C, I2C, power-tree/DCDC/LDO/current-bottleneck/bulk-cap,
  cross-voltage domain & unclamped series links, JLCPCB Basic Part BOM optimization
  with precision/low-ohm/high-power protection, MCU reset/boot/aux-power floating)
  with a mandatory host-LLM second-stage topology & datasheet deep review via
  `schguard context`, followed by transactional SHA-256 snapshot + 4-gate ECO edits.
---

# SchGuard-AI Skill

Use this skill when the user wants to inspect, deeply review, or safely revise a
schematic in EasyEDA Pro / 嘉立创EDA专业版 — **either directly inside an already-open
JLCEDA Pro desktop window (`.eprj2` / cloud / `.eprj3`, automatically scoped to the
active board's schematic pages) or on a local `.eprj3` folder project**.

## Prerequisites

1. EasyEDA Pro / JLCEDA Pro desktop client `v4.1.118+` installed locally.
2. `schguard` CLI available on `PATH` (or via project venv `schguard-ai`).

## Mode A: Dual-Engine Host-Native Workflow (Recommended — Zero Extra API Key!)

When running inside an AI coding host (Antigravity, Claude Code, Cursor, Codex),
**do NOT act as a mere announcer of Stage 1 rule output**. Run the mandatory
**Three-Stage Dual-Engine Protocol**:

```
Stage 1: Deterministic Engine (`schguard check`)   -> High-confidence baseline, DRC summary, coverage disclosure
Stage 2: Host Deep Review     (`schguard context`) -> Full topology, power paths, analog/IC math, page notes, local datasheets
Stage 3: Role-Screened ECO    (`schguard fix`)     -> Only user-approved op_ids, transactional SHA-256 snapshot + 4 gates
```

> **CRITICAL RULE — Never Give False Reassurance**
> Even if Stage 1 reports `critical_or_error_count == 0`, you are **strictly forbidden**
> from concluding "原理图无电气隐患 / 未发现明显问题" until Stage 2 (`schguard context` +
> [references/deep-review-checklist.md](references/deep-review-checklist.md)) has been completed.

---

### Stage 1: Deterministic Baseline & Scope Verification (`check`)

1. **Discover open desktop windows (never closes user windows)**:
   ```bash
   schguard sessions --json
   ```
   If multiple `origin: "user"` windows are open, pick the one matching the user's
   target board (`--session <prefix>`) or ask the user to confirm.

2. **Run board-scoped read-only audit + candidate ECO plan**:
   ```bash
   schguard check --attach --with-plan --json
   # Target a specific board inside a multi-board project (e.g. v7, Board1):
   schguard check --attach --board <board_name> --with-plan --json
   # Zero tab-switching mode if the user does not want GUI flashing:
   schguard check --attach --no-page-switch --with-plan --json
   # Or local .eprj3 path:
   schguard check <path/to/project.eprj3> --with-plan --json
   ```
   - **Board-level isolation**: By default, opening any schematic page or PCB tab of a
     board (e.g., `v7`) scans **all schematic pages of that board only** (e.g., `V2_1`'s
     4 pages), automatically excluding other boards and legacy schematics in the same
     project, and restores the user's original tab upon completion.
   - **Inspect transparency fields FIRST**:
     - `audit.board_name`, `audit.schematic_name`, `audit.pages_scanned`,
       `audit.other_schematics_in_project`
     - `audit.l1_metadata_loaded` and `audit.coverage_notes` (note `.eprj2` / cloud L1 gaps)
     - `audit.drc_summary` (check `errors` and `actionable_warnings` such as
       `SHOWDANDLING`, `CHECKFLOATPIN`, `ATTRMATCHCODE`, `OBJECTOUTSIDESHEET`;
       `NETOBJECTONGRID` drafting noise is pre-collapsed to counts)
     - `audit.findings` and `candidate_eco_ops` (`ECO-01`, `ECO-02`, ...).

---

### Stage 2: Mandatory Host-LLM Deep Hardware Review (`context`)

Immediately after Stage 1, fetch the compact full-board topology pack:

```bash
schguard context --attach --json
# Or auto-fetch missing key IC datasheets from LCSC/vendor into global cache:
schguard context --attach --fetch-datasheets --json
# Or fetch specific LCSC IDs / inspect the global datasheet cache on demand:
schguard datasheet fetch C511310 C19271988 --json
schguard datasheet fetch --attach --json
schguard datasheet cache
# Or write to a scratch file if very large:
schguard context --attach --out <scratch_dir>/context.json
# Or for a specific board / offline .eprj3 / netlist JSON:
schguard context --attach --board <board_name> --json
schguard context <path/to/project.eprj3> --json
```

Read [references/deep-review-checklist.md](references/deep-review-checklist.md) and
systematically cross-examine every section of the returned `SchematicContextPack`:

1. `power_rails` & `power_path_series_elements`: trace battery/USB/solar inputs through
   every switch, fuse, diode, MOSFET, optocoupler/relay, inductor, and regulator; verify
   current ratings against actual peak loads.
2. `local_datasheets`, `cached_datasheets` & `missing_ic_datasheets` (**3-tier datasheet
   resolution**):
   - Tier 1 (`local_datasheets`): proactively read local PDFs/manuals discovered next to
     the project (especially plug-in module manuals connected via generic headers, e.g.,
     cellular/4G modules, which cannot be identified by a header's LCSC ID).
   - Tier 2 (`cached_datasheets`): read already-cached official IC PDFs under
     `~/.cache/schguard/datasheets/` (zero network latency).
   - Tier 3 (`missing_ic_datasheets`): whenever a key IC's electrical limits, feedback
     formula, dropout, slew-rate, or pinout is uncertain, run
     `schguard datasheet fetch <LCSC_ID...>` (or pass `--fetch-datasheets` to `context`)
     to pull the official PDF directly into the global cache before quoting specs.
   - If Stage 1 emitted `R3_DCDC_VREF_UNKNOWN`, extract the official `Vref` with page
     quote and save a `ChipSpecCard` JSON under `<project>/.schguard_cache/chips/`.
3. `active_components` & `passive_connections`: audit regulator/charger formulas,
   op-amp stability/capacitive loads/slew-rate vs target frequency, RC filter ordering,
   cross-domain clamping, and bus pull-ups/ESD.
4. `single_pin_nets` & `drc_summary`: separate real floating power/control pins (e.g.,
   `VBAT`, `VDDA`, `EN`) from intentionally unused GPIOs.
5. `page_annotations`: verify designer notes on the schematic against actual component
   values and MPNs (catch copy-paste / part-substitution mismatches such as a note
   claiming 100kHz while RC values yield 15kHz, or naming an old op-amp MPN).

**Reporting Format**:
- Clearly state the **Audit Scope & Coverage** at the top (board name, schematic name,
  scanned pages, skipped boards/schematics, whether L1 `.esch2` metadata was loaded).
- Separate findings clearly into:
  1. **确定性规则引擎发现（Stage 1）** — exact `rule_id`, designators/nets, DRC evidence;
  2. **宿主深度拓扑/手册推理发现（Stage 2）** — organized by `P0 (必改/烧板或不工作)` /
     `P1 (功能/精度/可靠性隐患)` / `P2 (工艺/BOM/可维护性)` with quantitative math
     (formulas, calculated voltages/currents/frequencies, and datasheet citations).

---

### Stage 3: Role-Screened, User-Approved Transactional ECO (`fix`)

Before presenting `candidate_eco_ops` to the user:
1. **Screen every R5 BOM ECO by circuit role** (using `context.passive_connections` and
   Stage 2 analysis):
   - Flag/exclude resistors serving as current-sense shunts (`≤1Ω`), elevated-power SMD
     parts, precision gain/bridge/reference dividers, or C0G/NP0 timing/oscillator caps.
   - Highlight `reuses_existing_board_part: true` (`preferred_lcsc`) candidates first so
     the user consolidates SMT feeders on parts already present on the board.
2. **Respect write boundaries**:
   - Transactional auto-ECO with SHA-256 snapshot and `format validate` requires a
     **local `.eprj3` folder project** (`is_local_eprj3: true`).
   - If the open window is `.eprj2` or cloud (`is_local_eprj3: false`), **stop after
     read-only diagnosis** and instruct the user to save as a local `.eprj3` project if
     they want automated edits.
   - `--output-dir` must be a new or empty directory outside the source project. A
     directory that already holds files not created by SchGuard is refused rather than
     overwritten (`OUTPUT_DIR_NOT_OWNED`); one that overlaps the source project is
     rejected (`OUTPUT_DIR_OVERLAPS_SOURCE`). Pick another empty directory and retry.
3. **Execute ONLY user-approved operations** (prefer `--output-dir` first for a safe copy):
   Run `schguard check <project> --with-plan` first. It lists every candidate with a content
   fingerprint, e.g. `ECO-01@3fa9c2d1`, and `--approve-op` takes exactly that ID:
   ```bash
   # Safe copy from an already-open local .eprj3 window (flushes edits first):
   schguard fix --attach --output-dir <path/to/revised_copy> \
     --lock-component R10 --lock-net LED_NET \
     --approve-op ECO-01@3fa9c2d1 --approve-op ECO-02@8c41b0e7

   # Or direct local .eprj3 path:
   schguard fix <path/to/project.eprj3> --output-dir <path/to/revised_copy> \
     --approve-op ECO-01@3fa9c2d1
   ```
   The fingerprint covers the rule, action, targets and parameters of the operation. `fix`
   re-compiles the plan from the project as it is when it runs, so the ID is only accepted
   when the operation it names is still the same one the user saw:
   - `ECO-01@3fa9c2d1` (number and fingerprint): both must match.
   - `3fa9c2d1` (fingerprint only): selects every operation with that content.
   - `ECO-01` (number only): accepted in interactive use with a yellow warning, because the
     number alone cannot tell whether the operation behind it changed; rejected under `--json`.
   - Any ID that matches nothing (for example after the project was edited following `check`)
     ends the run with exit code 1: nothing is executed and no report is written. The message
     lists the IDs that are valid right now; run `check --with-plan` again and re-approve.
   Every write runs inside a SHA-256 directory snapshot guarded by 4 deterministic gates:
   `waitForAllDocsConsistent()` -> incremental DRC error diff (`0` new errors)
   -> scoped `checkComponentOverlaps()` -> locked & non-target netlist invariance
   -> `waitForPersistReady()` -> `lceda-pro format validate`. Any failure triggers an
   automatic SHA-256 verified rollback without closing the user's GUI window.

---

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
