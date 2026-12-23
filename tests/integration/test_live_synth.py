"""Live end-to-end integration tests for closed-loop schematic synthesis on local JLCEDA Pro."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from schguard.core import ChipKnowledgeStore, ChipSpecCard, SpecEvidence
from schguard.synth import (
    BlockKind,
    BoardSynthesisSpec,
    FunctionalBlockSpec,
    synthesize_board,
)

EXAMPLE_CASE01 = Path(__file__).resolve().parent.parent.parent / "examples" / "case01_usbc_i2c_sensor"


@pytest.mark.eda
def test_live_synth_s1_full_esp32_devboard_5_gates_green(tmp_path: Path) -> None:
    """S1: Synthesize a full multi-page ESP32-S3 dev board from scratch and pass all 5 quality gates."""
    spec = BoardSynthesisSpec(
        project_name="esp32s3_devboard_synth",
        description="Type-C 5V + SY8113 3.3V Buck + ESP32-S3-WROOM-1 + CH340G + AT24C256 I2C EEPROM",
        sheet_size="A4",
        multi_page_strategy="auto",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        ground_net="GND",
        prefer_basic_parts=True,
        draw_zone_frames=True,
        blocks=[
            FunctionalBlockSpec(
                block_id="usbc_in",
                title="[01] USB Type-C 5V Power Input",
                kind=BlockKind.USBC_POWER_IN,
                primary_lcsc="C2765186",
                params={
                    "vbus_rail": "VBUS",
                    "cc1_net": "USB_CC1",
                    "cc2_net": "USB_CC2",
                    "usb_dp_net": "USB_DP",
                    "usb_dm_net": "USB_DM",
                    "add_vbus_cap": True,
                },
            ),
            FunctionalBlockSpec(
                block_id="buck_3v3",
                title="[02] SY8113 5V -> 3.3V Synchronous Buck",
                kind=BlockKind.BUCK_REGULATOR,
                primary_lcsc="C78989",
                params={
                    "vin_rail": "VBUS",
                    "vout_rail": "3V3",
                    "vout_v": 3.3,
                    "fb_net": "BUCK_FB",
                    "sw_net": "BUCK_SW",
                },
            ),
            FunctionalBlockSpec(
                block_id="i2c_eeprom",
                title="[03] I2C EEPROM & Bus Pull-Ups",
                kind=BlockKind.I2C_PERIPHERAL,
                primary_lcsc="C6482",
                params={
                    "vdd_rail": "3V3",
                    "scl_net": "I2C_SCL",
                    "sda_net": "I2C_SDA",
                    "add_pullups": True,
                },
            ),
            FunctionalBlockSpec(
                block_id="mcu_core",
                title="[04] ESP32-S3-WROOM-1 MCU Minimum System",
                kind=BlockKind.MCU_CORE,
                primary_lcsc="C2913202",
                params={
                    "vdd_rail": "3V3",
                    "reset_net": "MCU_EN",
                    "boot_net": "MCU_BOOT",
                    "uart_tx_net": "MCU_UART_TX",
                    "uart_rx_net": "MCU_UART_RX",
                    "i2c_scl_net": "I2C_SCL",
                    "i2c_sda_net": "I2C_SDA",
                },
            ),
            FunctionalBlockSpec(
                block_id="usb_uart",
                title="[05] CH340G USB-to-UART Bridge (3.3V Domain, auto 12MHz crystal)",
                kind=BlockKind.USB_UART_BRIDGE,
                primary_lcsc="C14267",
                params={
                    "vdd_rail": "3V3",
                    "usb_dp_net": "USB_DP",
                    "usb_dm_net": "USB_DM",
                    "mcu_tx_net": "MCU_UART_TX",
                    "mcu_rx_net": "MCU_UART_RX",
                },
            ),
        ],
    )

    out_dir = tmp_path / "esp32s3_devboard"
    report = synthesize_board(
        spec,
        output_dir=out_dir,
        headless=True,
        export_pngs=True,
        auto_heal=True,
        fetch_remote_datasheets=False,
    )

    assert report.status == "COMMITTED", f"Synthesis rolled back: {report.rollback_reason} | gates={report.gates}"
    assert all(g.passed for g in report.gates), f"Gates failed: {report.gates}"
    assert report.drc_errors == 0
    assert report.offgrid_warnings == 0
    assert report.overlaps == 0
    assert report.topology_missing_bindings == 0
    assert report.topology_mismatched_bindings == 0
    assert report.format_errors == 0
    assert report.audit_critical_or_error_count == 0
    assert report.unconnected_mandatory_pins == 0
    assert report.direct_wire_ratio > 0.0
    assert report.basic_passive_ratio == 1.0
    assert len(report.pages_used) >= 2
    assert len(report.placed_components) >= 16
    # CH340G (XI/XO pins) must get a real 12MHz crystal + two load caps, not a floating clock input.
    assert any(c.designator.startswith("Y") for c in report.placed_components)
    assert report.preview_markdown_path and Path(report.preview_markdown_path).exists()
    assert all(c.pins_aligned_to_grid for c in report.placed_components)
    assert report.png_paths
    for png_p in report.png_paths.values():
        assert Path(png_p).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.eda
def test_live_synth_s2_unknown_ic_offline_grounded_then_datasheet_grounded(tmp_path: Path) -> None:
    """S2: LMR33630 (C2866787) is synthesized from the bundled offline verified spec card, no network."""
    spec = BoardSynthesisSpec(
        project_name="lmr33630_power_module",
        power_rails={"12V": 12.0, "5V": 5.0},
        ground_net="GND",
        blocks=[
            FunctionalBlockSpec(
                block_id="buck_5v",
                title="[01] LMR33630 12V -> 5V Buck (Datasheet-Grounded)",
                kind=BlockKind.BUCK_REGULATOR,
                primary_lcsc="C2866787",
                params={
                    "vin_rail": "12V",
                    "vout_rail": "5V",
                    "vout_v": 5.0,
                    "fb_net": "BUCK5V_FB",
                },
            )
        ],
    )

    # 1. Offline verified ChipSpecCard supplies Vref=1.0V -> fully synthesized with zero network access
    rep_offline = synthesize_board(
        spec,
        output_dir=tmp_path / "lmr_offline_spec",
        headless=True,
        export_pngs=False,
        fetch_remote_datasheets=False,
    )
    assert rep_offline.status == "COMMITTED", (
        f"Offline LMR33630 spec card failed: {rep_offline.rollback_reason} | gates={rep_offline.gates}"
    )
    assert all(g.passed for g in rep_offline.gates)
    assert any("离线经验证器件参数卡" in note for note in rep_offline.notes)

    # 2. Register an explicit datasheet ChipSpecCard (Vref=1.0V) -> also 5-gate green
    store = ChipKnowledgeStore()
    store.register_card(
        ChipSpecCard(
            mpn="LMR33630ADDA",
            lcsc_id="C2866787",
            vref_v=1.0,
            vin_min_v=3.8,
            vin_max_v=36.0,
            evidence=[
                SpecEvidence(
                    source="datasheet_pdf",
                    page=1,
                    quote="Feedback voltage VFB = 1.0 V",
                    field="vref_v",
                    verified=True,
                    match="exact",
                )
            ],
        )
    )
    rep_ok = synthesize_board(
        spec,
        output_dir=tmp_path / "lmr_grounded",
        headless=True,
        export_pngs=True,
        fetch_remote_datasheets=False,
        knowledge_store=store,
    )
    assert rep_ok.status == "COMMITTED", f"LMR33630 failed: {rep_ok.rollback_reason} | gates={rep_ok.gates}"
    assert all(g.passed for g in rep_ok.gates)
    assert rep_ok.drc_errors == 0
    assert rep_ok.offgrid_warnings == 0
    assert rep_ok.overlaps == 0
    assert rep_ok.audit_critical_or_error_count == 0


@pytest.mark.eda
def test_live_synth_s3_incremental_graft_and_atomic_rollback(tmp_path: Path) -> None:
    """S3: Graft a new functional page onto an existing .eprj3 and verify SHA-256 fault rollback."""
    work_ok = tmp_path / "case01_graft_ok"
    shutil.copytree(EXAMPLE_CASE01, work_ok)

    add_spec = BoardSynthesisSpec(
        project_name="graft_ldo_header",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        ground_net="GND",
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo_3v3",
                title="[P2-01] AMS1117 5V -> 3.3V Auxiliary LDO",
                kind=BlockKind.LDO_REGULATOR,
                primary_lcsc="C6186",
                params={"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3},
            ),
        ],
    )

    rep_ok = synthesize_board(
        add_spec,
        existing_project=work_ok,
        new_page_name="P2",
        headless=True,
        export_pngs=False,
        auto_heal=True,
        fetch_remote_datasheets=False,
    )
    assert rep_ok.status == "COMMITTED", f"Incremental graft failed: {rep_ok.rollback_reason} | {rep_ok.gates}"
    assert rep_ok.mode == "attach_incremental"
    assert all(g.passed for g in rep_ok.gates)
    assert rep_ok.final_digest != rep_ok.baseline_digest

    # Fault injection on another clean copy -> MUST roll back to byte-exact baseline SHA-256!
    work_rb = tmp_path / "case01_graft_rb"
    shutil.copytree(EXAMPLE_CASE01, work_rb)
    rep_rb = synthesize_board(
        add_spec,
        existing_project=work_rb,
        new_page_name="P2",
        headless=True,
        export_pngs=False,
        auto_heal=False,
        fetch_remote_datasheets=False,
        simulate_fault=True,
    )
    assert rep_rb.status == "ROLLED_BACK"
    assert rep_rb.final_digest == rep_rb.baseline_digest
    assert any((not g.passed) and g.gate_id == "G2_OVERLAP" for g in rep_rb.gates)


@pytest.mark.eda
def test_live_synth_s4_a3_single_page_board(tmp_path: Path) -> None:
    """S4: Synthesize USB-C + LDO + STM32 MCU on one genuine A3 sheet; all 5 gates + PNG green."""
    from schguard.synth.page_templates import read_sheet_info, validate_page_sheet_sizes

    spec = BoardSynthesisSpec(
        project_name="stm32f103_a3_single_page",
        description="A3 single page: USB-C 5V input + AMS1117-3.3 + STM32F103C8T6 MCU",
        sheet_size="A3",
        multi_page_strategy="single_page",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        ground_net="GND",
        prefer_basic_parts=True,
        draw_zone_frames=True,
        blocks=[
            FunctionalBlockSpec(
                block_id="usbc_in",
                title="[01] USB Type-C 5V Power Input",
                kind=BlockKind.USBC_POWER_IN,
                primary_lcsc="C2765186",
                params={"vbus_rail": "VBUS", "add_vbus_cap": True},
            ),
            FunctionalBlockSpec(
                block_id="ldo_3v3",
                title="[02] AMS1117-3.3 5V -> 3.3V LDO",
                kind=BlockKind.LDO_REGULATOR,
                primary_lcsc="C6186",
                params={"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3},
            ),
            FunctionalBlockSpec(
                block_id="mcu_core",
                title="[03] STM32F103C8T6 MCU",
                kind=BlockKind.MCU_CORE,
                primary_lcsc="C8734",
                params={
                    "mcu_family": "STM32F103",
                    "vdd_rail": "3V3",
                    "reset_net": "NRST",
                    "boot_net": "BOOT0",
                },
                pin_bindings={"7": "NRST", "44": "BOOT0"},
            ),
        ],
    )
    out_dir = tmp_path / "a3_board"
    report = synthesize_board(
        spec,
        output_dir=out_dir,
        headless=True,
        export_pngs=True,
        auto_heal=True,
        fetch_remote_datasheets=False,
    )
    assert report.status == "COMMITTED", (
        f"A3 synthesis rolled back: {report.rollback_reason} | gates={report.gates}"
    )
    assert all(g.passed for g in report.gates), f"Gates failed: {report.gates}"
    assert report.drc_errors == 0
    assert report.offgrid_warnings == 0
    assert report.overlaps == 0
    assert report.topology_missing_bindings == 0
    assert report.topology_mismatched_bindings == 0
    assert report.format_errors == 0
    assert report.audit_critical_or_error_count == 0
    assert report.direct_wire_ratio > 0.0
    assert len(report.pages_used) == 1
    validate_page_sheet_sizes(out_dir, report.pages_used, "A3")
    page_path = next((out_dir / "sch").rglob("*.esch2"))
    info = read_sheet_info(page_path)
    assert info["title"] == "Drawing-Symbol_A3"
    assert info["size"].upper() == "A3"
    assert float(info["width"]) == 1655.0
    assert float(info["height"]) == 1170.0
    assert report.png_paths
    for png_p in report.png_paths.values():
        assert Path(png_p).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_preflight_refusal_returns_structured_reasons_without_eda(tmp_path: Path) -> None:
    """An infeasible wish (24V into a 3.3V LDO) must refuse before opening any EDA session."""
    spec = BoardSynthesisSpec(
        project_name="refused_24v_ldo",
        power_rails={"24V": 24.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo_3v3",
                title="[01] 24V -> 3.3V LDO",
                kind=BlockKind.LDO_REGULATOR,
                params={"vin_rail": "24V", "vout_rail": "3V3", "vout_v": 3.3},
            )
        ],
    )
    report = synthesize_board(spec, output_dir=tmp_path / "refused_board", headless=True)
    assert report.status == "REFUSED"
    assert report.project_dir == ""
    assert report.preflight_refusal_reasons
    codes = {r.code for r in report.preflight_refusal_reasons}
    assert "PART_OVERVOLTAGE" in codes
    assert any(r.alternatives for r in report.preflight_refusal_reasons)
    assert not (tmp_path / "refused_board").exists()
