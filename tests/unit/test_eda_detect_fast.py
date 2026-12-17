"""Offline unit tests for subprocess-free EdaClient construction and executable resolution."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import schguard.eda.client as eda_client_module
from schguard.eda import EdaClient, EdaCliError, detector


@pytest.fixture(autouse=True)
def _fresh_executable_cache() -> Any:
    """`EdaClient()` resolves its executable once per process; keep each test's monkeypatches effective."""
    eda_client_module._default_executable.cache_clear()
    yield
    eda_client_module._default_executable.cache_clear()


def _forbidden_run(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("constructing EdaClient() must not launch a subprocess")


# A path that needs no real file: it is only resolved, never executed.
_FAKE_EXE = r"C:\eda\lceda-pro.exe"


def _fake_candidates() -> Any:
    return iter([("mainland", _FAKE_EXE)])


# ------------------------------------------------------------------
# 1. Construction
# ------------------------------------------------------------------


def test_edclient_construction_never_launches_a_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("schguard.eda.client.subprocess.run", _forbidden_run)
    monkeypatch.setattr("schguard.eda.detector.subprocess.run", _forbidden_run)
    monkeypatch.setattr(detector, "_iter_candidates", _fake_candidates)

    eda = EdaClient()

    assert eda.executable == str(Path(_FAKE_EXE).resolve())
    assert eda.default_timeout == 90


def test_edclient_construction_is_fast_even_on_a_cold_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old constructor ran three CLI probes (about 5 s); the new one only performs path lookups.

    The bound is deliberately generous so the test is not flaky on a slow or antivirus-scanned disk;
    the measured times are printed for inspection.
    """
    for key in ("LCEDA_PRO_CLI", "EASYEDA_PRO_CLI"):
        monkeypatch.delenv(key, raising=False)

    def construct() -> None:
        try:
            EdaClient()
        except EdaCliError as exc:
            assert exc.code == "CLI_NOT_FOUND"  # acceptable on a machine without the EDA installed

    started = time.perf_counter()
    construct()
    cold = time.perf_counter() - started
    started = time.perf_counter()
    construct()
    warm = time.perf_counter() - started
    print(f"\nEdaClient() construction: cold={cold * 1000:.1f} ms, warm={warm * 1000:.1f} ms")

    assert cold < 0.25, f"cold construction took {cold:.3f}s"
    assert warm < 0.01, f"warm construction took {warm:.3f}s"


def test_edclient_caches_missing_lookup_until_env_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def missing_candidates() -> Any:
        nonlocal calls
        calls += 1
        return iter([])

    monkeypatch.setattr(detector, "_iter_candidates", missing_candidates)
    for key in ("LCEDA_PRO_CLI", "EASYEDA_PRO_CLI"):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(EdaCliError) as first:
        EdaClient()
    with pytest.raises(EdaCliError) as second:
        EdaClient()

    assert first.value.code == "CLI_NOT_FOUND"
    assert second.value.code == "CLI_NOT_FOUND"
    assert calls == 1

    # Changing an EDA env var invalidates the cache key automatically.
    fake = tmp_path / "lceda-pro.exe"
    fake.write_bytes(b"MZ")
    monkeypatch.undo()
    monkeypatch.setenv("LCEDA_PRO_CLI", str(fake))
    monkeypatch.delenv("EASYEDA_PRO_CLI", raising=False)

    eda = EdaClient()
    assert eda.executable == str(fake.resolve())


# ------------------------------------------------------------------
# 2. Resolution order
# ------------------------------------------------------------------


def test_resolve_eda_executable_prefers_the_env_var_over_path_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "lceda-pro.exe"
    fake.write_bytes(b"MZ")
    monkeypatch.setenv("LCEDA_PRO_CLI", str(fake))
    monkeypatch.delenv("EASYEDA_PRO_CLI", raising=False)
    monkeypatch.setattr(detector.shutil, "which", lambda cmd: str(tmp_path / "from-path" / cmd))

    assert detector.resolve_eda_executable() == str(fake.resolve())


def test_resolve_eda_executable_reports_missing_and_honours_an_explicit_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(detector, "_iter_candidates", lambda: iter([]))
    assert detector.resolve_eda_executable() is None

    explicit = tmp_path / "custom-lceda-pro.exe"
    explicit.write_bytes(b"MZ")
    assert detector.resolve_eda_executable(str(explicit)) == str(explicit.resolve())
    assert detector.resolve_eda_executable(str(tmp_path / "missing.exe")) is None


def test_resolve_eda_executable_stops_at_the_first_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only `doctor` needs every installed edition; a plain lookup must not scan further after a hit."""
    seen: list[str] = []

    def candidates() -> Any:
        seen.append("started")
        yield ("mainland", r"C:\eda\lceda-pro.exe")
        seen.append("went past the first hit")
        yield ("international", r"C:\eda\easyeda-pro.exe")

    monkeypatch.setattr(detector, "_iter_candidates", candidates)

    assert detector.resolve_eda_executable() == str(Path(r"C:\eda\lceda-pro.exe").resolve())
    assert seen == ["started"]


# ------------------------------------------------------------------
# 3. `schguard doctor` still probes the client
# ------------------------------------------------------------------


def test_detect_eda_cli_still_probes_version_doctor_and_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(detector, "_iter_candidates", _fake_candidates)
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        seen.append(cmd[1:])
        if cmd[1:] == ["--help"]:
            return SimpleNamespace(stdout="JLCEDA Pro 4.1.126.e878aa07\nUsage: lceda-pro <command>")
        if cmd[1:] == ["doctor"]:
            return SimpleNamespace(stdout=json.dumps({"ok": True, "value": {"connected": True}}))
        return SimpleNamespace(stdout=json.dumps({"ok": True, "value": {"mode": "ONLINE"}}))

    monkeypatch.setattr("schguard.eda.detector.subprocess.run", fake_run)

    info = detector.detect_eda_cli()

    assert info.ok is True
    assert info.executable == str(Path(_FAKE_EXE).resolve())
    assert info.version == "4.1.126"
    assert info.min_version_satisfied is True
    assert info.bridge_connected is True
    assert info.mode == "ONLINE"
    assert seen == [["--help"], ["doctor"], ["mode", "query"]]


def test_detect_eda_cli_does_not_probe_an_explicit_path_that_does_not_exist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("schguard.eda.detector.subprocess.run", _forbidden_run)

    info = detector.detect_eda_cli(explicit_path=str(tmp_path / "nope.exe"))

    assert info.ok is False
    assert any("not found" in warning for warning in info.warnings)
