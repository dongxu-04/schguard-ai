"""Offline unit tests for the CLI error surface: missing EDA client, CLI timeouts, and argument validation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import schguard.eda.client as eda_client_module
from schguard import cli
from schguard.core.rules import ALL_RULE_GROUPS
from schguard.eda import EdaCliError, EdaClient
from schguard.eda import detector


def _invoke_entrypoint(args: list[str]) -> tuple[int | None, str, str]:
    """Run `cli.app` the way the `schguard` console script does.

    `CliRunner.invoke` goes straight to the underlying command and skips `Typer.__call__`, where the
    top-level EdaCliError handler lives, so the app is called directly inside the runner's stream isolation.
    """
    runner = CliRunner()
    saved_hook = sys.excepthook
    code: int | None = 0
    with runner.isolation() as (out, err, _combined):
        try:
            cli.app(args)
        except SystemExit as exc:
            code = exc.code
        # Must be read while isolation is active: the streams are closed on exit.
        stdout = out.getvalue().decode("utf-8", "replace")
        stderr = err.getvalue().decode("utf-8", "replace")
    sys.excepthook = saved_hook
    return code, stdout, stderr


def _flat(text: str) -> str:
    """Drop all whitespace, so assertions survive Rich line folding at the console width."""
    return "".join(text.split())


@pytest.fixture(autouse=True)
def _fresh_executable_cache() -> Any:
    """`EdaClient()` resolves its executable once per process; keep each test's monkeypatches effective."""
    eda_client_module._default_executable.cache_clear()
    yield
    eda_client_module._default_executable.cache_clear()


def _a_netlist_file(tmp_path: Path) -> Path:
    netlist = {
        "projectId": "error-surface",
        "components": {
            "r1": {
                "props": {
                    "Unique ID": "r1",
                    "Designator": "R1",
                    "DeviceName": "10kΩ",
                    "Value": "10kΩ",
                    "Supplier Part": "C25804",
                    "JLCPCB Part Class": "Basic Part",
                    "Supplier Footprint": "0603",
                    "Tolerance": "±1%",
                },
                "pinInfoMap": {
                    "1": {"number": "1", "name": "1", "net": "GND"},
                    "2": {"number": "2", "name": "2", "net": "GND"},
                },
            }
        },
    }
    path = tmp_path / "net.json"
    path.write_text(json.dumps(netlist, ensure_ascii=False), encoding="utf-8")
    return path


# ------------------------------------------------------------------
# 1. No EDA client installed
# ------------------------------------------------------------------


def _simulate_missing_eda(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(detector, "_iter_candidates", lambda: iter([]))
    monkeypatch.delenv("LCEDA_PRO_CLI", raising=False)
    monkeypatch.delenv("EASYEDA_PRO_CLI", raising=False)


def test_eda_client_reports_a_missing_client_as_cli_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _simulate_missing_eda(monkeypatch)
    with pytest.raises(EdaCliError) as exc_info:
        EdaClient()
    assert exc_info.value.code == "CLI_NOT_FOUND"


@pytest.mark.parametrize("argv_kind", ["validate", "sessions", "sessions_json", "inspect"])
def test_missing_eda_client_is_reported_as_one_line_and_exit_code_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv_kind: str,
) -> None:
    """These commands construct EdaClient() outside any try block and used to dump a raw traceback."""
    _simulate_missing_eda(monkeypatch)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    sheet = project_dir / "sheet.esch2"
    sheet.write_text("{}", encoding="utf-8")
    argv = {
        "validate": ["validate", str(sheet), "--json"],
        "sessions": ["sessions"],
        "sessions_json": ["sessions", "--json"],
        "inspect": ["inspect", str(project_dir)],
    }[argv_kind]

    code, out, err = _invoke_entrypoint(argv)

    assert code == 2
    assert out == "", "JSON consumers must not receive error prose on stdout"
    flat = _flat(err)
    assert "[CLI_NOT_FOUND]" in flat
    assert "Traceback" not in flat
    assert "LCEDA_PRO_CLI" in flat, "the remedy must be printed alongside the error"


# ------------------------------------------------------------------
# 2. Subprocess failures
# ------------------------------------------------------------------


def _slow_run(*args: Any, **kwargs: Any) -> Any:
    raise subprocess.TimeoutExpired(cmd=["lceda-pro", "session", "list"], timeout=5)


def test_timeout_and_unlaunchable_executable_become_eda_cli_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("schguard.eda.client.subprocess.run", _slow_run)
    eda = EdaClient(executable="lceda-pro")
    with pytest.raises(EdaCliError) as timeout_info:
        eda._run_cli(["session", "list"], timeout=5)
    assert timeout_info.value.code == "CLI_TIMEOUT"

    def missing_run(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError(2, "No such file or directory", "lceda-pro")

    monkeypatch.setattr("schguard.eda.client.subprocess.run", missing_run)
    with pytest.raises(EdaCliError) as missing_info:
        eda._run_cli(["session", "list"])
    assert missing_info.value.code == "CLI_NOT_FOUND"


def test_cli_timeout_is_reported_as_one_line_and_exit_code_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(detector, "_iter_candidates", lambda: iter([("mainland", r"C:\eda\lceda-pro.exe")]))
    monkeypatch.setattr("schguard.eda.client.subprocess.run", _slow_run)

    code, out, err = _invoke_entrypoint(["sessions", "--json"])

    assert code == 2
    assert out == ""
    assert "[CLI_TIMEOUT]" in _flat(err)


# ------------------------------------------------------------------
# 3. `check --rule` validates its arguments
# ------------------------------------------------------------------


def test_check_rejects_unknown_rule_groups_and_lists_the_valid_ones(tmp_path: Path) -> None:
    netlist = _a_netlist_file(tmp_path)

    code, out, err = _invoke_entrypoint(["check", str(netlist), "--rule", "R9_NOPE", "--json"])

    assert code == 1
    assert out == ""
    flat = _flat(err)
    assert "未知的规则组:R9_NOPE。" in flat
    for name in ALL_RULE_GROUPS:
        assert name in flat


def test_check_accepts_known_rule_groups(tmp_path: Path) -> None:
    netlist = _a_netlist_file(tmp_path)

    code, out, _err = _invoke_entrypoint(["check", str(netlist), "--rule", "R3_POWER", "--json"])

    assert code == 0
    payload = json.loads(out)
    assert all(finding["rule_id"].startswith("R3_") for finding in payload["findings"])


# ------------------------------------------------------------------
# 4. Error text must be printed literally
# ------------------------------------------------------------------


def test_error_messages_containing_brackets_are_printed_literally(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session listings carry "[user]"-style tags; Rich must not eat them as console markup, and stdout stays clean."""

    class _FailingClient:
        def attached_session(self, **kwargs: Any) -> Any:
            raise EdaCliError("未找到活跃会话 `abc`。当前活跃窗口: 1111 [user] DemoBoard", code="SESSION_NOT_FOUND")

    monkeypatch.setattr(cli, "EdaClient", _FailingClient)

    for argv in (["check", "--attach"], ["check", "--attach", "--json"]):
        code, out, err = _invoke_entrypoint(argv)

        assert code == 2
        assert out == "", "EdaCliError must go to stderr so --json stdout is never corrupted"
        flat = _flat(err)
        assert "[SESSION_NOT_FOUND]" in flat
        assert "[user]DemoBoard" in flat
