"""JLCEDA Pro / EasyEDA Pro CLI bridge package."""

from .client import EdaClient, parse_cli_json_envelope, resolve_project_index
from .detector import check_path_safety, detect_eda_cli, parse_version_tuple, resolve_eda_executable
from .models import (
    ActiveSessionInfo,
    CanvasElement,
    DeviceRecord,
    DrcReport,
    DrcViolation,
    EdaCliError,
    EdaCliInfo,
    FormatValidationReport,
    OverlapReport,
    PageIdentity,
    PinGeometry,
    ProjectIdentity,
    SessionHandle,
)

__all__ = [
    "ActiveSessionInfo",
    "CanvasElement",
    "DeviceRecord",
    "DrcReport",
    "DrcViolation",
    "EdaCliError",
    "EdaCliInfo",
    "EdaClient",
    "FormatValidationReport",
    "OverlapReport",
    "PageIdentity",
    "PinGeometry",
    "ProjectIdentity",
    "SessionHandle",
    "check_path_safety",
    "detect_eda_cli",
    "parse_cli_json_envelope",
    "parse_version_tuple",
    "resolve_eda_executable",
    "resolve_project_index",
]
