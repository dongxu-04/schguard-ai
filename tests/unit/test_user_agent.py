"""The User-Agent sent for datasheets names the installed version of this package."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

import pytest

import schguard
from schguard.core import datasheet_fetch
from schguard.core.datasheet_fetch import DEFAULT_HTTP_HEADERS, _user_agent

PROJECT_URL = "(+https://github.com/dongxuw40-alt/schguard-ai)"


def test_the_user_agent_names_the_installed_version() -> None:
    try:
        installed = version("schguard-ai")
    except PackageNotFoundError:
        installed = schguard.__version__

    assert DEFAULT_HTTP_HEADERS["User-Agent"] == f"SchGuard-AI/{installed} {PROJECT_URL}"


def test_without_an_installation_the_source_version_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_installed(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(datasheet_fetch, "installed_version", not_installed)

    assert _user_agent() == f"SchGuard-AI/{schguard.__version__} {PROJECT_URL}"
