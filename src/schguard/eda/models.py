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


class ActiveSessionInfo(BaseModel):
    """Running or historical editor session entry returned by `lceda-pro session list`."""

    session_id: str
    render_id: int | None = None
    status: str = "alive"
    headless: bool = False
    origin: Literal["user", "cli", "unknown"] = "unknown"
    path: str | None = None
    title: str = ""

    @property
    def is_alive(self) -> bool:
        return self.status.strip().lower() == "alive"

    @property
    def short_title(self) -> str:
        if self.title:
            return self.title.split("|")[0].strip()
        if self.path:
            return Path(self.path).stem
        return self.session_id[:8]


class SessionHandle(BaseModel):
    """Active headless, visible, or attached user-GUI session bound to an open schematic."""

    session_id: str
    project_index: Path | None = None
    project_dir: Path | None = None
    project_name: str = ""
    headless: bool = True
    owned_by_cli: bool = True
    origin: Literal["user", "cli", "unknown"] = "cli"
    window_title: str = ""
    identity: ProjectIdentity
    pages: list[PageIdentity] = Field(default_factory=list)

    @property
    def is_local_eprj3(self) -> bool:
        return (
            self.project_index is not None
            and self.project_dir is not None
            and self.project_index.suffix.lower() == ".eprj3"
            and self.project_index.is_file()
        )

    @property
    def display_name(self) -> str:
        if self.project_name:
            return self.project_name
        if self.project_dir is not None:
            return self.project_dir.name
        if self.window_title:
            return self.window_title.split("|")[0].strip()
        return self.identity.schematic_name or "Schematic"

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
