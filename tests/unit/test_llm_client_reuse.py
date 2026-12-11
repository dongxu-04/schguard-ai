"""One HTTP client per LlmClient, full-jitter backoff, Retry-After, and the Moonshot default model."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

from schguard.agent import LlmClient, ProviderError, build_provider_config, run_agent
from schguard.agent import providers as providers_module
from schguard.core import AuditReport

REPO_ROOT = Path(__file__).resolve().parents[2]
INTENT_JSON = '{"objective":"ok","locked_components":[],"locked_nets":[]}'
CFG = build_provider_config("deepseek", api_key="sk-test")


def _ok(_req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": INTENT_JSON}}]})


REAL_CLIENT = httpx.Client


def _scripted_waits(
    monkeypatch: pytest.MonkeyPatch, fractions: list[float]
) -> tuple[list[float], list[tuple[float, float]]]:
    """Replace the clock and random source the client uses.

    Each scripted fraction picks a point inside the (low, high) range the client asks for:
    0 is the low end, 1 the high end. Returns the waits that were slept and the ranges asked.
    """
    waits: list[float] = []
    ranges: list[tuple[float, float]] = []

    def uniform(low: float, high: float) -> float:
        fraction = fractions.pop(0) if fractions else 0.0
        ranges.append((low, high))
        return low + (high - low) * fraction

    monkeypatch.setattr(providers_module, "time", SimpleNamespace(sleep=waits.append, perf_counter=time.perf_counter))
    monkeypatch.setattr(providers_module, "random", SimpleNamespace(uniform=uniform))
    return waits, ranges


def _record_created_clients(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Client]:
    """Make every httpx.Client the client module opens use `handler` and list them."""
    created: list[httpx.Client] = []

    class RecordingClient(REAL_CLIENT):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(providers_module.httpx, "Client", RecordingClient)
    return created


def test_requests_of_one_client_share_one_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return _ok(req)

    created = _record_created_clients(monkeypatch, handler)

    llm = LlmClient(CFG)
    assert created == [], "a client must not be opened before the first request"
    for _ in range(3):
        llm.complete([{"role": "user", "content": "hi"}])
    assert len(requests) == 3
    assert len(created) == 1, "every request must go through the one client opened for the first"
    assert created[0].is_closed is False

    llm.close()
    assert created[0].is_closed is True
    llm.complete([{"role": "user", "content": "again"}])
    assert len(created) == 2, "a request after close() opens a fresh client"


def test_context_manager_closes_only_a_client_it_created() -> None:
    with httpx.Client(transport=httpx.MockTransport(_ok)) as borrowed:
        with LlmClient(CFG, http_client=borrowed) as llm:
            llm.complete([{"role": "user", "content": "hi"}])
        llm.close()
        assert borrowed.is_closed is False, "a client passed in belongs to whoever passed it"


def test_backoff_is_a_random_fraction_of_a_growing_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = iter([503, 500, 502, 200])

    def handler(req: httpx.Request) -> httpx.Response:
        status = next(replies)
        return _ok(req) if status == 200 else httpx.Response(status, text="busy")

    waits, ranges = _scripted_waits(monkeypatch, fractions=[1.0, 0.5, 0.25])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        LlmClient(CFG, http_client=http, retry_backoff_s=2.0).complete([{"role": "user", "content": "hi"}])

    assert ranges == [(0.0, 2.0), (0.0, 4.0), (0.0, 8.0)], "the cap doubles with each retry"
    assert waits == [2.0, 2.0, 2.0], "the wait is a random fraction of that cap"


def test_retry_after_is_followed_up_to_30_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = iter([(429, "5"), (503, "120"), (500, "soon"), (200, "")])

    def handler(req: httpx.Request) -> httpx.Response:
        status, retry_after = next(steps)
        if status == 200:
            return _ok(req)
        return httpx.Response(status, text="busy", headers={"Retry-After": retry_after})

    waits, ranges = _scripted_waits(monkeypatch, fractions=[0.25])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        LlmClient(CFG, http_client=http).complete([{"role": "user", "content": "hi"}])

    assert waits == [5.0, 30.0, 1.0], "the header is followed and capped; an unusable value falls back to jitter"
    assert ranges == [(0.0, 4.0)]


def test_a_retry_after_date_already_passed_means_retry_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = iter([503, 200])

    def handler(req: httpx.Request) -> httpx.Response:
        status = next(replies)
        if status == 200:
            return _ok(req)
        return httpx.Response(status, headers={"Retry-After": "Mon, 01 Jan 2001 00:00:00 GMT"})

    waits, _ = _scripted_waits(monkeypatch, fractions=[1.0])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        LlmClient(CFG, http_client=http).complete([{"role": "user", "content": "hi"}])
    assert waits == []


def test_network_errors_back_off_too_and_a_zero_backoff_never_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    def connect_error(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    waits, _ = _scripted_waits(monkeypatch, fractions=[1.0, 0.5, 1.0])
    with pytest.raises(ProviderError, match="网络请求失败"):
        with httpx.Client(transport=httpx.MockTransport(connect_error)) as http:
            LlmClient(CFG, http_client=http).complete([{"role": "user", "content": "hi"}])
    assert waits == [1.0, 1.0, 4.0], "three retries whose caps double each time, then the error is reported"

    calls: list[int] = []

    def rate_limited(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "9"}) if len(calls) == 1 else _ok(req)

    waits, _ = _scripted_waits(monkeypatch, fractions=[1.0])
    with httpx.Client(transport=httpx.MockTransport(rate_limited)) as http:
        LlmClient(CFG, http_client=http, retry_backoff_s=0.0).complete([{"role": "user", "content": "hi"}])
    assert waits == [] and len(calls) == 2, "a zero backoff turns all waiting off, Retry-After included"


def test_moonshot_defaults_to_the_model_that_was_measured() -> None:
    expected = "kimi-k2.6"
    assert build_provider_config("moonshot").model == expected
    example = yaml.safe_load((REPO_ROOT / "bench" / "providers.example.yaml").read_text(encoding="utf-8"))
    moonshot = next(p for p in example["providers"] if p["vendor"] == "moonshot")
    assert moonshot["model"] == expected


def _run(tmp_path: Path, **kwargs: Any) -> Any:
    return run_agent(
        tmp_path,
        "请体检这块板子",
        CFG,
        report_dir=tmp_path / "out",
        precomputed_audit=AuditReport(project_name="demo"),
        **kwargs,
    )


def test_an_agent_run_releases_the_client_it_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created = _record_created_clients(monkeypatch, _ok)
    _run(tmp_path)
    assert len(created) == 1 and created[0].is_closed is True

    created = _record_created_clients(monkeypatch, lambda _req: httpx.Response(401, text="denied"))
    with pytest.raises(ProviderError):
        _run(tmp_path)
    assert len(created) == 1 and created[0].is_closed is True, "a run that ends in an error releases it too"


def test_an_agent_run_leaves_a_client_it_was_given_open(tmp_path: Path) -> None:
    with httpx.Client(transport=httpx.MockTransport(_ok)) as borrowed:
        _run(tmp_path, llm_client=LlmClient(CFG, http_client=borrowed))
        assert borrowed.is_closed is False
