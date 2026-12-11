"""Unit tests for content-fingerprinted operation IDs: `check --with-plan` output and `fix --approve-op` matching."""

from __future__ import annotations

import copy
import io
import json
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import typer
from rich.console import Console
from typer.testing import CliRunner

from schguard import cli
from schguard.core import build_ir_from_netlist
from schguard.core.rules import run_audit
from schguard.eco import EcoExecutionReport, EcoOperation, compile_eco_plan
from schguard.eda import DrcReport, OverlapReport, ProjectIdentity, SessionHandle

_FINGERPRINT = re.compile(r"^[0-9a-f]{8}$")


def _netlist() -> dict[str, Any]:
    """Project whose plan (R1 locked) is exactly: pull-downs on CC1 and CC2, plus a BOM swap of R2."""
    extended = {"JLCPCB Part Class": "Extended Part", "Supplier Footprint": "0603"}
    return {
        "projectId": "p1",
        "components": {
            "j1": {
                "props": {"Unique ID": "j1", "Designator": "J1", "DeviceName": "TYPE-C-16P", "Supplier Part": "C2765186"},
                "pinInfoMap": {
                    "1": {"number": "1", "name": "CC1", "net": "CC1"},
                    "2": {"number": "2", "name": "CC2", "net": "CC2"},
                },
            },
            "r1": {"props": {"Unique ID": "r1", "Designator": "R1", "Value": "10kΩ", "Supplier Part": "C98220", **extended}, "pinInfoMap": {}},
            "r2": {"props": {"Unique ID": "r2", "Designator": "R2", "Value": "1kΩ", "Supplier Part": "C22548", **extended}, "pinInfoMap": {}},
        },
    }


def _plan(netlist: dict[str, Any] | None = None) -> list[EcoOperation]:
    """Compile the plan the way `check --with-plan` does for the given project."""
    ir = build_ir_from_netlist(copy.deepcopy(netlist or _netlist()))
    return compile_eco_plan(run_audit(ir, locked_components=["R1"]))


def _op(**overrides: Any) -> EcoOperation:
    fields: dict[str, Any] = dict(
        op_id="ECO-01",
        rule_id="R1_USBC_CC_MISSING_PULLDOWN",
        action_type="add_pull_resistor",
        target_net="CC1",
        params={"resistance_ohm": 5100.0, "pull_to": "GND", "connected_nets": ["CC1", "GND"]},
        reason="CC1 has no pull-down",
    )
    return EcoOperation(**{**fields, **overrides})


# ------------------------------------------------------------------
# 1. The fingerprint itself
# ------------------------------------------------------------------


def test_canned_project_yields_three_distinct_operations() -> None:
    ops = _plan()

    assert [op.op_id for op in ops] == ["ECO-01", "ECO-02", "ECO-03"]
    assert {op.target_net for op in ops if op.action_type == "add_pull_resistor"} == {"CC1", "CC2"}
    assert [op.target_designator for op in ops if op.action_type == "replace_component"] == ["R2"]


def test_fingerprint_is_a_short_digest_of_the_content_and_ref_id_pairs_it_with_the_number() -> None:
    op = _op()

    assert _FINGERPRINT.match(op.fingerprint)
    assert op.fingerprint == _op().fingerprint
    assert op.ref_id == f"ECO-01@{op.fingerprint}"


def test_fingerprint_ignores_the_plan_position_the_reason_and_parameter_order() -> None:
    base = _op()

    assert _op(op_id="ECO-07", reason="worded differently").fingerprint == base.fingerprint
    reordered = _op(params={"connected_nets": ["CC1", "GND"], "pull_to": "GND", "resistance_ohm": 5100.0})
    assert reordered.fingerprint == base.fingerprint


@pytest.mark.parametrize(
    "overrides",
    [
        {"rule_id": "R2_I2C_MISSING_PULLUP"},
        {"action_type": "add_decoupling_cap"},
        {"target_designator": "R7"},
        {"target_net": "CC2"},
        {"params": {"resistance_ohm": 10000.0, "pull_to": "GND", "connected_nets": ["CC1", "GND"]}},
        {"params": {"resistance_ohm": 5100.0, "pull_to": "GND", "connected_nets": ["CC2", "GND"]}},
        {"params": {"resistance_ohm": 5100.0, "connected_nets": ["CC1", "GND"]}},  # a key removed
        {"params": {"resistance_ohm": 5100.0, "pull_to": "GND", "connected_nets": ["CC1", "GND"], "extra": 1}},  # a key added
    ],
)
def test_fingerprint_changes_with_every_field_that_defines_what_the_operation_does(overrides: dict[str, Any]) -> None:
    assert _op(**overrides).fingerprint != _op().fingerprint


def test_plan_ref_ids_are_distinct_and_identical_each_time_the_same_project_is_audited() -> None:
    first = [op.ref_id for op in _plan()]

    assert len(set(first)) == len(first)
    assert [op.ref_id for op in _plan()] == first


# ------------------------------------------------------------------
# 2. Parsing the tokens
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("ECO-01@1a2b3c4d", ("ECO-01", "1a2b3c4d")),
        ("  eco-02@1A2B3C4D ", ("ECO-02", "1a2b3c4d")),
        ("1a2b3c4d", ("", "1a2b3c4d")),
        ("ECO-03", ("ECO-03", "")),
    ],
)
def test_parse_approve_op_accepts_the_three_documented_forms(token: str, expected: tuple[str, str]) -> None:
    assert cli._parse_approve_op(token) == expected


@pytest.mark.parametrize(
    "token",
    ["", "   ", "ECO-01@", "@1a2b3c4d", "ECO-01@1a2b3c4", "ECO-01@1a2b3c4dd", "ECO-01@1A2B3C4G", "ECO-1a", "eco", "1a2b3c4g", "ECO- 01", "ECO-01@1a2b3c4d@x", "pull-resistor"],
)
def test_parse_approve_op_rejects_anything_else(token: str) -> None:
    assert cli._parse_approve_op(token) is None


# ------------------------------------------------------------------
# 3. Matching tokens against the plan
# ------------------------------------------------------------------


@pytest.fixture
def console_out(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    """Collect what `fix` prints on the regular (stdout) console."""
    buffer = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buffer, width=250, no_color=True, highlight=False))
    return buffer


def _exit_code(call: Any) -> int:
    with pytest.raises(typer.Exit) as exc_info:
        call()
    return int(exc_info.value.exit_code)


def test_full_ref_id_selects_exactly_that_operation() -> None:
    ops = _plan()
    chosen = ops[1]

    assert cli._select_approved_ops(ops, [chosen.ref_id], as_json=False) == [chosen]


def test_fingerprint_alone_selects_every_operation_with_that_content() -> None:
    twins = [_op(op_id="ECO-01"), _op(op_id="ECO-02")]
    other = _op(op_id="ECO-03", target_net="CC2")

    assert cli._select_approved_ops([twins[0], other, twins[1]], [twins[0].fingerprint], as_json=True) == twins


def test_several_approved_ids_are_combined_in_plan_order() -> None:
    ops = _plan()
    tokens = [ops[2].ref_id, ops[0].ref_id]

    assert cli._select_approved_ops(ops, tokens, as_json=False) == [ops[0], ops[2]]


def test_bare_number_is_accepted_with_a_warning_outside_json_mode(console_out: io.StringIO) -> None:
    ops = _plan()

    assert cli._select_approved_ops(ops, ["ECO-02"], as_json=False) == [ops[1]]
    warning = console_out.getvalue()
    assert "ECO-02" in warning
    assert "未带内容指纹" in warning


def test_bare_number_counts_as_unmatched_in_json_mode() -> None:
    ops = _plan()

    assert _exit_code(lambda: cli._select_approved_ops(ops, ["ECO-02"], as_json=True)) == 1


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        ("ECO-99", "当前计划中没有 ECO-99"),
        ("00000000", "当前计划中没有指纹为 00000000 的操作"),
        ("ECO-01@00000000", "内容与批准时不一致"),
    ],
)
def test_an_id_that_matches_nothing_exits_with_code_1_and_lists_what_can_be_approved(
    console_out: io.StringIO,
    token: str,
    reason: str,
) -> None:
    ops = _plan()

    code = _exit_code(lambda: cli._select_approved_ops(ops, [token], as_json=False))

    assert code == 1
    text = console_out.getvalue()
    assert reason in text
    for op in ops:
        assert op.ref_id in text


def test_one_unmatched_id_blocks_the_whole_batch() -> None:
    ops = _plan()
    tokens = [ops[0].ref_id, "ECO-99"]

    assert _exit_code(lambda: cli._select_approved_ops(ops, tokens, as_json=False)) == 1


# ------------------------------------------------------------------
# 4. Through the CLI
# ------------------------------------------------------------------


def _invoke(args: list[str]) -> tuple[int, str, str]:
    """Run `cli.app` the way the `schguard` console script does.

    `CliRunner.invoke` calls the underlying command directly and skips `Typer.__call__`, where the
    top-level error handler lives, so the app is called inside the runner's stream isolation instead.
    """
    runner = CliRunner()
    saved_hook = sys.excepthook
    code = 0
    try:
        with runner.isolation() as (out, err, _combined):
            try:
                cli.app(args)
            except SystemExit as exc:
                code = int(exc.code or 0)
            # Must be read while isolation is active: the streams are closed on exit.
            stdout = out.getvalue().decode("utf-8", "replace")
            stderr = err.getvalue().decode("utf-8", "replace")
    finally:
        sys.excepthook = saved_hook
    return code, stdout, stderr


def _make_project(root: Path, name: str = "case01") -> Path:
    project = root / name
    (project / "sch").mkdir(parents=True)
    (project / f"{name}.eprj3").write_text("{}", encoding="utf-8")
    return project


class _FakeEda:
    """EdaClient stand-in: the "open" project is whatever netlist the test installs; nothing external runs."""

    netlist: dict[str, Any] = {}
    executor_calls: list[dict[str, Any]] = []
    opened: list[Path] = []  # project index of every session the CLI asked for

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    @contextmanager
    def session(self, project_path: Path, **kwargs: Any) -> Any:
        self.opened.append(Path(project_path).resolve())
        yield SessionHandle(
            session_id="cli-headless-01",
            project_index=Path(project_path),
            project_dir=Path(project_path).parent,
            project_name=Path(project_path).parent.name,
            identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
        )

    def collect_baseline(self, handle: SessionHandle, **kwargs: Any) -> tuple[dict[str, Any], DrcReport, OverlapReport]:
        return copy.deepcopy(self.netlist), DrcReport(), OverlapReport()


def _fake_execute(project_path: Path, **kwargs: Any) -> EcoExecutionReport:
    """Executor stand-in: record what `fix` decided, then report a committed transaction."""
    _FakeEda.executor_calls.append(kwargs)
    audit = run_audit(build_ir_from_netlist(copy.deepcopy(_FakeEda.netlist)))
    return EcoExecutionReport(
        project_name=Path(project_path).parent.name,
        project_dir=str(Path(project_path).parent),
        status="COMMITTED",
        baseline_digest="a" * 64,
        final_digest="b" * 64,
        audit_before=audit,
        audit_after=audit,
    )


@pytest.fixture
def fake_eda(monkeypatch: pytest.MonkeyPatch) -> type[_FakeEda]:
    monkeypatch.setattr(_FakeEda, "netlist", _netlist())
    monkeypatch.setattr(_FakeEda, "executor_calls", [])
    monkeypatch.setattr(_FakeEda, "opened", [])
    monkeypatch.setattr(cli, "EdaClient", _FakeEda)
    monkeypatch.setattr(cli, "execute_eco_transaction", _fake_execute)
    # The canned project carries no .esch2 geometry, so there is nothing to overlay.
    monkeypatch.setattr(cli, "load_esch2_overlays", lambda project_dir: [])
    return _FakeEda


def _write_netlist(tmp_path: Path, netlist: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "netlist.json"
    path.write_text(json.dumps(netlist or _netlist(), ensure_ascii=False), encoding="utf-8")
    return path


def test_check_with_plan_json_publishes_each_operation_with_its_fingerprint_and_ref_id(tmp_path: Path) -> None:
    netlist_file = _write_netlist(tmp_path)

    code, out, _err = _invoke(["check", str(netlist_file), "--lock-component", "R1", "--with-plan", "--json"])

    assert code == 0
    published = json.loads(out)["candidate_eco_ops"]
    assert [item["op_id"] for item in published] == [op.op_id for op in _plan()]
    for item in published:
        fingerprint, ref_id = item.pop("fingerprint"), item.pop("ref_id")
        assert ref_id == f"{item['op_id']}@{fingerprint}"
        # The extra fields follow from the operation itself, so a consumer can recompute and verify them.
        assert EcoOperation.model_validate(item).fingerprint == fingerprint


def test_check_with_plan_table_shows_the_fingerprinted_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COLUMNS", "250")  # keep the wide table from wrapping the ID column
    netlist_file = _write_netlist(tmp_path)

    code, out, _err = _invoke(["check", str(netlist_file), "--lock-component", "R1", "--with-plan"])

    assert code == 0
    for op in _plan():
        assert op.ref_id in out


def test_fix_executes_only_the_operation_named_by_a_fingerprinted_id(tmp_path: Path, fake_eda: type[_FakeEda]) -> None:
    project = _make_project(tmp_path / "examples")
    chosen = _plan()[2]

    code, _out, _err = _invoke(["fix", str(project), "--lock-component", "R1", "--approve-op", chosen.ref_id])

    assert code == 0
    assert len(fake_eda.executor_calls) == 1
    call = fake_eda.executor_calls[0]
    assert [op.ref_id for op in call["operations"]] == [chosen.ref_id]
    # The audit the selection was matched against is handed over instead of being done twice.
    assert compile_eco_plan(call["precomputed_baseline"][1]) == _plan()
    assert call["existing_handle"].session_id == "cli-headless-01"
    assert fake_eda.opened == [(project / "case01.eprj3").resolve()]


def test_an_approval_from_before_the_project_changed_is_refused(
    tmp_path: Path,
    fake_eda: type[_FakeEda],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _make_project(tmp_path / "examples")
    # What `check --with-plan` showed the user: the plan for the project as it was then.
    approved = next(op for op in _plan() if op.target_net == "CC1")

    # The project is then edited: the CC1 net is renamed, so the operation in that position is now a different one.
    edited = _netlist()
    edited["components"]["j1"]["pinInfoMap"]["1"]["net"] = "CC1X"
    monkeypatch.setattr(fake_eda, "netlist", edited)

    code, out, _err = _invoke(["fix", str(project), "--lock-component", "R1", "--approve-op", approved.ref_id])

    assert code == 1
    assert fake_eda.executor_calls == []
    assert not (tmp_path / "examples" / ".schguard_reports_case01").exists(), "a refused run must not leave a report behind"
    assert approved.ref_id in out
    assert "内容与批准时不一致" in out


def test_fix_rejects_an_id_that_is_not_in_the_plan(tmp_path: Path, fake_eda: type[_FakeEda]) -> None:
    project = _make_project(tmp_path / "examples")

    code, out, _err = _invoke(["fix", str(project), "--lock-component", "R1", "--approve-op", "ECO-99"])

    assert code == 1
    assert fake_eda.executor_calls == []
    assert "当前计划中没有 ECO-99" in out


def test_fix_json_refuses_a_bare_number_and_keeps_stdout_empty(tmp_path: Path, fake_eda: type[_FakeEda]) -> None:
    project = _make_project(tmp_path / "examples")

    code, out, err = _invoke(["fix", str(project), "--lock-component", "R1", "--approve-op", "ECO-01", "--json"])

    assert code == 1
    assert fake_eda.executor_calls == []
    assert out == ""
    assert "--json 模式要求带内容指纹的 ID" in err


def test_fix_warns_but_proceeds_on_a_bare_number_outside_json_mode(tmp_path: Path, fake_eda: type[_FakeEda]) -> None:
    project = _make_project(tmp_path / "examples")

    code, out, _err = _invoke(["fix", str(project), "--lock-component", "R1", "--approve-op", "ECO-01"])

    assert code == 0
    assert [op.op_id for op in fake_eda.executor_calls[0]["operations"]] == ["ECO-01"]
    assert "未带内容指纹" in out


def test_malformed_ids_are_rejected_before_any_eda_session_is_opened(tmp_path: Path, fake_eda: type[_FakeEda]) -> None:
    project = _make_project(tmp_path / "examples")

    code, out, _err = _invoke(["fix", str(project), "--approve-op", "ECO-01", "--approve-op", "pull-resistor"])

    assert code == 1
    assert "pull-resistor" in out
    # The console wraps the hint at the terminal width, so compare without whitespace.
    assert "".join(cli._APPROVE_OP_FORMS.split()) in "".join(out.split())
    assert fake_eda.opened == []
    assert fake_eda.executor_calls == []


def test_fix_runs_to_the_end_and_writes_the_report(tmp_path: Path, fake_eda: type[_FakeEda]) -> None:
    """Regression: refactoring `fix` once left the report writer reading a variable that no longer existed."""
    project = _make_project(tmp_path / "examples")

    code, _out, _err = _invoke(["fix", str(project)])

    assert code == 0
    assert len(fake_eda.executor_calls) == 1
    call = fake_eda.executor_calls[0]
    assert call["operations"] is None, "without --approve-op every candidate is offered"
    assert call["precomputed_baseline"] is None, "without --approve-op the executor audits inside its own session"
    reports = tmp_path / "examples" / ".schguard_reports_case01"
    for name in ("eco_report.md", "eco_report.html", "eco_report.json"):
        assert (reports / name).is_file(), name


def test_fix_json_prints_the_transaction_report(tmp_path: Path, fake_eda: type[_FakeEda]) -> None:
    project = _make_project(tmp_path / "examples")
    report_dir = tmp_path / "reports"

    code, out, _err = _invoke(["fix", str(project), "--json", "--report-dir", str(report_dir)])

    assert code == 0
    assert json.loads(out)["status"] == "COMMITTED"
    assert (report_dir / "eco_report.json").is_file()
