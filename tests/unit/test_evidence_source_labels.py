"""Evidence sources are named for readers, and the knowledge-card directory documents its format."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from schguard.core import ChipSpecCard, ComponentIR, SpecEvidence, build_ir_from_netlist
from schguard.core.knowledge import SOURCE_LABELS, ChipKnowledgeStore, describe_source
from schguard.core.rules import run_audit

README = Path(__file__).resolve().parents[2] / "knowledge" / "chips" / "README.md"

PINS = {"1": ("IN", "3V3"), "2": ("OUT", "3V3_AUX"), "3": ("GND", "GND")}


def _comp(uid: str, designator: str, *, name: str = "", pins: dict[str, tuple[str, str]] | None = None, extra: dict[str, str] | None = None) -> tuple[str, dict[str, Any]]:
    pin_map = {num: {"number": num, "name": pin, "net": net} for num, (pin, net) in (pins or {}).items()}
    props = {
        "Unique ID": uid,
        "Designator": designator,
        "DeviceName": name,
        "Value": "",
        "Supplier Part": "C25804",
        "JLCPCB Part Class": "Basic Part",
        "Supplier Footprint": "SOT-223",
        "Description": "",
        "Add into BOM": "yes",
    }
    props.update(extra or {})
    return uid, {"props": props, "pinInfoMap": pin_map}


def _ams1117(extra: dict[str, str] | None = None) -> dict[str, Any]:
    # The regulator is fed 3.3 V and asked to output 3.3 V, so both its dropout and its supply
    # range are checked.
    return {"projectId": "p", "components": dict([_comp("u1", "U1", name="AMS1117-3.3", pins=PINS, extra=extra)])}


def _finding(report: Any, rule_id: str, needle: str = "") -> Any:
    return next(f for f in report.findings if f.rule_id == rule_id and needle in f.title)


def test_builtin_tables_are_reported_as_builtin_material() -> None:
    assert describe_source("curated_verified") == "内置资料"
    assert describe_source("datasheet_pdf") == "数据手册 PDF"
    # A code that is not listed is shown as it is rather than hidden.
    assert describe_source("something_new") == "something_new"


def test_finding_text_names_the_source_instead_of_printing_its_code() -> None:
    # AMS1117 has no datasheet card and no dropout attribute here, so its dropout comes from the
    # built-in table.
    finding = _finding(run_audit(build_ir_from_netlist(_ams1117())), "R3_LDO_DROPOUT_INSUFFICIENT")
    assert "来源：内置资料" in finding.description
    assert "curated_verified" not in finding.description
    # The machine-readable evidence keeps the code.
    assert finding.evidence["source"] == "curated_verified"


def test_each_field_names_the_layer_that_supplied_it() -> None:
    # The schematic carries the LCSC supply range but no dropout. Dropout therefore comes from the
    # built-in table even though the first piece of evidence on the spec is the LCSC attribute.
    report = run_audit(build_ir_from_netlist(_ams1117({"Voltage - Supply": "4.75V~10V"})))

    undervoltage = _finding(report, "R3_IC_SUPPLY_OUT_OF_RANGE", "欠压")
    assert "下限 4.75V" in undervoltage.title
    assert "来源：LCSC 参数" in undervoltage.description

    dropout = _finding(report, "R3_LDO_DROPOUT_INSUFFICIENT")
    assert "来源：内置资料" in dropout.description
    assert "LCSC 参数" not in dropout.description
    assert dropout.evidence["source"] == "curated_verified"


def test_a_cached_card_supplies_every_field_and_is_named_as_the_source() -> None:
    card = ChipSpecCard(
        mpn="AMS1117-3.3",
        vref_v=1.25,
        vref_formula="Vout = Vref x (1 + R_top / R_bot)",
        vin_min_v=4.5,
        vin_max_v=9.0,
        dropout_v=0.4,
        output_voltage_v=3.3,
        io_5v_tolerant=False,
        reset_pin="NRST",
        reset_needs_external_pullup=False,
        boot_pins=["BOOT0"],
        special_pin_notes=["Needs a 10 uF capacitor on the output."],
        evidence=[
            SpecEvidence(
                source="datasheet_text",
                page=3,
                quote="Dropout voltage 0.4 V; input voltage 4.5 V to 9 V",
                field="dropout_v,vin_min_v,vin_max_v",
                verified=True,
                match="exact",
            )
        ],
    )
    store = ChipKnowledgeStore()
    store.register_card(card)

    # Every field of the card reaches the fused spec, including the ones whose value is False.
    spec = store.resolve_spec(ComponentIR(unique_id="u1", designator="U1", name="AMS1117-3.3", mpn="AMS1117-3.3"))
    for name in (
        "vref_v",
        "vref_formula",
        "vin_min_v",
        "vin_max_v",
        "dropout_v",
        "output_voltage_v",
        "io_5v_tolerant",
        "reset_pin",
        "reset_needs_external_pullup",
        "boot_pins",
        "special_pin_notes",
    ):
        assert getattr(spec, name) == getattr(card, name), name
    assert spec.source_for("dropout_v") == "datasheet_text"
    # A field that no evidence names is attributed to the card as a whole.
    assert spec.source_for("reset_pin") == "datasheet_text"
    # The record of where each value came from is not part of the stored card.
    assert "_field_sources" not in spec.model_dump()

    # The card replaces both the LCSC supply range and the built-in dropout, and the findings say so.
    report = run_audit(build_ir_from_netlist(_ams1117({"Voltage - Supply": "4.75V~10V"})), knowledge_store=store)
    undervoltage = _finding(report, "R3_IC_SUPPLY_OUT_OF_RANGE", "欠压")
    assert "下限 4.5V" in undervoltage.title
    assert "来源：数据手册文本" in undervoltage.description
    dropout = _finding(report, "R3_LDO_DROPOUT_INSUFFICIENT")
    assert dropout.evidence["min_dropout"] == 0.4
    assert dropout.evidence["source"] == "datasheet_text"
    assert "来源：数据手册文本" in dropout.description


def test_a_card_without_evidence_names_its_source_as_unknown() -> None:
    card = ChipSpecCard(mpn="AMS1117-3.3", dropout_v=0.4)
    assert card.source_for("dropout_v") == "unknown"


def test_knowledge_card_readme_lists_every_field_and_source_code() -> None:
    text = README.read_text(encoding="utf-8")
    for name in ChipSpecCard.model_fields:
        assert f"`{name}`" in text, name
    for name in ("source", "page", "quote", "field", "verified", "match"):
        assert f"`{name}`" in text, name
    for code in SOURCE_LABELS:
        assert f"`{code}`" in text, code
        assert SOURCE_LABELS[code] in text, code
