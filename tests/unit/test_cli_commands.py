"""CLI command-level unit tests covering doctor, validate, sessions, inspect, fix, providers, and bench --help."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from schguard import __version__, cli
from schguard.core import AuditReport
from schguard.eco import WINDOW_STALE_WARNING, EcoExecutionReport
from schguard.eda import (
    ActiveSessionInfo,
    DrcReport,
    EdaCliInfo,
    FormatValidationReport,
    OverlapReport,
    PageIdentity,
    ProjectIdentity,
    SessionHandle,
)

runner = CliRunner()
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return "".join(_ANSI_RE.sub("", text).split())


def _make_eprj3(root: Path, name: str = "demo") -> Path:
    proj = root / name
    (proj / "sch").mkdir(parents=True)
    (proj / f"{name}.eprj3").write_text("{}", encoding="utf-8")
    (proj / "sch" / "P1.esch2").write_text("{}", encoding="utf-8")
    return proj


def _dummy_report(
    proj_dir: Path,
    *,
    status: str = "COMMITTED",
    window_state_stale: bool = False,
) -> EcoExecutionReport:
    audit = AuditReport(project_name=proj_dir.name, component_count=3, net_count=2)
    return EcoExecutionReport(
        project_name=proj_dir.name,
        project_dir=str(proj_dir),
        status=status,  # type: ignore[arg-type]
        baseline_digest="a" * 64,
        final_digest="b" * 64,
        audit_before=audit,
        audit_after=audit,
        rollback_reason="G2_OVERLAP(simulated)" if status == "ROLLED_BACK" else "",
        window_state_stale=window_state_stale,
    )


def test_version_and_help_commands() -> None:
    res_ver = runner.invoke(cli.app, ["version"])
    assert res_ver.exit_code == 0
    assert __version__ in res_ver.output

    res_bench_help = runner.invoke(cli.app, ["bench", "--help"], env={"COLUMNS": "200"})
    assert res_bench_help.exit_code == 0
    assert "--include-datasheet-case" in _plain(res_bench_help.output)

    res_agent_help = runner.invoke(cli.app, ["agent", "--help"], env={"COLUMNS": "200"})
    assert res_agent_help.exit_code == 0
    assert "--fetch-datasheets" in _plain(res_agent_help.output)

    res_prov = runner.invoke(cli.app, ["providers"])
    assert res_prov.exit_code == 0
    assert "deepseek" in res_prov.output


def test_doctor_command_ready_and_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    ready_info = EdaCliInfo(
        ok=True,
        edition="mainland",
        command="lceda-pro",
        executable=r"C:\eda\lceda-pro.exe",
        version="4.1.126",
        version_tuple=(4, 1, 126),
        min_version_satisfied=True,
        mode="HALF_OFFLINE",
        bridge_connected=True,
    )
    monkeypatch.setattr(cli, "detect_eda_cli", lambda explicit_path=None: ready_info)

    res_json = runner.invoke(cli.app, ["doctor", "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["ok"] is True
    assert data["version"] == "4.1.126"

    res_table = runner.invoke(cli.app, ["doctor"])
    assert res_table.exit_code == 0
    assert "4.1.126" in res_table.output

    missing_info = EdaCliInfo(ok=False, warnings=["未检测到嘉立创 EDA"])
    monkeypatch.setattr(cli, "detect_eda_cli", lambda explicit_path=None: missing_info)
    res_fail = runner.invoke(cli.app, ["doctor"])
    assert res_fail.exit_code == 1
    assert "未检测到嘉立创" in res_fail.output


def test_validate_command_pass_and_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    esch2 = tmp_path / "P1.esch2"
    esch2.write_text("{}", encoding="utf-8")

    class _StubClient:
        def __init__(self, report: FormatValidationReport) -> None:
            self._report = report
            self.lenient_seen: bool | None = None

        def format_validate(self, path: Path, *, lenient: bool = False) -> FormatValidationReport:
            self.lenient_seen = lenient
            return self._report

    ok_stub = _StubClient(
        FormatValidationReport(file_path=str(esch2), ok=True, record_count=42, error_count=0, warn_count=0)
    )
    monkeypatch.setattr(cli, "EdaClient", lambda: ok_stub)
    res_ok = runner.invoke(cli.app, ["validate", str(esch2), "--lenient", "--json"])
    assert res_ok.exit_code == 0, res_ok.output
    assert ok_stub.lenient_seen is True
    assert json.loads(res_ok.output)["record_count"] == 42

    bad_stub = _StubClient(
        FormatValidationReport(
            file_path=str(esch2),
            ok=False,
            record_count=10,
            error_count=2,
            warn_count=1,
            problems=[{"line": 3, "message": "bad record #3"}],
        )
    )
    monkeypatch.setattr(cli, "EdaClient", lambda: bad_stub)
    res_bad = runner.invoke(cli.app, ["validate", str(esch2)])
    assert res_bad.exit_code == 1
    assert "FAIL" in res_bad.output
    assert "bad record #3" in res_bad.output


def test_sessions_command_empty_alive_and_all(monkeypatch: pytest.MonkeyPatch) -> None:
    class _StubClient:
        def __init__(self, items: list[ActiveSessionInfo]) -> None:
            self._items = items
            self.alive_only_seen: bool | None = None

        def list_sessions(self, *, alive_only: bool = True) -> list[ActiveSessionInfo]:
            self.alive_only_seen = alive_only
            return [s for s in self._items if (s.is_alive if alive_only else True)]

    empty_stub = _StubClient([])
    monkeypatch.setattr(cli, "EdaClient", lambda: empty_stub)
    res_empty = runner.invoke(cli.app, ["sessions"])
    assert res_empty.exit_code == 0
    assert "未检测到正在运行" in res_empty.output

    items = [
        ActiveSessionInfo(session_id="aaaa11112222", status="alive", origin="user", title="DemoBoard - JLCEDA"),
        ActiveSessionInfo(session_id="bbbb33334444", status="closed", origin="cli", headless=True, title="Old"),
    ]
    full_stub = _StubClient(items)
    monkeypatch.setattr(cli, "EdaClient", lambda: full_stub)

    res_json = runner.invoke(cli.app, ["sessions", "--json"])
    assert res_json.exit_code == 0
    assert full_stub.alive_only_seen is True
    payload = json.loads(res_json.output)
    assert len(payload) == 1
    assert payload[0]["session_id"] == "aaaa11112222"

    res_all = runner.invoke(cli.app, ["sessions", "--all"])
    assert res_all.exit_code == 0
    assert full_stub.alive_only_seen is False
    assert "aaaa1111" in res_all.output
    assert "bbbb3333" in res_all.output


def test_inspect_command_missing_arg_and_attach_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res_missing = runner.invoke(cli.app, ["inspect"])
    assert res_missing.exit_code == 1

    proj = _make_eprj3(tmp_path)

    class _StubClient:
        def __init__(self) -> None:
            self.board_seen: str | None = None
            self.all_pages_overlaps_seen: bool | None = None

        @contextmanager
        def attached_session(self, **kwargs: Any):
            self.board_seen = kwargs.get("board_name")
            yield SessionHandle(
                session_id="sess-1",
                project_index=proj / "demo.eprj3",
                project_dir=proj,
                source_path=proj / "demo.eprj3",
                project_name="DemoBoard",
                owned_by_cli=False,
                origin="user",
                identity=ProjectIdentity(
                    project_id="p1",
                    schematic_uuid="sch1",
                    schematic_name="MainSch",
                    page_uuid="pg1",
                    page_name="MCU",
                    board_name="v7",
                ),
                pages=[
                    PageIdentity(schematic_uuid="sch1", schematic_name="MainSch", page_uuid="pg1", page_name="MCU"),
                    PageIdentity(schematic_uuid="sch1", schematic_name="MainSch", page_uuid="pg2", page_name="Power"),
                ],
                all_boards=["v7", "v6"],
                all_schematics=["MainSch", "LegacySch"],
            )

        def collect_baseline(self, handle: SessionHandle, *, all_pages_overlaps: bool = True):
            self.all_pages_overlaps_seen = all_pages_overlaps
            return {"components": {"u1": {}, "r1": {}}}, DrcReport(), OverlapReport(checked_count=2, overlaps=[])

    stub = _StubClient()
    monkeypatch.setattr(cli, "EdaClient", lambda: stub)

    res = runner.invoke(cli.app, ["inspect", "--attach", "--board", "v7", "--no-page-switch", "--json"])
    assert res.exit_code == 0, res.output
    assert stub.board_seen == "v7"
    assert stub.all_pages_overlaps_seen is False
    data = json.loads(res.output)
    assert data["board_name"] == "v7"
    assert data["pages"] == ["MCU", "Power"]
    assert data["other_schematics_in_project"] == ["LegacySch"]
    assert data["component_count"] == 2

    res_table = runner.invoke(cli.app, ["inspect", "--attach"])
    assert res_table.exit_code == 0
    assert "DemoBoard" in res_table.output
    assert "LegacySch" in res_table.output


def test_fix_command_paths_rollback_exit_codes_and_stale_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res_missing = runner.invoke(cli.app, ["fix"])
    assert res_missing.exit_code == 1

    proj = _make_eprj3(tmp_path)
    out_reports = tmp_path / "reports"

    class _StubClient:
        @contextmanager
        def attached_session(self, **kwargs: Any):
            yield SessionHandle(
                session_id="cloud-1",
                project_index=None,
                project_dir=None,
                project_name="CloudBoard",
                owned_by_cli=False,
                origin="user",
                identity=ProjectIdentity(project_id="p1", schematic_name="Sch1", page_name="P1"),
            )

    monkeypatch.setattr(cli, "EdaClient", lambda: _StubClient())

    # Attaching a non-local (.eprj2 / cloud) window to `fix` must fail closed before writing.
    res_nonlocal = runner.invoke(cli.app, ["fix", "--attach"])
    assert res_nonlocal.exit_code == 1
    assert "本地 .eprj3" in res_nonlocal.output

    # COMMITTED -> exit 0 + JSON output
    monkeypatch.setattr(
        cli,
        "execute_eco_transaction",
        lambda *a, **k: _dummy_report(proj, status="COMMITTED"),
    )
    res_ok = runner.invoke(cli.app, ["fix", str(proj), "--report-dir", str(out_reports), "--json"])
    assert res_ok.exit_code == 0, res_ok.output
    assert json.loads(res_ok.output)["status"] == "COMMITTED"

    # ROLLED_BACK without --simulate-fault -> exit 2 + window_state_stale banner
    monkeypatch.setattr(
        cli,
        "execute_eco_transaction",
        lambda *a, **k: _dummy_report(proj, status="ROLLED_BACK", window_state_stale=True),
    )
    res_rb = runner.invoke(cli.app, ["fix", str(proj), "--report-dir", str(out_reports)])
    assert res_rb.exit_code == 2
    assert "窗口与磁盘不一致" in _plain(res_rb.output)
    assert "请勿保存该窗口" in _plain(res_rb.output)
    assert WINDOW_STALE_WARNING[:6] in _plain(res_rb.output)

    # ROLLED_BACK with --simulate-fault -> exit 0 (expected rollback drill)
    res_sim = runner.invoke(cli.app, ["fix", str(proj), "--report-dir", str(out_reports), "--simulate-fault", "--json"])
    assert res_sim.exit_code == 0, res_sim.output
    assert json.loads(res_sim.output)["window_state_stale"] is True
