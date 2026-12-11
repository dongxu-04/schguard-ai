"""Core schematic intermediate representation, knowledge pyramid, parser, and deterministic audit rules."""

from .context import (
    SchematicContextPack,
    build_schematic_context,
    discover_nearby_datasheets,
)
from .ir import (
    AuditReport,
    ComponentIR,
    EcoActionHint,
    Finding,
    NetIR,
    NetPinRef,
    PinConnection,
    SchematicIR,
    Severity,
)
from .knowledge import ChipKnowledgeStore, ChipSpecCard, SpecEvidence
from .parser import (
    build_ir_from_eprj3_offline,
    build_ir_from_netlist,
    load_esch2_overlays,
    parse_esch2_components,
)

__all__ = [
    "AuditReport",
    "ChipKnowledgeStore",
    "ChipSpecCard",
    "ComponentIR",
    "EcoActionHint",
    "Finding",
    "NetIR",
    "NetPinRef",
    "PinConnection",
    "SchematicContextPack",
    "SchematicIR",
    "Severity",
    "SpecEvidence",
    "build_ir_from_eprj3_offline",
    "build_ir_from_netlist",
    "build_schematic_context",
    "discover_nearby_datasheets",
    "load_esch2_overlays",
    "parse_esch2_components",
]
