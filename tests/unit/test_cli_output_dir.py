"""Offline unit tests for the --output-dir safety guard shared by `schguard fix` and `schguard agent`."""

from __future__ import annotations

import hashlib
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from schguard import cli
from schguard.eda import EdaCliError, ProjectIdentity, SessionHandle


def _make_project(root: Path, name: str) -> Path:
    """Create a minimal .eprj3 project directory and return it."""
    proj = root / name
    (proj / "sch").mkdir(parents=True)
    (proj / f"{name}.eprj3").write_text("{}", encoding="utf-8")
    (proj / "sch" / "main.esch2").write_text("{}", encoding="utf-8")
    return proj


def _tree_digest(root: Path) -> tuple[tuple[str, str], ...]:
    """Stable (relative path, sha256-or-dir) listing, used to prove a directory was left untouched."""
    items: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            items.append((rel + "/", "dir"))
        else:
            items.append((rel, hashlib.sha256(path.read_bytes()).hexdigest()))
    return tuple(items)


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


class _StopBeforeEco(RuntimeError):
    """Raised by the stubbed executor to prove the CLI stopped exactly where expected."""


def _stop_before_eco(*args: Any, **kwargs: Any) -> Any:
    raise _StopBeforeEco()


class _RecordingClient:
    """EdaClient stand-in: records what the CLI asked for and never launches the real EDA CLI."""

    live_project_index: Path = Path(".")  # set per test by the no_real_eda fixture

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.calls: list[str] = []

    def save_and_sync(self, handle: SessionHandle) -> dict[str, Any]:
        self.calls.append("save_and_sync")
        return {}

    @contextmanager
    def attached_session(self, *, session_id: str | None = None, project_path: Path | None = None, **kwargs: Any):
        self.calls.append("attached_session")
        idx = self.live_project_index
        yield SessionHandle(
            session_id="user-window-01",
            project_index=idx,
            project_dir=idx.parent,
            project_name=idx.parent.name,
            headless=False,
            owned_by_cli=False,
            origin="user",
            identity=ProjectIdentity(project_id="proj-1", schematic_name="Schematic1", page_name="P1"),
        )


# ------------------------------------------------------------------
# 1. Output directory overlapping the source project
# ------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["same", "inside_source", "parent_of_source", "far_ancestor"])
def test_output_dir_overlapping_the_source_is_rejected_without_touching_anything(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "examples"
    src = _make_project(root, "case01")
    _make_project(root, "case02")  # a sibling project must survive as well
    before = _tree_digest(root)
    dst = {
        "same": src,
        "inside_source": src / "out",
        "parent_of_source": root,
        "far_ancestor": tmp_path,
    }[kind]

    with pytest.raises(EdaCliError) as exc_info:
        cli._prepare_target_project(src, dst)

    assert exc_info.value.code == "OUTPUT_DIR_OVERLAPS_SOURCE"
    assert _tree_digest(root) == before
    assert not (src / "out").exists()


# ------------------------------------------------------------------
# 2. Safe destinations
# ------------------------------------------------------------------


def test_output_dir_new_directory_gets_a_marked_copy_and_leaves_the_source_untouched(tmp_path: Path) -> None:
    src = _make_project(tmp_path, "case01")
    (src / ".schguard_cache" / "chips").mkdir(parents=True)
    (src / ".schguard_cache" / "chips" / "C00001.json").write_text("{}", encoding="utf-8")
    (src / ".schguard_reports_case01").mkdir()
    (src / ".schguard_reports_case01" / "eco_report.md").write_text("stale report", encoding="utf-8")
    before = _tree_digest(src)
    dst = tmp_path / "out" / "case01"

    idx = cli._prepare_target_project(src, dst)

    assert idx == (dst / "case01.eprj3").resolve()
    assert _tree_digest(src) == before
    assert (dst / "sch" / "main.esch2").is_file()
    assert (dst / ".schguard_cache" / "chips" / "C00001.json").is_file(), "learned chip cards must be carried over"
    assert not (dst / ".schguard_reports_case01").exists(), "previous reports must not be carried over"
    assert (dst / cli._OUTPUT_MARKER).read_text(encoding="utf-8").strip() == str(src.resolve())


def test_output_dir_existing_empty_directory_is_reused(tmp_path: Path) -> None:
    src = _make_project(tmp_path, "case01")
    dst = tmp_path / "out"
    dst.mkdir()

    cli._prepare_target_project(src, dst)

    assert (dst / "case01.eprj3").is_file()
    assert (dst / cli._OUTPUT_MARKER).is_file()


def test_output_dir_previous_copy_is_replaced_but_a_foreign_directory_is_preserved(tmp_path: Path) -> None:
    src = _make_project(tmp_path, "case01")

    # A directory SchGuard created earlier carries the marker, so it may be rebuilt from scratch.
    own_copy = tmp_path / "own_copy"
    cli._prepare_target_project(src, own_copy)
    stale = own_copy / "leftover.esch2"
    stale.write_text("x", encoding="utf-8")
    cli._prepare_target_project(src, own_copy)
    assert not stale.exists()
    assert (own_copy / "case01.eprj3").is_file()

    # A directory that holds someone else's files does not, so it is refused rather than wiped.
    foreign = tmp_path / "mine"
    foreign.mkdir()
    (foreign / "notes.txt").write_text("keep me", encoding="utf-8")
    before = _tree_digest(foreign)
    with pytest.raises(EdaCliError) as exc_info:
        cli._prepare_target_project(src, foreign)
    assert exc_info.value.code == "OUTPUT_DIR_NOT_OWNED"
    assert _tree_digest(foreign) == before


def test_output_dir_pointing_at_a_file_is_rejected(tmp_path: Path) -> None:
    src = _make_project(tmp_path, "case01")
    target = tmp_path / "afile.txt"
    target.write_text("x", encoding="utf-8")

    with pytest.raises(EdaCliError) as exc_info:
        cli._prepare_target_project(src, target)

    assert exc_info.value.code == "OUTPUT_DIR_NOT_OWNED"
    assert target.read_text(encoding="utf-8") == "x"


# ------------------------------------------------------------------
# 3. Every CLI call site goes through the same guard
# ------------------------------------------------------------------


@pytest.fixture
def no_real_eda(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Replace the EDA client and the ECO entry points so nothing external can run."""
    monkeypatch.setattr(_RecordingClient, "live_project_index", _make_project(tmp_path / "live", "case_live") / "case_live.eprj3")
    monkeypatch.setattr(cli, "EdaClient", _RecordingClient)
    monkeypatch.setattr(cli, "execute_eco_transaction", _stop_before_eco)
    monkeypatch.setattr(cli, "run_agent", lambda *a, **k: pytest.fail("run_agent must not be reached"))


@pytest.mark.parametrize(
    ("command", "expected_exit"),
    [
        (["fix"], 2),  # plain path: the error reaches the top-level handler
        (["fix", "--attach"], 1),  # --attach paths report EdaCliError in-command
        (["agent", "--vendor", "mock"], 1),
        (["agent", "--vendor", "mock", "--attach"], 1),
    ],
)
def test_cli_refuses_an_output_dir_that_contains_the_project_being_fixed(
    tmp_path: Path,
    no_real_eda: None,
    command: list[str],
    expected_exit: int,
) -> None:
    """`-o <parent of the source>` used to rmtree the source before copying; every entry point must refuse it."""
    root = tmp_path / "examples"
    src = _make_project(root, "case01")
    before = _tree_digest(tmp_path)
    if "--attach" in command:
        # The attached window owns live/case_live, so its parent is the dangerous destination.
        args = [*command, "--output-dir", str(tmp_path / "live")]
    else:
        args = [*command, str(src), "--output-dir", str(root)]

    code, _out, _err = _invoke_entrypoint(args)

    assert code == expected_exit
    assert _tree_digest(tmp_path) == before


def test_cli_fix_copies_to_a_disjoint_output_dir_and_runs_the_eco_on_the_copy(
    tmp_path: Path,
    no_real_eda: None,
) -> None:
    src = _make_project(tmp_path / "examples", "case01")
    before = _tree_digest(src)
    out = tmp_path / "out"

    with pytest.raises(_StopBeforeEco):
        _invoke_entrypoint(["fix", str(src), "--output-dir", str(out)])

    assert (out / "case01.eprj3").is_file()
    assert (out / cli._OUTPUT_MARKER).is_file()
    assert _tree_digest(src) == before
