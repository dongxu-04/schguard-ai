"""Offline unit tests for EDA CLI detector, JSON envelope parsing, and models."""

from __future__ import annotations

from pathlib import Path

import pytest

from schguard.eda import (
    ActiveSessionInfo,
    DeviceRecord,
    DrcReport,
    DrcViolation,
    EdaCliError,
    EdaClient,
    ProjectIdentity,
    SessionHandle,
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


def test_list_and_resolve_attach_sessions_prefers_user_window(tmp_path: Path) -> None:
    proj_dir = tmp_path / "demo_board"
    proj_dir.mkdir()
    eprj3 = proj_dir / "demo_board.eprj3"
    eprj3.write_text("{}", encoding="utf-8")

    eda = EdaClient(executable="dummy")
    raw_sessions = {
        "ok": True,
        "value": [
            {
                "sessionId": "aaaa1111-0000-0000-0000-000000000001",
                "renderId": 1,
                "status": "alive",
                "headless": False,
                "origin": "user",
                "path": None,
                "title": "DemoBoard | 嘉立创EDA(专业版) - V4.1.126",
            },
            {
                "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                "renderId": 2,
                "status": "alive",
                "headless": True,
                "origin": "cli",
                "path": str(eprj3),
                "title": "嘉立创EDA(专业版) - V4.1.126",
            },
            {
                "sessionId": "cccc3333-0000-0000-0000-000000000003",
                "renderId": 3,
                "status": "closed",
                "headless": True,
                "origin": "cli",
                "path": str(eprj3),
                "title": None,
            },
        ],
    }
    eda._run_cli = lambda args, **kw: raw_sessions  # type: ignore[method-assign]

    alive = eda.list_sessions(alive_only=True)
    assert len(alive) == 2
    assert len(eda.list_sessions(alive_only=False)) == 3

    # Default --attach prefers the user's open GUI window over CLI headless sessions
    picked = eda.resolve_attach_session()
    assert picked.session_id.startswith("aaaa1111")
    assert picked.origin == "user"
    assert picked.short_title == "DemoBoard"

    # Prefix matching by --session works
    picked_prefix = eda.resolve_attach_session(session_id="bbbb2222")
    assert picked_prefix.session_id.startswith("bbbb2222")

    # Path matching finds the local .eprj3 session
    picked_path = eda.resolve_attach_session(project_path=proj_dir)
    assert picked_path.session_id.startswith("bbbb2222")


def test_resolve_attach_session_errors_on_ambiguity_or_empty() -> None:
    eda = EdaClient(executable="dummy")
    eda._run_cli = lambda args, **kw: {"ok": True, "value": []}  # type: ignore[method-assign]
    with pytest.raises(EdaCliError) as exc1:
        eda.resolve_attach_session()
    assert exc1.value.code == "NO_ACTIVE_SESSION"

    two_user = {
        "ok": True,
        "value": [
            {"sessionId": "11110000", "status": "alive", "origin": "user", "title": "BoardA | JLCEDA"},
            {"sessionId": "22220000", "status": "alive", "origin": "user", "title": "BoardB | JLCEDA"},
        ],
    }
    eda._run_cli = lambda args, **kw: two_user  # type: ignore[method-assign]
    with pytest.raises(EdaCliError) as exc2:
        eda.resolve_attach_session()
    assert exc2.value.code == "MULTIPLE_ACTIVE_SESSIONS"


def test_attached_session_never_closes_user_window_and_handles_cloud_project() -> None:
    eda = EdaClient(executable="dummy")
    closed: list[str] = []
    eda.close_session = lambda sid, destroy=True: closed.append(sid)  # type: ignore[method-assign]
    eda.list_sessions = lambda alive_only=True: [  # type: ignore[method-assign]
        ActiveSessionInfo(
            session_id="user-win-01",
            status="alive",
            headless=False,
            origin="user",
            path=None,
            title="DemoBoard | 嘉立创EDA(专业版)",
        )
    ]
    eda.invoke_js = lambda sid, code, args=None, timeout_ms=60000: {  # type: ignore[method-assign]
        "projectId": "proj-cloud-uuid",
        "projectName": "DemoBoard",
        "schematicUuid": "sch-1",
        "schematicName": "Schematic1",
        "pageUuid": "pg-1",
        "pageName": "P1",
        "pages": [{"schematicUuid": "sch-1", "schematicName": "Schematic1", "pageUuid": "pg-1", "pageName": "P1"}],
    }

    with eda.attached_session() as handle:
        assert isinstance(handle, SessionHandle)
        assert handle.owned_by_cli is False
        assert handle.origin == "user"
        assert handle.is_local_eprj3 is False
        assert handle.display_name == "DemoBoard"
        assert handle.identity == ProjectIdentity(
            project_id="proj-cloud-uuid",
            schematic_uuid="sch-1",
            schematic_name="Schematic1",
            page_uuid="pg-1",
            page_name="P1",
        )

    assert closed == [], "attached_session must NEVER close or destroy a user window!"
