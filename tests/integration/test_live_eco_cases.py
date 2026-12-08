"""Live end-to-end transactional ECO & atomic rollback integration tests across all 4 example boards."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from schguard.agent import build_provider_config
from schguard.bench import DEFAULT_BENCH_CASES, render_compatibility_markdown, run_benchmark_matrix
from schguard.eco import compute_manifest, execute_eco_transaction, manifest_digest, write_eco_reports

EXAMPLES_ROOT = Path(__file__).resolve().parent.parent.parent / "examples"


@pytest.mark.eda
def test_live_eco_case01_usbc_i2c_and_bom_cost_reduction(tmp_path: Path) -> None:
    """Case 01: auto-fix 2x USB-C CC, 2x I2C pull-ups, and 3x Extended->Basic BOM parts + PNG report."""
    board = tmp_path / "case01_usbc_i2c_sensor"
    shutil.copytree(EXAMPLES_ROOT / "case01_usbc_i2c_sensor", board)
    rep_dir = tmp_path / "reports_case01"

    res = execute_eco_transaction(
        board,
        headless=True,
        export_screenshots=True,
        report_dir=rep_dir,
    )
    md_p, html_p, json_p = write_eco_reports(res, rep_dir)

    assert res.status == "COMMITTED", f"Unexpected status={res.status}, rollback={res.rollback_reason}"
    assert all(g.passed for g in res.gates)
    assert res.audit_before.critical_or_error_count == 4
    assert res.audit_after is not None
    assert res.audit_after.critical_or_error_count == 0
    assert res.extended_parts_before == 3
    assert res.extended_parts_after == 0
    assert res.estimated_smt_fee_saved_cny == 60
    assert res.drc_errors_after == 0
    assert res.overlaps_after == 0
    assert md_p.is_file() and html_p.is_file() and json_p.is_file()


@pytest.mark.eda
def test_live_eco_case02_dcdc_fb_divider_and_decoupling(tmp_path: Path) -> None:
    """Case 02: auto-fix SY8113 FB divider (6.60V -> 3.42V) & decoupling caps; block AMS1117 dropout."""
    board = tmp_path / "case02_dcdc_power_bug"
    shutil.copytree(EXAMPLES_ROOT / "case02_dcdc_power_bug", board)

    res = execute_eco_transaction(
        board,
        headless=True,
        export_screenshots=False,
        report_dir=tmp_path / "reports_case02",
    )

    assert res.status == "COMMITTED", f"Unexpected status={res.status}, rollback={res.rollback_reason}"
    assert all(g.passed for g in res.gates)
    before_ids = {f.rule_id for f in res.audit_before.findings}
    assert "R3_DCDC_FB_DIVIDER_ERROR" in before_ids
    assert "R3_LDO_DROPOUT_INSUFFICIENT" in before_ids
    assert "R3_POWER_MISSING_DECOUPLING" in before_ids

    assert res.audit_after is not None
    after_ids = {f.rule_id for f in res.audit_after.findings}
    # FB divider error and missing decoupling must be resolved to zero
    assert "R3_DCDC_FB_DIVIDER_ERROR" not in after_ids
    assert "R3_POWER_MISSING_DECOUPLING" not in after_ids
    # LDO dropout must remain safely untouched for manual tradeoff
    assert "R3_LDO_DROPOUT_INSUFFICIENT" in after_ids


@pytest.mark.eda
def test_live_eco_case03_esp32_locked_constraints_invariance(tmp_path: Path) -> None:
    """Case 03: auto-fix ESP32 EN RC & unlocked R11 while preserving locked R10 and LED_NET 100%."""
    board = tmp_path / "case03_esp32_minsys_review"
    shutil.copytree(EXAMPLES_ROOT / "case03_esp32_minsys_review", board)

    res = execute_eco_transaction(
        board,
        locked_components=["R10"],
        locked_nets=["LED_NET"],
        headless=True,
        export_screenshots=False,
        report_dir=tmp_path / "reports_case03",
    )

    assert res.status == "COMMITTED", f"Unexpected status={res.status}, rollback={res.rollback_reason}"
    assert all(g.passed for g in res.gates)
    before_ids = {f.rule_id for f in res.audit_before.findings}
    assert "R6_MCU_RESET_MISSING_PULLUP" in before_ids

    assert res.audit_after is not None
    after_ids = {f.rule_id for f in res.audit_after.findings}
    assert "R6_MCU_RESET_MISSING_PULLUP" not in after_ids
    # R10 remained locked and extended (1 remaining), while unlocked R11 was converted to Basic Part
    assert res.extended_parts_before == 2
    assert res.extended_parts_after == 1
    assert any(op.target == "R11" and op.status == "APPLIED" and op.new_lcsc == "C21190" for op in res.operations)
    assert all(op.target != "R10" for op in res.operations)


@pytest.mark.eda
def test_live_eco_case04_precision_protection_and_atomic_rollback(tmp_path: Path) -> None:
    """Case 04: refuse downgrading 0.1% precision resistor & 5V/3.3V conflict; prove SHA-256 rollback on fault."""
    board = tmp_path / "case04_conflict_and_rollback"
    shutil.copytree(EXAMPLES_ROOT / "case04_conflict_and_rollback", board)
    initial_digest = manifest_digest(compute_manifest(board))

    # 1. Normal run: all items are protected/manual tradeoffs -> NO_OP with zero disk mutation
    res_noop = execute_eco_transaction(
        board,
        headless=True,
        export_screenshots=False,
        report_dir=tmp_path / "reports_case04_noop",
    )
    assert res_noop.status == "NO_OP"
    ids = {f.rule_id for f in res_noop.audit_before.findings}
    assert "R4_CROSS_VOLTAGE_DOMAIN_DIRECT" in ids
    assert "R5_BOM_PRECISION_PROTECTED" in ids
    assert all(not f.auto_fixable for f in res_noop.audit_before.findings)
    assert manifest_digest(compute_manifest(board)) == initial_digest

    # 2. Fault-injected run: overlap violation triggers G2_OVERLAP failure and exact SHA-256 rollback
    res_rb = execute_eco_transaction(
        board,
        headless=True,
        export_screenshots=False,
        report_dir=tmp_path / "reports_case04_rollback",
        simulate_fault=True,
    )
    assert res_rb.status == "ROLLED_BACK"
    g2 = next(g for g in res_rb.gates if g.gate_id == "G2_OVERLAP")
    assert g2.passed is False
    assert res_rb.final_digest == res_rb.baseline_digest == initial_digest
    assert manifest_digest(compute_manifest(board)) == initial_digest


@pytest.mark.eda
def test_live_bench_matrix_pipeline_case03_natural_language_locks(tmp_path: Path) -> None:
    """Verify full Agent + Bench sandbox pipeline on live case03 using offline mock provider."""
    case03 = [c for c in DEFAULT_BENCH_CASES if c.case_id == "case03_esp32_minsys_review"]
    mock_cfg = build_provider_config("mock")
    matrix = run_benchmark_matrix(
        [mock_cfg],
        EXAMPLES_ROOT,
        artifacts_dir=tmp_path / "bench_artifacts",
        cases=case03,
        headless=True,
        export_screenshots=False,
    )
    assert len(matrix.vendors) == 1
    v = matrix.vendors[0]
    assert v.status == "PASSED", f"Bench failed: {v.case_outcomes}"
    assert v.cases_passed == 1
    # Mock vendor must NOT be counted as a real vendor in verified_vendor_count
    assert matrix.verified_vendor_count == 0
    md = render_compatibility_markdown(matrix, cases=case03)
    assert "case03_esp32_minsys_review" in md
    assert "PASS" in md

