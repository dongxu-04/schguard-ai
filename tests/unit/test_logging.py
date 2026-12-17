"""Package logging: SCHGUARD_LOG_LEVEL picks the level; the EDA client reports what it used to swallow."""

from __future__ import annotations

import io
import logging
from pathlib import Path

import pytest

from schguard import log
from schguard.core.knowledge import ChipKnowledgeStore
from schguard.eda import EdaClient, EdaCliError, SessionHandle
from schguard.eda.client import EdaClient as EdaClientClass


@pytest.fixture
def logs() -> ...:
    """Collect everything the package logs, whatever level the rest of the session chose."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger(log.ROOT_NAME)
    previous_level, previous_propagate = root.level, root.propagate
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    root.propagate = True
    yield stream
    root.removeHandler(handler)
    root.setLevel(previous_level)
    root.propagate = previous_propagate


def test_level_from_env_reads_a_level_name_and_rejects_anything_else() -> None:
    assert log.level_from_env({}) is None
    assert log.level_from_env({log.LEVEL_ENV_VAR: "debug"}) == logging.DEBUG
    assert log.level_from_env({log.LEVEL_ENV_VAR: " Warning "}) == logging.WARNING
    assert log.level_from_env({log.LEVEL_ENV_VAR: "CRITICAL"}) == logging.CRITICAL
    assert log.level_from_env({log.LEVEL_ENV_VAR: "loud"}) is None
    assert log.level_from_env({log.LEVEL_ENV_VAR: "10"}) is None


def test_setup_writes_to_the_given_stream_once_and_the_variable_sets_the_level(monkeypatch: pytest.MonkeyPatch) -> None:
    root = logging.getLogger(log.ROOT_NAME)
    stream = io.StringIO()
    saved = (root.handlers[:], root.level, root.propagate)
    try:
        root.handlers = []
        monkeypatch.delenv(log.LEVEL_ENV_VAR, raising=False)
        log.setup(stream=stream)
        handlers = root.handlers[:]
        assert len(handlers) == 1 and handlers[-1].stream is stream
        assert root.level == logging.WARNING
        assert root.propagate is False, "a host application's own handlers must not receive every message twice"

        log.get_logger("demo").warning("session %s left open", "abc")
        log.get_logger("demo").info("not shown at WARNING")
        assert stream.getvalue() == "WARNING schguard.demo: session abc left open\n"

        monkeypatch.setenv(log.LEVEL_ENV_VAR, "INFO")
        log.setup(stream=io.StringIO())
        assert root.handlers == handlers, "a second call keeps the handler it finds"
        assert root.level == logging.INFO
        log.setup(level=logging.ERROR)
        assert root.level == logging.ERROR
    finally:
        root.handlers, root.level, root.propagate = saved


def test_a_value_that_names_no_level_is_reported_and_warning_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(log.LEVEL_ENV_VAR, "loud")
    stream = io.StringIO()
    root = logging.getLogger(log.ROOT_NAME)
    saved = (root.handlers[:], root.level, root.propagate)
    try:
        root.handlers = []
        log.setup(stream=stream)
        assert root.level == logging.WARNING
        assert stream.getvalue() == (
            "WARNING schguard.log: SCHGUARD_LOG_LEVEL=loud names no level; "
            "DEBUG, INFO, WARNING, ERROR or CRITICAL are allowed. WARNING is used.\n"
        )
        # An explicit level overrides the environment variable, so no misleading WARNING fallback is logged.
        stream.seek(0)
        stream.truncate()
        log.setup(level=logging.ERROR, stream=stream)
        assert root.level == logging.ERROR
        assert stream.getvalue() == ""
    finally:
        root.handlers, root.level, root.propagate = saved


def test_get_logger_keeps_every_logger_below_the_package_root() -> None:
    assert log.get_logger("eda.client").name == "schguard.eda.client"
    assert log.get_logger("schguard.eda.client").name == "schguard.eda.client"


# ------------------------------------------------------------------
# What the EDA client reports instead of staying silent
# ------------------------------------------------------------------


def _client_failing_to_close(monkeypatch: pytest.MonkeyPatch) -> EdaClient:
    client = EdaClient(executable="lceda-pro")

    def failing(args: list[str], **_kwargs) -> dict:
        raise EdaCliError("window busy", code="CLI_TIMEOUT")

    monkeypatch.setattr(client, "_run_cli", failing)
    return client


def test_a_session_that_cannot_be_closed_is_reported(monkeypatch: pytest.MonkeyPatch, logs: io.StringIO) -> None:
    _client_failing_to_close(monkeypatch).close_session("abc123")

    assert logs.getvalue() == "WARNING schguard.eda.client: Session abc123 could not be closed and may still be open: window busy\n"


def test_a_failure_to_close_that_is_no_eda_error_is_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    client = EdaClient(executable="lceda-pro")

    def broken(args: list[str], **_kwargs) -> dict:
        raise RuntimeError("bug in this client")

    monkeypatch.setattr(client, "_run_cli", broken)
    with pytest.raises(RuntimeError, match="bug in this client"):
        client.close_session("abc123")


def test_a_page_that_cannot_be_exported_is_reported(monkeypatch: pytest.MonkeyPatch, logs: io.StringIO, tmp_path: Path) -> None:
    client = EdaClient(executable="lceda-pro")
    handle = SessionHandle(
        session_id="s1",
        identity={"project_id": "p", "schematic_name": "Main", "page_uuid": "u", "page_name": "Power"},
        pages=[{"schematic_uuid": "sch", "schematic_name": "Main", "page_uuid": "u", "page_name": "Power"}],
    )
    monkeypatch.setattr(
        client, "invoke_js", lambda *args, **kwargs: {"ok": True, "name": "Power.png", "mime": "image/png", "b64": "@@not base64@@"}
    )

    assert client.export_png(handle, tmp_path / "shots" / "Power.png") is None
    assert logs.getvalue().startswith("WARNING schguard.eda.client: Page Power could not be exported to ")

    def unreachable(*args: object, **kwargs: object) -> dict:
        raise EdaCliError("session gone", code="SESSION_NOT_FOUND")

    monkeypatch.setattr(client, "invoke_js", unreachable)
    logs.seek(0)
    logs.truncate()
    assert client.export_png(handle, tmp_path / "shots" / "Power.png") is None
    assert "SESSION_NOT_FOUND" not in logs.getvalue() and "session gone" in logs.getvalue()


def test_a_failed_save_request_still_waits_for_the_barriers(monkeypatch: pytest.MonkeyPatch, logs: io.StringIO) -> None:
    client = EdaClient(executable="lceda-pro")
    handle = SessionHandle(
        session_id="s1",
        identity={"project_id": "p", "schematic_name": "Main", "page_uuid": "u", "page_name": "Power"},
        pages=[{"schematic_uuid": "sch", "schematic_name": "Main", "page_uuid": "u", "page_name": "Power"}],
    )
    answers = iter([EdaCliError("save refused", code="INVOKE_FAILED"), {"consistent": {"ok": True}, "persist": {"ok": True}}])

    def invoke(*args: object, **kwargs: object) -> dict:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(client, "invoke_js", invoke)

    assert client.save_and_sync(handle) == {"consistent": {"ok": True}, "persist": {"ok": True}}
    assert logs.getvalue() == "DEBUG schguard.eda.client: Save request for session s1 failed: save refused\n"


def test_the_document_a_user_had_open_is_reported_when_it_cannot_be_restored(monkeypatch: pytest.MonkeyPatch, logs: io.StringIO) -> None:
    client = EdaClient(executable="lceda-pro")
    handle = SessionHandle(
        session_id="s1",
        identity={"project_id": "p", "schematic_name": "Main", "page_uuid": "page-2", "page_name": "Power"},
        pages=[{"schematic_uuid": "sch", "schematic_name": "Main", "page_uuid": "page-2", "page_name": "Power"}],
        original_doc_uuid="page-1",
    )
    monkeypatch.setattr(client, "attach_session", lambda **kwargs: handle)
    monkeypatch.setattr(client, "restore_document", lambda *args: (_ for _ in ()).throw(EdaCliError("window closed")))

    with client.attached_session():
        pass

    assert logs.getvalue() == (
        "WARNING schguard.eda.client: Document page-1 could not be put back in front in window s1: window closed\n"
    )
    assert [name for name in ("SessionHandle", "EdaClientClass") if name] and EdaClientClass is EdaClient


def test_corrupted_chip_spec_cache_logs_warning_and_skips(tmp_path: Path, logs: io.StringIO) -> None:
    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{not valid json", encoding="utf-8")

    store = ChipKnowledgeStore()
    loaded = store.load_cache_dir(tmp_path)

    assert loaded == 0
    assert "WARNING schguard.core.knowledge:" in logs.getvalue()
    assert "broken.json" in logs.getvalue()
