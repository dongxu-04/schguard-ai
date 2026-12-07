"""Live end-to-end integration tests driving local JLCEDA Pro / EasyEDA Pro CLI."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from schguard.eco import ProjectSnapshot
from schguard.eda import EdaClient, detect_eda_cli

FIXTURE_MINIMAL_BOARD = Path(__file__).resolve().parent.parent / "fixtures" / "minimal_board"


@pytest.mark.eda
def test_live_doctor_detects_supported_client() -> None:
    info = detect_eda_cli()
    assert info.ok is True
    assert info.min_version_satisfied is True
    assert info.version_tuple >= (4, 1, 118)


@pytest.mark.eda
def test_live_eprj3_add_replace_barrier_validate_and_rollback(tmp_path: Path) -> None:
    """Verify full transactional lifecycle: open -> add -> wire -> replace -> dual barriers -> validate -> rollback."""
    work_board = tmp_path / "live_board"
    shutil.copytree(FIXTURE_MINIMAL_BOARD, work_board)
    sheet_file = work_board / "sch" / "Schematic1" / "P1.esch2"
    client = EdaClient()

    # Baseline format validation
    val_before = client.format_validate(sheet_file)
    assert val_before.ok is True

    with ProjectSnapshot(work_board) as snap:
        with client.session(work_board, headless=True) as handle:
            dev_10k = client.get_device_by_lcsc(handle, "C25804")
            dev_5k1 = client.get_device_by_lcsc(handle, "C23186")
            assert dev_10k.is_basic_part is True
            assert dev_5k1.is_basic_part is True

            # 1. Place R1 (10k 0603) inside sheet bounds
            added = client.add_component(
                handle,
                library_uuid=dev_10k.library_uuid,
                name=dev_10k.name,
                x=400,
                y=300,
                designator="R1",
            )
            pid = added["primitiveId"]
            pins = client.get_pin_geometry(handle, pid)
            assert len(pins) >= 2

            client.add_wire(handle, points=[[pins[0].x, pins[0].y], [pins[0].x - 40, pins[0].y]])
            client.add_net_label(handle, x=pins[0].x - 40, y=pins[0].y, net="USB_CC1")
            client.add_wire(handle, points=[[pins[1].x, pins[1].y], [pins[1].x + 40, pins[1].y]])
            client.add_net_label(handle, x=pins[1].x + 40, y=pins[1].y, net="GND")

            # 2. Wait dual barriers & capture baseline in a single batched invocation
            client.wait_dual_barriers(handle)
            nl_before, drc_before, overlaps_before = client.collect_baseline(handle)
            assert len(nl_before.get("components") or {}) == 1
            assert drc_before.error_count == 0
            assert overlaps_before.overlap_count == 0

            # 3. In-place replace R1 from 10k -> 5.1k preserving Unique ID & wiring
            replaced = client.replace_component(
                handle,
                primitive_id=pid,
                library_uuid=dev_5k1.library_uuid,
                name=dev_5k1.name,
            )
            assert replaced["primitiveId"] == pid
            assert replaced["designator"] == "R1"

            client.wait_dual_barriers(handle)
            comp_after = client.get_component(handle, primitive_id=pid)
            assert comp_after["properties"]["Supplier Part"] == "C23186"
            nl_after, drc_after, overlaps_after = client.collect_baseline(handle)
            assert len(nl_after.get("components") or {}) == 1
            assert drc_after.error_count == 0
            assert overlaps_after.overlap_count == 0

        # 4. Validate persisted .esch2 on disk
        val_after = client.format_validate(sheet_file)
        assert val_after.ok is True
        assert val_after.error_count == 0
        assert snap.diff().is_clean is False

        # 5. Verify atomic rollback restores byte-exact SHA-256 baseline
        restored = snap.restore()
        assert restored == snap.baseline_digest
        assert snap.diff().is_clean is True
