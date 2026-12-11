"""After a rollback, an attached EDA window that still shows the rejected changes is reported as such."""

from __future__ import annotations

import copy
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from schguard import cli
from schguard.core import build_ir_from_netlist
from schguard.core.rules import run_audit
from schguard.eco import (
    WINDOW_STALE_WARNING,
    EcoExecutionReport,
    execute_eco_transaction,
    netlist_fingerprint,
    render_markdown_report,
)
from schguard.eco import executor as executor_module
from schguard.eda import DrcReport, OverlapReport, ProjectIdentity, SessionHandle


def _netlist() -> dict[str, Any]:
    return {
        "projectId": "p1",
        "components": {
            "r1": {
                "props": {"Unique ID": "r1", "Designator": "R1", "Value": "10k", "Supplier Part": "C25804"},
                "pinInfoMap": {"1": {"number": "1", "name": "1", "net": "3V3"}, "2": {"number": "2", "name": "2", "net": "GND"}},
            }
        },
    }


def _user_window(project: Path) -> SessionHandle:
    return SessionHandle(
        session_id="user-window-01",
        project_index=project / f"{project.name}.eprj3",
        project_dir=project,
        project_name=project.name,
        headless=False,
        owned_by_cli=False,
        origin="user",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )


class _FakeEda:
    """EdaClient stand-in. The window shows whatever netlist `window` holds; nothing external runs."""

    def __init__(self, window: dict[str, Any] | None = None) -> None:
        self.window = window if window is not None else _netlist()
        self.events: list[str] = []
        self.reads = 0
        self.unreadable = False

    def save_and_sync(self, handle: SessionHandle) -> dict[str, Any]:
        self.events.append("save_and_sync")
        return {}

    def collect_baseline(self, handle: SessionHandle, **kwargs: Any) -> tuple[dict[str, Any], DrcReport, OverlapReport]:
        self.events.append("collect_baseline")
        self.reads += 1
        # The second reading is taken after the edits. Like the real client, which finds the injected
        # component lying on top of another one, it reports an overlap, and that fails gate G2.
        overlaps = OverlapReport(overlaps=[{"designator": "C9"}]) if self.reads >= 2 else OverlapReport()
        return copy.deepcopy(self.window), DrcReport(), overlaps

    def get_netlist(self, handle: SessionHandle) -> dict[str, Any]:
        self.events.append("get_netlist")
        if self.unreadable:
            raise RuntimeError("bridge went away")
        return copy.deepcopy(self.window)

    def get_device_by_lcsc(self, handle: SessionHandle, lcsc_id: str) -> Any:
        return SimpleNamespace(library_uuid="lib-1", name="100nF 0603", lcsc_id=lcsc_id)

    def add_component(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
        # A component added to the window the way the editor would hold it until the user saves.
        self.events.append("add_component")
        uid = f"extra-{len(self.window['components'])}"
        self.window["components"][uid] = {
            "props": {"Unique ID": uid, "Designator": kwargs.get("designator", "C9"), "Supplier Part": "C25804"},
            "pinInfoMap": {"1": {"number": "1", "name": "1", "net": "3V3"}},
        }
        return {"primitiveId": uid}

    def wait_dual_barriers(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
        return {}

    def get_elements_in_region(self, handle: SessionHandle, **kwargs: Any) -> list[Any]:
        return []

    def close_session(self, session_id: str, destroy: bool = True) -> None:
        self.events.append("close_session")

    def format_validate(self, path: Path) -> Any:
        return SimpleNamespace(ok=True, error_count=0, record_count=0)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A minimal .eprj3 project directory without .esch2 geometry."""
    proj = tmp_path / "case01"
    (proj / "sch").mkdir(parents=True)
    (proj / "case01.eprj3").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(executor_module, "load_esch2_overlays", lambda project_dir: [])
    return proj


def _rollback(project: Path, eda: _FakeEda, handle: SessionHandle) -> EcoExecutionReport:
    return execute_eco_transaction(
        project,
        operations=[],
        export_screenshots=False,
        report_dir=project.parent / "reports",
        simulate_fault=True,
        client=eda,  # type: ignore[arg-type]
        existing_handle=handle,
    )


# ------------------------------------------------------------------
# 1. The fingerprint
# ------------------------------------------------------------------


def test_netlist_fingerprint_ignores_order_but_not_content() -> None:
    base = _netlist()
    reordered = {
        "projectId": "p1",
        "components": {
            "r1": {
                "pinInfoMap": {"2": {"number": "2", "name": "2", "net": "GND"}, "1": {"number": "1", "name": "1", "net": "3V3"}},
                "props": {"Supplier Part": "C25804", "Value": "10k", "Designator": "R1", "Unique ID": "r1"},
            }
        },
    }
    assert netlist_fingerprint(reordered) == netlist_fingerprint(base)

    def changed(mutate) -> str:
        netlist = _netlist()
        mutate(netlist)
        return netlist_fingerprint(netlist)

    comp = _netlist()["components"]["r1"]
    assert changed(lambda nl: nl["components"]["r1"]["props"].update(Value="4.7k")) != netlist_fingerprint(base)
    assert changed(lambda nl: nl["components"]["r1"]["pinInfoMap"]["1"].update(net="5V")) != netlist_fingerprint(base)
    assert changed(lambda nl: nl["components"].update(c1=comp)) != netlist_fingerprint(base)
    # Fields outside the components, such as a project name, do not describe the circuit.
    assert changed(lambda nl: nl.update(projectId="other")) == netlist_fingerprint(base)


# ------------------------------------------------------------------
# 2. The executor
# ------------------------------------------------------------------


def test_rollback_on_a_user_window_that_kept_the_change_is_reported_stale(project: Path) -> None:
    eda = _FakeEda()

    report = _rollback(project, eda, _user_window(project))

    assert report.status == "ROLLED_BACK"
    assert report.final_digest == report.baseline_digest, "the files are back at the baseline"
    assert report.window_state_stale is True
    # The window was read after the faulty component had been added to it.
    assert eda.events.index("add_component") < eda.events.index("get_netlist")
    assert "close_session" not in eda.events, "a window the user opened is never closed"


def test_rollback_on_a_user_window_matching_the_files_is_not_stale(project: Path) -> None:
    # The gate failed for a reason that left no trace in the netlist, so the window still matches.
    eda = _FakeEda()
    eda.add_component = lambda handle, **kwargs: {"primitiveId": "ignored"}  # type: ignore[method-assign]

    report = _rollback(project, eda, _user_window(project))

    assert report.status == "ROLLED_BACK"
    assert report.window_state_stale is False


def test_window_that_cannot_be_read_after_a_rollback_counts_as_stale(project: Path) -> None:
    eda = _FakeEda()
    eda.unreadable = True

    report = _rollback(project, eda, _user_window(project))

    assert report.status == "ROLLED_BACK"
    assert report.window_state_stale is True


def test_a_window_the_cli_opened_itself_is_closed_and_never_probed(project: Path) -> None:
    handle = _user_window(project)
    handle.owned_by_cli = True
    eda = _FakeEda()

    report = _rollback(project, eda, handle)

    assert report.status == "ROLLED_BACK"
    assert report.window_state_stale is False
    assert "get_netlist" not in eda.events
    assert "close_session" in eda.events


def test_crash_on_a_user_window_restores_the_files_and_warns_on_stderr(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    eda = _FakeEda()
    eda.collect_baseline = lambda handle, **kwargs: (_ for _ in ()).throw(RuntimeError("bridge died"))  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="bridge died"):
        execute_eco_transaction(
            project,
            operations=[],
            export_screenshots=False,
            report_dir=project.parent / "reports",
            client=eda,  # type: ignore[arg-type]
            existing_handle=_user_window(project),
        )

    assert "请勿保存" in capsys.readouterr().err


def test_nothing_to_do_leaves_the_window_flag_clear(project: Path) -> None:
    eda = _FakeEda()

    report = execute_eco_transaction(
        project,
        operations=[],
        export_screenshots=False,
        report_dir=project.parent / "reports",
        client=eda,  # type: ignore[arg-type]
        existing_handle=_user_window(project),
    )

    assert report.status == "NO_OP"
    assert report.window_state_stale is False
    assert "get_netlist" not in eda.events


# ------------------------------------------------------------------
# 3. What the reader sees
# ------------------------------------------------------------------


def _report(**kwargs: Any) -> EcoExecutionReport:
    audit = run_audit(build_ir_from_netlist(_netlist()))
    fields: dict[str, Any] = dict(
        project_name="case01",
        project_dir=".",
        status="ROLLED_BACK",
        baseline_digest="a" * 64,
        final_digest="a" * 64,
        audit_before=audit,
        rollback_reason="ECO-99(injected)",
    )
    fields.update(kwargs)
    return EcoExecutionReport(**fields)


def test_markdown_report_carries_the_warning_only_when_the_window_is_stale() -> None:
    assert WINDOW_STALE_WARNING in render_markdown_report(_report(window_state_stale=True))
    assert WINDOW_STALE_WARNING not in render_markdown_report(_report())
    assert WINDOW_STALE_WARNING not in render_markdown_report(_report(status="COMMITTED", rollback_reason=""))


def test_fix_prints_a_prominent_warning_for_a_stale_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    class _AttachClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def save_and_sync(self, handle: SessionHandle) -> dict[str, Any]:
            return {}

        @contextmanager
        def attached_session(self, **kwargs: Any):
            yield _user_window(project)

    def _stale_eco(project_path: Path, **kwargs: Any) -> EcoExecutionReport:
        return _report(project_name=project_path.parent.name, project_dir=str(project_path.parent), window_state_stale=True)

    monkeypatch.setattr(cli, "EdaClient", _AttachClient)
    monkeypatch.setattr(cli, "execute_eco_transaction", _stale_eco)
    monkeypatch.setattr(cli, "load_esch2_overlays", lambda project_dir: [])

    runner = CliRunner()
    with runner.isolation() as (out, err, _combined):
        try:
            cli.app(["fix", "--attach", "--output-dir", str(tmp_path / "out")])
        except SystemExit as exc:
            code = exc.code
        stdout = out.getvalue().decode("utf-8", "replace")
        stderr = err.getvalue().decode("utf-8", "replace")

    assert code == 2  # a real rollback still exits with 2
    assert "窗口与磁盘不一致" in stdout
    assert "请勿保存" in stdout
    assert "[bold" not in stdout and "[/" not in stdout, "the warning must be rendered, not printed as markup"
    assert "Traceback" not in stderr
