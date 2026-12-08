"""Core schematic intermediate representation, parser, and deterministic audit rules."""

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
from .parser import (
    build_ir_from_eprj3_offline,
    build_ir_from_netlist,
    load_esch2_overlays,
    parse_esch2_components,
)

__all__ = [
    "AuditReport",
    "ComponentIR",
    "EcoActionHint",
    "Finding",
    "NetIR",
    "NetPinRef",
    "PinConnection",
    "SchematicIR",
    "Severity",
    "build_ir_from_eprj3_offline",
    "build_ir_from_netlist",
    "load_esch2_overlays",
    "parse_esch2_components",
]
