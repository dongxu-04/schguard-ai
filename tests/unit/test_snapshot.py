"""Offline unit tests for atomic .eprj3 directory snapshot and SHA-256 rollback."""

from __future__ import annotations

from pathlib import Path

from schguard.eco import ProjectSnapshot, compute_manifest, manifest_digest


def test_snapshot_detects_diff_and_restores_cryptographic_equality(tmp_path: Path) -> None:
    proj = tmp_path / "sample_board"
    sch = proj / "sch" / "Schematic1"
    sch.mkdir(parents=True)
    idx = proj / "sample_board.eprj3"
    sheet = sch / "P1.esch2"
    idx.write_text('{"name":"sample_board"}\n', encoding="utf-8")
    sheet.write_text('{"type":"DOCHEAD"}||{"docType":"SCH_PAGE"}|\n', encoding="utf-8")

    with ProjectSnapshot(proj) as snap:
        assert snap.diff().is_clean is True

        # Mutate existing file, delete nothing, and create an extra file
        sheet.write_text('{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","mutated":true}|\n', encoding="utf-8")
        stray = sch / "stray.esch2"
        stray.write_text("stray data", encoding="utf-8")

        diff = snap.diff()
        assert diff.is_clean is False
        assert diff.modified == ["sch/Schematic1/P1.esch2"]
        assert diff.added == ["sch/Schematic1/stray.esch2"]

        restored_digest = snap.restore()
        assert restored_digest == snap.baseline_digest
        assert not stray.exists()
        assert snap.diff().is_clean is True
        assert manifest_digest(compute_manifest(proj)) == snap.baseline_digest
