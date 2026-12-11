"""Unit tests for refusing a revision request on a non-local (attached) project before anything is read."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from schguard.agent import LlmClient, build_provider_config, run_agent
from schguard.agent import loop
from schguard.eco import EcoExecutionReport
from schguard.eda import DrcReport, EdaCliError, OverlapReport, ProjectIdentity, SessionHandle


def _netlist() -> dict[str, Any]:
    """One extended-part resistor, which gives the agent exactly one operation to approve."""
    return {
        "projectId": "p1",
        "components": {
            "r2": {
                "props": {
                    "Unique ID": "r2",
                    "Designator": "R2",
                    "Value": "1kΩ",
                    "Supplier Part": "C22548",
                    "JLCPCB Part Class": "Extended Part",
                    "Supplier Footprint": "0603",
                },
                "pinInfoMap": {},
            },
        },
    }


class _ScriptedLlm:
    """OpenAI-compatible endpoint that answers the agent's calls in order and counts how many arrive.

    Call 1 is the intent (Stage 1), call 2 the plan approval (Stage 2) and call 3 the summary (Stage 3).
    """

    def __init__(self, *, dry_run: bool) -> None:
        self.dry_run = dry_run
        self.requests = 0

    def __call__(self, _request: httpx.Request) -> httpx.Response:
        self.requests += 1
        answers = [
            json.dumps({"objective": "优化BOM", "locked_components": [], "locked_nets": [], "dry_run": self.dry_run}),
            json.dumps(
                {
                    "approved_op_ids": ["ECO-01"],
                    "rejected_ops": [],
                    "engineering_diagnosis": "R2 可换为基础库器件",
                    "manual_tradeoff_advice": [],
                }
            ),
            "已完成审查。",
        ]
        text = answers[self.requests - 1] if self.requests <= len(answers) else answers[-1]
        return httpx.Response(200, json={"model": "test-model", "choices": [{"message": {"content": text}}]})


class _FakeEda:
    """EdaClient stand-in: yields one attached window and counts how often the baseline is read."""

    def __init__(self, handle: SessionHandle) -> None:
        self.handle = handle
        self.baselines_read = 0

    @contextmanager
    def attached_session(self, **kwargs: Any) -> Any:
        yield self.handle

    def collect_baseline(self, handle: SessionHandle, **kwargs: Any) -> tuple[dict[str, Any], DrcReport, OverlapReport]:
        self.baselines_read += 1
        return _netlist(), DrcReport(), OverlapReport()


def _non_local_handle() -> SessionHandle:
    """A cloud / non-`.eprj3` window: nothing on disk to snapshot or roll back."""
    return SessionHandle(
        session_id="user-window-01",
        project_index=None,
        project_dir=None,
        project_name="Cloud Project",
        headless=False,
        owned_by_cli=False,
        origin="user",
        identity=ProjectIdentity(project_id="cloud-1", schematic_name="Schematic1", page_name="P1"),
    )


def _local_handle(tmp_path: Path) -> SessionHandle:
    project = tmp_path / "examples" / "case01"
    (project / "sch").mkdir(parents=True)
    index = project / "case01.eprj3"
    index.write_text("{}", encoding="utf-8")
    return SessionHandle(
        session_id="user-window-02",
        project_index=index,
        project_dir=project,
        project_name="case01",
        headless=False,
        owned_by_cli=False,
        origin="user",
        identity=ProjectIdentity(project_id="proj-1", schematic_name="Schematic1", page_name="P1"),
    )


def _run_agent(tmp_path: Path, llm: _ScriptedLlm, eda: _FakeEda, **kwargs: Any) -> Any:
    config = build_provider_config("qwen", api_key="qwen-test")
    with httpx.Client(transport=httpx.MockTransport(llm)) as http:
        return run_agent(
            None,
            "请审查并优化BOM",
            config,
            attach=True,
            report_dir=tmp_path / "agent_out",
            llm_client=LlmClient(config, http_client=http),
            eda_client=eda,
            **kwargs,
        )


def test_revision_request_on_a_non_local_project_is_refused_before_anything_is_read(tmp_path: Path) -> None:
    eda = _FakeEda(_non_local_handle())
    llm = _ScriptedLlm(dry_run=False)

    with pytest.raises(EdaCliError) as exc_info:
        _run_agent(tmp_path, llm, eda)

    assert exc_info.value.code == "NON_LOCAL_EPRJ3_ATTACH"
    assert "--dry-run" in str(exc_info.value)
    # Only the intent was asked for; the schematic was never read and no plan was requested.
    assert llm.requests == 1
    assert eda.baselines_read == 0


def test_read_only_request_on_a_non_local_project_runs_to_the_summary(tmp_path: Path) -> None:
    eda = _FakeEda(_non_local_handle())
    llm = _ScriptedLlm(dry_run=True)

    result = _run_agent(tmp_path, llm, eda)

    assert llm.requests == 3  # intent, plan, summary
    assert eda.baselines_read == 1
    assert result.eco_report is None
    assert Path(result.trace_file).is_file()


def test_dry_run_override_lets_a_non_local_project_be_reviewed(tmp_path: Path) -> None:
    eda = _FakeEda(_non_local_handle())
    llm = _ScriptedLlm(dry_run=False)  # the model itself did not ask for a read-only run

    result = _run_agent(tmp_path, llm, eda, dry_run_override=True)

    assert result.intent.dry_run is True
    assert result.eco_report is None
    assert llm.requests == 3


def test_local_project_revision_goes_ahead_to_the_eco_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    eda = _FakeEda(_local_handle(tmp_path))
    llm = _ScriptedLlm(dry_run=False)
    executed: list[dict[str, Any]] = []

    def fake_execute(project_path: Path, **kwargs: Any) -> EcoExecutionReport:
        executed.append(kwargs)
        audit = kwargs["precomputed_baseline"][1]
        return EcoExecutionReport(
            project_name="case01",
            project_dir=str(Path(project_path).parent),
            status="COMMITTED",
            baseline_digest="a" * 64,
            final_digest="b" * 64,
            audit_before=audit,
            audit_after=audit,
        )

    monkeypatch.setattr(loop, "execute_eco_transaction", fake_execute)

    result = _run_agent(tmp_path, llm, eda)

    assert len(executed) == 1
    assert executed[0]["existing_handle"] is eda.handle
    assert executed[0]["precomputed_baseline"] is not None
    assert result.eco_report is not None
    assert result.eco_report.status == "COMMITTED"
