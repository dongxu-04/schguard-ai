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
    board_name: str = ""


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
    source_path: Path | None = None
    project_name: str = ""
    headless: bool = True
    owned_by_cli: bool = True
    origin: Literal["user", "cli", "unknown"] = "cli"
    window_title: str = ""
    original_doc_uuid: str = ""
    identity: ProjectIdentity
    pages: list[PageIdentity] = Field(default_factory=list)
    all_boards: list[str] = Field(default_factory=list)
    all_schematics: list[str] = Field(default_factory=list)

    @property
    def other_schematics(self) -> list[str]:
        """Return schematic names in the project other than the currently active schematic."""
        cur = self.identity.schematic_name
        return [name for name in self.all_schematics if name and name != cur]

    @property
    def page_uuid_map(self) -> dict[str, str]:
        return {p.page_uuid: p.page_name for p in self.pages if p.page_uuid}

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
    """Absolute pin coordinate, orientation, and parent body BBox returned by SCH_SourcePin.getGeometry."""

    pin_number: str = ""
    pin_name: str = ""
    x: float
    y: float
    side: str = ""
    length: float = 0.0
    direction: str = ""
    body_bbox: tuple[float, float, float, float] | None = None


class CanvasElement(BaseModel):
    """Normalized schematic primitive returned by `eda.sch_Document.getElementsInRegion`."""

    primitive_id: str = ""
    type: str = ""
    designator: str = ""
    net: str = ""
    text: str = ""
    x: float | None = None
    y: float | None = None
    width: float | None = None
    height: float | None = None
    rotation: float = 0.0
    line: list[list[float]] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class DrcViolation(BaseModel):
    """Single schematic DRC/ERC violation entry."""

    type: str = "warn"
    rule: str = ""
    message: str = ""
    primitives: list[dict[str, Any]] = Field(default_factory=list)

    def signature(self) -> tuple[str, str, str]:
        return (self.type.lower(), self.rule.strip(), self.message.strip())


_NOISE_DRC_RULES = frozenset({
    "NETOBJECTONGRID",
    "OBJECTONGRID",
    "OFFGRID",
    "TEXTONGRID",
})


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

    def summary_by_rule(
        self,
        *,
        max_detail_per_rule: int = 25,
        page_uuid_to_name: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Group DRC violations by rule, preserving errors and high-signal warnings while collapsing grid noise."""
        page_map = page_uuid_to_name or {}
        counts_by_rule: dict[str, int] = {}
        collapsed_noise_rules: dict[str, int] = {}
        errors: list[dict[str, Any]] = []
        actionable_warnings: dict[str, list[dict[str, Any]]] = {}
        truncated_warnings: dict[str, int] = {}

        def _compact_violation(v: DrcViolation) -> dict[str, Any]:
            prims: list[dict[str, Any]] = []
            for p in v.primitives[:6]:
                if not isinstance(p, dict):
                    continue
                entry: dict[str, Any] = {}
                for k in ("name", "designator", "net", "pinName", "primitiveId"):
                    val = p.get(k)
                    if val is not None and str(val).strip():
                        entry[k] = str(val)
                sheet = str(p.get("sheet") or "").strip()
                if sheet:
                    entry["page"] = page_map.get(sheet, sheet)
                if entry:
                    prims.append(entry)
            item: dict[str, Any] = {
                "type": v.type,
                "rule": v.rule,
            }
            if v.message.strip():
                item["message"] = v.message.strip()
            if prims:
                item["primitives"] = prims
            return item

        for v in self.violations:
            rule = (v.rule or "UNKNOWN").strip() or "UNKNOWN"
            rule_upper = rule.upper()
            counts_by_rule[rule] = counts_by_rule.get(rule, 0) + 1

            v_type = v.type.lower()
            if v_type in {"error", "fatalerror"}:
                errors.append(_compact_violation(v))
            elif rule_upper in _NOISE_DRC_RULES:
                collapsed_noise_rules[rule] = collapsed_noise_rules.get(rule, 0) + 1
            else:
                bucket = actionable_warnings.setdefault(rule, [])
                if len(bucket) < max_detail_per_rule:
                    bucket.append(_compact_violation(v))
                else:
                    truncated_warnings[rule] = truncated_warnings.get(rule, 0) + 1

        summary: dict[str, Any] = {
            "total": len(self.violations),
            "fatal_count": self.fatal_count,
            "error_count": self.error_count,
            "warn_count": self.warn_count,
            "counts_by_rule": counts_by_rule,
            "errors": errors,
            "actionable_warnings": actionable_warnings,
        }
        if collapsed_noise_rules:
            summary["collapsed_noise_rules"] = collapsed_noise_rules
        if truncated_warnings:
            summary["truncated_warnings"] = truncated_warnings
        return summary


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
