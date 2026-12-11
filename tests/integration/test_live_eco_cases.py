"""Live end-to-end transactional ECO, floating-pin stubbing, single-session Agent & datasheet learning tests."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from schguard.agent import build_provider_config, run_agent
from schguard.bench import (
    CASE05_DATASHEET_BENCH_CASE,
    DEFAULT_BENCH_CASES,
    render_compatibility_markdown,
    run_benchmark_matrix,
)
from schguard.eco import compute_manifest, execute_eco_transaction, manifest_digest, write_eco_reports
from schguard.eda import EdaClient

EXAMPLES_ROOT = Path(__file__).resolve().parent.parent.parent / "examples"
FIXTURES_ROOT = Path(__file__).resolve().parent.parent / "fixtures"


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

    # Verify engineer-grade schematic aesthetics: native Power/Ground NetFlags, vertical passives,
    # zero rail text NetLabels, zero off-grid warnings, and zero A4 title-block intrusions!
    eda = EdaClient()
    with eda.session(board, headless=True) as h:
        elems = eda.get_elements_in_region(h)
        _, drc_after_check, _ = eda.collect_baseline(h)
        flags = [e for e in elems if e.type == "NetFlag"]
        labels = [e for e in elems if e.type == "NetLabel"]
        added_res = [e for e in elems if e.type == "Component" and e.designator in {"R901", "R902", "R903", "R904"}]
        assert len(added_res) == 4
        assert any(f.net == "GND" for f in flags), "Missing native GND NetFlag symbol"
        assert any(f.net == "3V3" for f in flags), "Missing native 3V3 Power NetFlag symbol"
        assert not any((lbl.net or lbl.text).upper() in {"GND", "3V3", "VBUS"} for lbl in labels), (
            f"Found forbidden rail NetLabel instead of NetFlag: {[lbl.net or lbl.text for lbl in labels]}"
        )
        for comp in added_res:
            assert comp.x is not None and comp.y is not None
            assert int(comp.rotation) % 180 == 90, f"{comp.designator} not vertical: rot={comp.rotation}"
            assert comp.x % 5 == 0 and comp.y % 5 == 0, f"{comp.designator} off-grid: ({comp.x}, {comp.y})"
            # Strictly outside A4 title block [435..1170, 0..220]
            assert not (comp.x + 50 > 435.0 and comp.y - 55 < 220.0), (
                f"{comp.designator} intruded into A4 Title Block at ({comp.x}, {comp.y})"
            )
        offgrid = [v for v in drc_after_check.violations if v.rule.upper() == "NETOBJECTONGRID"]
        assert len(offgrid) == 0, f"Unexpected NETOBJECTONGRID warnings: {len(offgrid)}"


@pytest.mark.eda
def test_live_eco_case02_dcdc_fb_divider_sub_1pct_and_decoupling(tmp_path: Path) -> None:
    """Case 02: auto-fix SY8113 FB divider via single 22k Basic swap (6.60V -> 3.327V, +0.83%) & decoupling."""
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

    # Verify optimal single-resistor Basic Part swap on R2 -> C31850 (22k) achieving <1% error
    assert any(o.target == "R2" and o.new_lcsc == "C31850" and o.status == "APPLIED" for o in res.operations)

    assert res.audit_after is not None
    after_ids = {f.rule_id for f in res.audit_after.findings}
    assert "R3_DCDC_FB_DIVIDER_ERROR" not in after_ids
    assert "R3_POWER_MISSING_DECOUPLING" not in after_ids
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
def test_live_eco_floating_usbc_cc_pins_get_auto_stubbed_and_connected(tmp_path: Path) -> None:
    """P0 regression: truly floating Type-C CC1/CC2 pins (net=='') get auto-stubbed & wired with 0 DRC error."""
    board = tmp_path / "floating_usbc"
    shutil.copytree(FIXTURES_ROOT / "minimal_board", board)

    eda = EdaClient()
    with eda.session(board, headless=True) as h:
        d_usbc = eda.get_device_by_lcsc(h, "C2765186")
        eda.add_component(h, library_uuid=d_usbc.library_uuid, name=d_usbc.name, x=450, y=420, designator="J1")
        eda.wait_dual_barriers(h)

    res = execute_eco_transaction(board, headless=True, export_screenshots=False, report_dir=tmp_path / "rep_float")
    assert res.status == "COMMITTED", f"Failed floating-pin ECO: {res.rollback_reason}"
    assert all(g.passed for g in res.gates)
    assert res.audit_after is not None
    assert not any(f.rule_id == "R1_USBC_CC_MISSING_PULLDOWN" for f in res.audit_after.findings)
    assert res.drc_errors_after == 0


@pytest.mark.eda
def test_live_agent_single_session_and_case05_datasheet_pdf_learning(tmp_path: Path) -> None:
    """Verify single EDA session reuse (1 open, not 2) AND live L3 datasheet PDF learning on case05."""
    # 1. Verify single-session reuse on case03
    board3 = tmp_path / "case03_single"
    shutil.copytree(EXAMPLES_ROOT / "case03_esp32_minsys_review", board3)

    open_calls = {"n": 0}
    eda = EdaClient()
    orig_open = eda.open_project

    def counting_open(*args, **kwargs):
        open_calls["n"] += 1
        return orig_open(*args, **kwargs)

    eda.open_project = counting_open  # type: ignore[method-assign]
    mock_cfg = build_provider_config("mock")
    res3 = run_agent(
        board3,
        "请审查并自动修复这块 ESP32-S3 最小系统板的复位电路和扩展库物料，但请严格锁定器件 R10 和网络 LED_NET 禁止任何改动。",
        mock_cfg,
        headless=True,
        export_screenshots=False,
        report_dir=tmp_path / "agent_case03",
        eda_client=eda,
    )
    assert open_calls["n"] == 1, f"Expected single EDA session reuse, got {open_calls['n']} opens"
    assert res3.eco_report is not None and res3.eco_report.status == "COMMITTED"

    # 2. Verify live case05 unknown IC -> PDF datasheet learning -> 0.800V -> 15k Basic fix via Bench runner
    matrix = run_benchmark_matrix(
        [mock_cfg],
        EXAMPLES_ROOT,
        artifacts_dir=tmp_path / "bench_artifacts",
        cases=[CASE05_DATASHEET_BENCH_CASE],
        headless=True,
        export_screenshots=False,
    )
    assert len(matrix.vendors) == 1
    v = matrix.vendors[0]
    assert v.status == "PASSED", f"Case05 bench failed: {v.case_outcomes}"
    assert matrix.verified_vendor_count == 0
    md = render_compatibility_markdown(matrix, cases=[CASE05_DATASHEET_BENCH_CASE])
    assert "case05_unknown_ic_datasheet" in md
    assert "PASS" in md


@pytest.mark.eda
def test_live_attach_preserves_open_session_for_check_and_rollback(tmp_path: Path) -> None:
    """Verify --attach inspects an open session without closing it, even across rollback."""
    board = tmp_path / "case01_attached"
    shutil.copytree(EXAMPLES_ROOT / "case01_usbc_i2c_sensor", board)
    initial_digest = manifest_digest(compute_manifest(board))

    eda = EdaClient()
    outer = eda.open_project(board, headless=True)
    try:
        # Attach by exact session_id prefix -> read-only baseline check
        with eda.attached_session(session_id=outer.session_id[:8]) as attached:
            assert attached.owned_by_cli is False
            assert attached.is_local_eprj3 is True
            nl, drc, ov = eda.collect_baseline(attached)
            assert len(nl.get("components") or {}) >= 4
            assert drc.error_count == 0
            assert ov.overlap_count == 0

        # Exiting attached_session MUST keep the outer window alive
        alive_ids = {s.session_id for s in eda.list_sessions(alive_only=True)}
        assert outer.session_id in alive_ids, "attached_session unexpectedly closed the open session!"

        # Rollback on an attached non-CLI-owned session must restore files WITHOUT closing the window
        attached_handle = eda.attach_session(session_id=outer.session_id)
        rb = execute_eco_transaction(
            board,
            operations=[],
            headless=True,
            export_screenshots=False,
            report_dir=tmp_path / "rep_attach_rb",
            simulate_fault=True,
            client=eda,
            existing_handle=attached_handle,
        )
        assert rb.status == "ROLLED_BACK"
        assert rb.final_digest == rb.baseline_digest == initial_digest
        # The files are restored, but the window still shows the component the fault injected.
        assert rb.window_state_stale is True
        alive_after_rb = {s.session_id for s in eda.list_sessions(alive_only=True)}
        assert outer.session_id in alive_after_rb, "Rollback unexpectedly closed an attached window!"
    finally:
        eda.close_session(outer.session_id, destroy=True)


@pytest.mark.eda
def test_live_attached_window_is_clean_after_a_committed_transaction(tmp_path: Path) -> None:
    """A committed change is meant to stay in the attached window, so the window is not reported as stale."""
    board = tmp_path / "case01_attached_commit"
    shutil.copytree(EXAMPLES_ROOT / "case01_usbc_i2c_sensor", board)

    eda = EdaClient()
    outer = eda.open_project(board, headless=True)
    try:
        attached_handle = eda.attach_session(session_id=outer.session_id)
        res = execute_eco_transaction(
            board,
            export_screenshots=False,
            report_dir=tmp_path / "rep_attach_commit",
            client=eda,
            existing_handle=attached_handle,
        )
        assert res.status == "COMMITTED"
        assert res.window_state_stale is False
    finally:
        eda.close_session(outer.session_id, destroy=True)
