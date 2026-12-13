"""Logging for SchGuard: one logger tree below `schguard`, with the level taken from SCHGUARD_LOG_LEVEL."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from typing import TextIO

LEVEL_ENV_VAR = "SCHGUARD_LOG_LEVEL"
ROOT_NAME = "schguard"
_FORMAT = "%(levelname)s %(name)s: %(message)s"


def get_logger(name: str) -> logging.Logger:
    """Return the logger called `schguard.<name>`, below the one that `setup` configures."""
    return logging.getLogger(name if name.startswith(ROOT_NAME) else f"{ROOT_NAME}.{name}")


def level_from_env(env: Mapping[str, str] | None = None) -> int | None:
    """The level named by SCHGUARD_LOG_LEVEL, or None when the variable is unset or names no level."""
    name = (os.environ if env is None else env).get(LEVEL_ENV_VAR, "").strip().upper()
    if not name:
        return None
    level = logging.getLevelName(name)
    return level if isinstance(level, int) else None


def setup(level: int | None = None, stream: TextIO | None = None) -> logging.Logger:
    """Make the package's log messages go to `stream` (standard error by default).

    The level is `level`; when it is None it is the one named by SCHGUARD_LOG_LEVEL
    (DEBUG, INFO, WARNING, ERROR or CRITICAL), and WARNING when that is unset or unusable.
    Calling this again only changes the level, so an application that hosts SchGuard can
    attach its own handlers to the `schguard` logger and keep them.
    """
    root = logging.getLogger(ROOT_NAME)
    named = level_from_env()
    root.setLevel(level if level is not None else (named if named is not None else logging.WARNING))
    if not root.handlers:
        handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
        handler.setFormatter(logging.Formatter(_FORMAT))
        root.addHandler(handler)
        root.propagate = False
    if level is None and named is None and os.environ.get(LEVEL_ENV_VAR, "").strip():
        get_logger("log").warning(
            "%s=%s names no level; DEBUG, INFO, WARNING, ERROR or CRITICAL are allowed. WARNING is used.",
            LEVEL_ENV_VAR,
            os.environ[LEVEL_ENV_VAR],
        )
    return root
