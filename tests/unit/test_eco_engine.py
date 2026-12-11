"""Offline unit tests for BOM Basic Part matching, ECO plan compilation, netlist invariance, and reporters."""

from __future__ import annotations

from pathlib import Path

from schguard.core import ComponentIR, NetIR, NetPinRef, PinConnection, SchematicIR, build_ir_from_netlist
from schguard.core.rules import run_audit
from schguard.eco import (
    DEFAULT_TITLE_BLOCK,
    EcoExecutionReport,
    EcoOperationResult,
    GateCheckResult,
    SchematicLayoutPlanner,
    SlotAllocator,
    check_netlist_invariance,
    classify_net_flag,
    compile_eco_plan,
    is_candidate_non_degrading,
    lookup_curated_basic_lcsc,
    render_html_report,
    render_markdown_report,
    wire_vertical_decoupling_cap,
    wire_vertical_pull_resistor,
    wire_vertical_reset_rc_totem,
    write_eco_reports,
)
from schguard.eda import CanvasElement, DeviceRecord, PinGeometry, ProjectIdentity, SessionHandle


def test_curated_basic_part_lookup() -> None:
    assert lookup_curated_basic_lcsc(category="resistor", footprint="R0603", target_ohms=5100.0) == "C23186"
    assert lookup_curated_basic_lcsc(category="resistor", footprint="0603", target_ohms=10_000.0) == "C25804"
    assert lookup_curated_basic_lcsc(category="capacitor", footprint="C0603", target_farads=100e-9) == "C14663"
    assert lookup_curated_basic_lcsc(category="resistor", footprint="0402", target_ohms=4700.0) == "C25900"


def test_non_degrading_candidate_guard() -> None:
    good_basic = DeviceRecord(
        name="0603WAF1002T5E",
        jlc_part_class="Basic Part",
        footprint="0603",
        value="10kΩ",
        tolerance="±1%",
    )
    assert is_candidate_non_degrading(
        good_basic,
        category="resistor",
        footprint="0603",
        target_ohms=10_000.0,
        max_tolerance_pct=1.0,
    ) is True

    # Reject tolerance degradation (5% replacing 1%)
    worse_tol = good_basic.model_copy(update={"tolerance": "±5%"})
    assert is_candidate_non_degrading(
        worse_tol,
        category="resistor",
        footprint="0603",
        target_ohms=10_000.0,
        max_tolerance_pct=1.0,
    ) is False

    # Reject footprint mismatch (0402 replacing 0603)
    wrong_fp = good_basic.model_copy(update={"footprint": "0402"})
    assert is_candidate_non_degrading(
        wrong_fp,
        category="resistor",
        footprint="0603",
        target_ohms=10_000.0,
    ) is False

    # Reject Extended Part
    ext_part = good_basic.model_copy(update={"jlc_part_class": "Extended Part"})
    assert is_candidate_non_degrading(
        ext_part,
        category="resistor",
        footprint="0603",
        target_ohms=10_000.0,
    ) is False


def test_slot_allocator_avoids_existing_components_and_allocates_unique_designators() -> None:
    ir = SchematicIR(
        components=[
            ComponentIR(unique_id="g1", designator="R1", x=200.0, y=160.0),
            ComponentIR(unique_id="g2", designator="R901", x=340.0, y=160.0),
        ]
    )
    alloc = SlotAllocator(ir)
    x1, y1 = alloc.allocate_position()
    assert (x1, y1) != (200.0, 160.0)
    assert (x1, y1) != (340.0, 160.0)
    assert alloc.next_designator("R") == "R902"
    assert alloc.next_designator("C") == "C901"


def test_compile_eco_plan_prioritizes_electrical_fixes_and_skips_locked() -> None:
    nl = {
        "projectId": "p1",
        "components": {
            "j1": {
                "props": {"Unique ID": "j1", "Designator": "J1", "DeviceName": "TYPE-C-16P", "Supplier Part": "C2765186"},
                "pinInfoMap": {
                    "1": {"number": "1", "name": "CC1", "net": "CC1"},
                    "2": {"number": "2", "name": "CC2", "net": "CC2"},
                },
            },
            "r1": {
                "props": {
                    "Unique ID": "r1",
                    "Designator": "R1",
                    "Value": "10kΩ",
                    "Supplier Part": "C98220",
                    "JLCPCB Part Class": "Extended Part",
                    "Supplier Footprint": "0603",
                },
                "pinInfoMap": {},
            },
            "r2": {
                "props": {
                    "Unique ID": "r2",
                    "Designator": "R2",
                    "Value": "1kΩ",
                    "Supplier Part": "C22548",
                    "JLCPCB Part Class": "Extended Part",
                    "Supplier Footprint": "0603",
                },
                "pinInfoMap": {},
            },
        },
    }
    audit = run_audit(build_ir_from_netlist(nl), locked_components=["R1"])
    ops = compile_eco_plan(audit)
    assert all(o.target_designator != "R1" for o in ops)
    # Both CC1 and CC2 on the same connector J1 must produce two distinct pull-down ops
    cc_nets = {o.target_net for o in ops if o.action_type == "add_pull_resistor"}
    assert cc_nets == {"CC1", "CC2"}
    # Electrical add_pull_resistor operations must precede BOM replace_component
    action_types = [o.action_type for o in ops]
    assert action_types[0] == "add_pull_resistor"
    assert action_types[-1] == "replace_component"


def test_netlist_invariance_gate_catches_locked_and_broken_wiring() -> None:
    c_r1 = ComponentIR(
        unique_id="g1",
        designator="R1",
        lcsc_id="C98220",
        value="10kΩ",
        pins={"1": PinConnection(number="1", name="1", net="3V3"), "2": PinConnection(number="2", name="2", net="LED")},
    )
    ir0 = SchematicIR(
        components=[c_r1],
        nets={
            "3V3": NetIR.from_name("3V3", pins=[NetPinRef(designator="R1", unique_id="g1", pin_number="1")]),
            "LED": NetIR.from_name("LED", pins=[NetPinRef(designator="R1", unique_id="g1", pin_number="2")]),
        },
    )
    # Adding a brand-new resistor R901 on an unrelated net must pass invariance gate
    c_new = ComponentIR(
        unique_id="g2",
        designator="R901",
        lcsc_id="C23186",
        value="5.1kΩ",
        pins={"1": PinConnection(number="1", name="1", net="CC1"), "2": PinConnection(number="2", name="2", net="GND")},
    )
    ir_ok = SchematicIR(
        components=[c_r1, c_new],
        nets={
            **ir0.nets,
            "CC1": NetIR.from_name("CC1", pins=[NetPinRef(designator="R901", unique_id="g2", pin_number="1")]),
            "GND": NetIR.from_name("GND", pins=[NetPinRef(designator="R901", unique_id="g2", pin_number="2")]),
        },
    )
    ok, _ = check_netlist_invariance(ir0, ir_ok, locked_components={"R1"}, locked_nets={"LED"})
    assert ok is True

    # Mutating locked component R1's LCSC must fail invariance gate
    c_r1_mut = c_r1.model_copy(update={"lcsc_id": "C25804"})
    ir_bad = ir0.model_copy(update={"components": [c_r1_mut]})
    bad, reason = check_netlist_invariance(ir0, ir_bad, locked_components={"R1"}, locked_nets=set())
    assert bad is False
    assert "R1" in reason


def test_eco_report_markdown_and_html_output(tmp_path: Path) -> None:
    audit = run_audit(SchematicIR(project_name="demo"))
    rep = EcoExecutionReport(
        project_name="demo",
        project_dir=str(tmp_path),
        status="COMMITTED",
        baseline_digest="a" * 64,
        final_digest="b" * 64,
        operations=[
            EcoOperationResult(
                op_id="ECO-01",
                rule_id="R5_BOM_EXTENDED_TO_BASIC",
                action_type="replace_component",
                target="R1",
                status="APPLIED",
                detail="replaced C98220 -> C25804",
            )
        ],
        gates=[GateCheckResult(gate_id="G1_DRC", name="DRC", passed=True, detail="0 -> 0")],
        audit_before=audit,
        audit_after=audit,
        extended_parts_before=3,
        extended_parts_after=0,
        estimated_smt_fee_saved_cny=60,
    )
    md = render_markdown_report(rep)
    html_out = render_html_report(rep)
    assert "COMMITTED" in md and "¥60" in md
    assert "COMMITTED" in html_out and "G1_DRC" in html_out
    md_p, html_p, json_p = write_eco_reports(rep, tmp_path / "reports")
    assert md_p.is_file() and html_p.is_file() and json_p.is_file()


def test_layout_planner_classifies_net_flags_and_avoids_title_block_and_wires() -> None:
    assert classify_net_flag("3V3") == "Power"
    assert classify_net_flag("3V3_AUX") == "Power"
    assert classify_net_flag("VBUS") == "Power"
    assert classify_net_flag("GND") == "Ground"
    assert classify_net_flag("AGND") == "AnalogGround"
    assert classify_net_flag("USB_CC1") is None
    assert classify_net_flag("I2C_SCL") is None
    assert classify_net_flag("VBAT_SENSE") is None
    assert classify_net_flag("PWR_IND") is None
    assert classify_net_flag("PWR_GOOD") is None
    assert classify_net_flag("VREF_SENSE") is None
    assert classify_net_flag("LED_DRIVE") is None
    assert classify_net_flag("MCU_EN") is None

    ir = SchematicIR(
        components=[
            ComponentIR(unique_id="u1", designator="U1", x=650.0, y=540.0, bbox=(610.0, 500.0, 690.0, 580.0)),
        ]
    )
    existing_wire = CanvasElement(type="Wire", line=[[700.0, 540.0], [820.0, 540.0]])
    planner = SchematicLayoutPlanner(ir, canvas_elements_by_page={"P1": [existing_wire]})

    # Even if anchored near bottom-right title block, allocated block MUST stay strictly outside title block
    cols = planner.allocate_group_columns(count=2, anchor=(700.0, 120.0), prefer_side="right")
    assert len(cols) == 2
    for cx, cy in cols:
        assert cx % 10 == 0 and cy % 10 == 0
        # Must not overlap A4 Title Block [435..1170, 0..220]
        assert not (cx + 60 > DEFAULT_TITLE_BLOCK[0] and cy - 65 < DEFAULT_TITLE_BLOCK[3])
    # Horizontally aligned sibling pair
    assert cols[0][1] == cols[1][1]


def test_vertical_circuit_templates_use_native_net_flags_and_zero_rail_net_labels() -> None:
    class FakeClient:
        def __init__(self) -> None:
            self.wires: list[list[list[float]]] = []
            self.canvas_wires: list[list[list[float]]] = []
            self.flags: list[tuple[str, str, float, float, int]] = []
            self.labels: list[tuple[str, float, float]] = []

        def get_pin_geometry(self, handle, pid: str, page_name=None):
            if pid == "res_top":
                return [PinGeometry(pin_number="2", x=300.0, y=560.0, side="top"), PinGeometry(pin_number="1", x=300.0, y=520.0, side="bottom")]
            if pid == "cap_bot":
                return [PinGeometry(pin_number="2", x=300.0, y=480.0, side="top"), PinGeometry(pin_number="1", x=300.0, y=440.0, side="bottom")]
            return [PinGeometry(pin_number="2", x=200.0, y=520.0, side="top"), PinGeometry(pin_number="1", x=200.0, y=480.0, side="bottom")]

        def add_wire(self, handle, *, points, net=None, page_name=None):
            self.wires.append(points)
            return {"primitiveId": "w"}

        def add_canvas_wires(self, handle, *, segments, net=None, page_name=None):
            self.canvas_wires.extend(segments)
            return len(segments)

        def add_net_flag(self, handle, *, flag_type, net, x, y, rotation=0, mirror=False, page_name=None):
            self.flags.append((flag_type, net, x, y, rotation))
            return {"primitiveId": "f"}

        def add_net_label(self, handle, *, x, y, net, rotation=0, page_name=None):
            self.labels.append((net, x, y))
            return {"primitiveId": "l"}

    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="S1", page_name="P1"),
    )
    fc = FakeClient()

    # 1. Vertical decoupling cap -> Power flag on top, Ground flag on bottom, ZERO text NetLabels!
    wire_vertical_decoupling_cap(fc, handle, primitive_id="c1", rail_net="3V3", ground_net="GND")  # type: ignore[arg-type]
    assert ("Power", "3V3", 200.0, 530.0, 0) in fc.flags
    assert ("Ground", "GND", 200.0, 470.0, 0) in fc.flags
    assert fc.labels == []

    # 2. Vertical pull-down -> signal NetLabel on left top stub, Ground flag on bottom
    fc2 = FakeClient()
    wire_vertical_pull_resistor(fc2, handle, primitive_id="r1", signal_net="USB_CC1", rail_net="GND")  # type: ignore[arg-type]
    assert ("Ground", "GND", 200.0, 470.0, 0) in fc2.flags
    assert len(fc2.labels) == 1 and fc2.labels[0][0] == "USB_CC1"
    assert all(lbl[0] != "GND" for lbl in fc2.labels)

    # 3. Unified Reset RC totem-pole -> Power top, exact T-junction tap EN, Ground bottom
    fc3 = FakeClient()
    wire_vertical_reset_rc_totem(
        fc3,  # type: ignore[arg-type]
        handle,
        res_primitive_id="res_top",
        cap_primitive_id="cap_bot",
        signal_net="EN",
        rail_net="3V3",
        ground_net="GND",
    )
    assert ("Power", "3V3", 300.0, 570.0, 0) in fc3.flags
    assert ("Ground", "GND", 300.0, 430.0, 0) in fc3.flags
    assert [lbl[0] for lbl in fc3.labels] == ["EN"]
    # Verify native canvas T-junction connects R_bot <-> C_top with horizontal branch at midpoint (300, 500)
    assert [[300.0, 520.0], [300.0, 480.0]] in fc3.canvas_wires
    assert any(seg[0] == [300.0, 500.0] for seg in fc3.canvas_wires)

    # 4. Exact un-snapped pin coordinate preservation (half-grid IC pins must never lose contact)
    from schguard.eco.layout import attach_net_endpoint

    fc4 = FakeClient()
    attach_net_endpoint(fc4, handle, pin_x=382.5, pin_y=517.5, net_name="BUCK_FB", direction="left")  # type: ignore[arg-type]
    assert fc4.wires[0][0] == [382.5, 517.5]
    assert fc4.labels[0][0] == "BUCK_FB" and fc4.labels[0][2] == 517.5
