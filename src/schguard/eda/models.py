"""Typed models for JLCEDA Pro / EasyEDA Pro CLI bridge."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field


class EdaCliError(RuntimeError):
    """Raised when an lceda-pro / easyeda-pro CLI invocation fails."""

    def __init__(self, message: str, code: str = "CLI_ERROR", details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


class EdaCliInfo(BaseModel):
    """Detected local EasyEDA Pro / JLCEDA Pro desktop CLI metadata."""

    ok: bool
    edition: Literal["mainland", "international", "unknown"] = "unknown"
    command: str = ""
    executable: str = ""
    version: str = ""
    version_tuple: tuple[int, int, int] = (0, 0, 0)
    min_version_satisfied: bool = False
    mode: str = "UNKNOWN"
    bridge_connected: bool = False
    warnings: list[str] = Field(default_factory=list)


class PageIdentity(BaseModel):
    """Identity of one schematic page inside an .eprj3 project."""

    schematic_uuid: str = ""
    schematic_name: str
    page_uuid: str = ""
    page_name: str


class ProjectIdentity(BaseModel):
    """Unique addressing triple required by SCH_Source* APIs."""

    project_id: str
    schematic_name: str
    page_name: str
    page_uuid: str = ""
    schematic_uuid: str = ""


class SessionHandle(BaseModel):
    """Active headless or visible CLI session bound to an open .eprj3 project."""

    session_id: str
    project_index: Path
    project_dir: Path
    headless: bool = True
    identity: ProjectIdentity
    pages: list[PageIdentity] = Field(default_factory=list)

    def resolve_page(self, page_name: str | None = None) -> tuple[str, str, str]:
        """Return (schematic_name, page_name, page_uuid) for the requested page or default."""
        if not page_name or page_name == self.identity.page_name:
            return self.identity.schematic_name, self.identity.page_name, self.identity.page_uuid
        for p in self.pages:
            if p.page_name == page_name or p.page_name.lower() == page_name.lower():
                return p.schematic_name, p.page_name, p.page_uuid
        return self.identity.schematic_name, page_name, self.identity.page_uuid


class DeviceRecord(BaseModel):
    """Normalized LCSC / EasyEDA library device metadata."""

    uuid: str = ""
    library_uuid: str = ""
    name: str = ""
    lcsc_id: str = ""
    manufacturer: str = ""
    mpn: str = ""
    footprint: str = ""
    jlc_part_class: str = "Unknown"
    value: str = ""
    tolerance: str = ""
    power: str = ""
    max_voltage: str = ""
    dielectric: str = ""
    datasheet_url: str = ""
    description: str = ""
    raw_properties: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_basic_part(self) -> bool:
        cls_lower = self.jlc_part_class.strip().lower()
        return cls_lower in {"basic part", "basic", "standard", "基础库"}


class PinGeometry(BaseModel):
    """Absolute pin coordinate and orientation returned by SCH_SourcePin.getGeometry."""

    pin_number: str = ""
    pin_name: str = ""
    x: float
    y: float
    side: str = ""
    length: float = 0.0
    direction: str = ""


class DrcViolation(BaseModel):
    """Single schematic DRC/ERC violation entry."""

    type: str = "warn"
    rule: str = ""
    message: str = ""
    primitives: list[dict[str, Any]] = Field(default_factory=list)

    def signature(self) -> tuple[str, str, str]:
        return (self.type.lower(), self.rule.strip(), self.message.strip())


class DrcReport(BaseModel):
    """Structured result from eda.sch_Drc.check(true, false, true)."""

    violations: list[DrcViolation] = Field(default_factory=list)

    @property
    def fatal_count(self) -> int:
        return sum(1 for v in self.violations if v.type.lower() == "fatalerror")

    @property
    def error_count(self) -> int:
        return sum(1 for v in self.violations if v.type.lower() in {"error", "fatalerror"})

    @property
    def warn_count(self) -> int:
        return sum(1 for v in self.violations if v.type.lower() == "warn")

    def error_violations(self) -> list[DrcViolation]:
        return [v for v in self.violations if v.type.lower() in {"error", "fatalerror"}]


class OverlapReport(BaseModel):
    """Result from eda.sch_Document.checkComponentOverlaps()."""

    page_uuid: str = ""
    checked_count: int = 0
    overlaps: list[dict[str, Any]] = Field(default_factory=list)
    unchecked_components: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def overlap_count(self) -> int:
        return len(self.overlaps)


class FormatValidationReport(BaseModel):
    """Result from `lceda-pro format validate --file <path>`."""

    ok: bool
    file_path: str
    record_count: int = 0
    error_count: int = 0
    warn_count: int = 0
    problems: list[dict[str, Any]] = Field(default_factory=list)
