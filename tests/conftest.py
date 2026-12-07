"""Pytest configuration supporting optional `--run-eda` live integration tests."""

from __future__ import annotations

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-eda",
        action="store_true",
        default=False,
        help="Run live integration tests against local JLCEDA Pro / EasyEDA Pro desktop client",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-eda"):
        return
    skip_eda = pytest.mark.skip(reason="需要 --run-eda 参数以驱动本地嘉立创 EDA 客户端实测")
    for item in items:
        if "eda" in item.keywords:
            item.add_marker(skip_eda)
