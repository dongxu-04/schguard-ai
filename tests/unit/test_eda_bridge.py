"""Offline unit tests for EDA CLI detector, JSON envelope parsing, and models."""

from __future__ import annotations

from pathlib import Path

import pytest

from schguard.eda import (
    DeviceRecord,
    DrcReport,
    DrcViolation,
    EdaCliError,
    check_path_safety,
    parse_cli_json_envelope,
    parse_version_tuple,
    resolve_project_index,
)


def test_parse_version_tuple_from_help_header() -> None:
    header = "JLCEDA Pro 4.1.126.e878aa07\n\nUsage:\n  lceda-pro <command>"
    ver_str, ver_tuple = parse_version_tuple(header)
    assert ver_str == "4.1.126"
    assert ver_tuple == (4, 1, 126)


def test_parse_version_tuple_missing() -> None:
    assert parse_version_tuple("no version here") == ("", (0, 0, 0))


def test_parse_cli_json_envelope_ignores_leading_electron_noise() -> None:
    noisy = (
        "[1234:INFO:gpu] starting headless\n"
        '{"ok": true, "value": {"sessionId": "abc-123"}, "logs": []}\n'
    )
    parsed = parse_cli_json_envelope(noisy)
    assert parsed["ok"] is True
    assert parsed["value"]["sessionId"] == "abc-123"


def test_parse_cli_json_envelope_raises_on_empty() -> None:
    with pytest.raises(EdaCliError) as exc_info:
        parse_cli_json_envelope("", stderr="some error", returncode=1)
    assert exc_info.value.code == "EMPTY_STDOUT"


def test_resolve_project_index_dir_and_file(tmp_path: Path) -> None:
    proj = tmp_path / "demo_board"
    proj.mkdir()
    idx = proj / "demo_board.eprj3"
    idx.write_text("{}", encoding="utf-8")

    assert resolve_project_index(proj) == idx.resolve()
    assert resolve_project_index(idx) == idx.resolve()


def test_resolve_project_index_missing(tmp_path: Path) -> None:
    with pytest.raises(EdaCliError) as exc_info:
        resolve_project_index(tmp_path)
    assert exc_info.value.code == "PROJECT_NOT_FOUND"


def test_check_path_safety_warns_on_spaces_and_unicode(tmp_path: Path) -> None:
    bad_dir = tmp_path / "中文 工程"
    bad_dir.mkdir()
    warnings = check_path_safety(bad_dir)
    assert len(warnings) >= 2


def test_device_record_basic_part_classification() -> None:
    basic = DeviceRecord(name="0603WAF5101T5E", jlc_part_class="Basic Part")
    ext = DeviceRecord(name="RC0603FR-0710KL", jlc_part_class="Extended Part")
    assert basic.is_basic_part is True
    assert ext.is_basic_part is False


def test_drc_report_counts_severities_accurately() -> None:
    rep = DrcReport(
        violations=[
            DrcViolation(type="fatalError", rule="SHORT"),
            DrcViolation(type="error", rule="UNCONNECTED"),
            DrcViolation(type="warn", rule="SHOWFLOATING"),
            DrcViolation(type="warn", rule="OBJECTOUTSIDESHEET"),
        ]
    )
    assert rep.fatal_count == 1
    assert rep.error_count == 2
    assert rep.warn_count == 2
