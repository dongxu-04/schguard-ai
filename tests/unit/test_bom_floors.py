"""A replacement whose limits cannot be established is refused rather than waved through."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from schguard.core import ComponentIR, PinConnection, SchematicIR, build_ir_from_netlist
from schguard.core.ir import NetIR
from schguard.eco import EcoOperation, derive_spec_floors, execute_eco_transaction, is_candidate_non_degrading
from schguard.eda import DeviceRecord, DrcReport, OverlapReport, ProjectIdentity, SessionHandle


def _two_pin(designator: str, value: str, nets: tuple[str, str], **props: str) -> tuple[ComponentIR, SchematicIR]:
    # The fields the parser fills from device attributes; anything else stays a raw attribute.
    footprint = props.pop("Supplier Footprint", "")
    fields = {name: props.pop(name) for name in ("tolerance", "power", "max_voltage") if name in props}
    comp = ComponentIR(
        unique_id=designator.lower(),
        designator=designator,
        name=value,
        value=value,
        footprint=footprint,
        pins={"1": PinConnection(number="1", net=nets[0]), "2": PinConnection(number="2", net=nets[1])},
        raw_props=props,
        **fields,
    )
    ir = SchematicIR(components=[comp], nets={net: NetIR.from_name(net) for net in nets if net})
    return comp, ir


def _basic_cap(voltage: str, value: str = "100nF", **overrides: str) -> DeviceRecord:
    fields: dict[str, str] = {
        "name": f"{value} {voltage}",
        "jlc_part_class": "Basic Part",
        "footprint": "0603",
        "value": value,
        "tolerance": "±10%",
        "max_voltage": voltage,
        "dielectric": "X7R",
    }
    fields.update(overrides)
    return DeviceRecord(**fields)


def _accepts(cand: DeviceRecord, floors, category: str, value_key: str, value: float) -> bool:
    return is_candidate_non_degrading(
        cand,
        category=category,
        footprint="0603",
        **{value_key: value},
        max_tolerance_pct=floors.max_tolerance_pct,
        min_voltage_v=floors.min_voltage_v,
        min_power_w=floors.min_power_w,
        min_dielectric_rank=floors.min_dielectric_rank,
    )


def test_decoupling_capacitor_on_a_12v_rail_needs_at_least_18v() -> None:
    comp, ir = _two_pin("C1", "100nF", ("12V", "GND"), **{"Supplier Footprint": "0603"})

    floors, problem = derive_spec_floors(comp, ir, {})

    assert problem == ""
    assert floors is not None
    # The original states nothing, so the limits come from the circuit and from the usual grades.
    assert floors.min_voltage_v == pytest.approx(18.0)
    assert floors.max_tolerance_pct == pytest.approx(10.0)
    assert floors.min_dielectric_rank == 2
    assert floors.describe() == "精度=原件未知，取默认值（10%）；耐压=电路推导（18V）；介质=原件未知，要求不低于（X5R）"

    assert _accepts(_basic_cap("16V"), floors, "capacitor", "target_farads", 100e-9) is False
    assert _accepts(_basic_cap("25V"), floors, "capacitor", "target_farads", 100e-9) is True
    # The dielectric floor still rules out a low-grade part of a sufficient voltage.
    assert _accepts(_basic_cap("25V", dielectric="Y5V"), floors, "capacitor", "target_farads", 100e-9) is False


def test_between_plus_and_minus_12v_the_voltage_floor_is_36v() -> None:
    comp, ir = _two_pin("C2", "10uF", ("-12V", "12V"))

    floors, _ = derive_spec_floors(comp, ir, {})

    assert floors is not None
    assert floors.min_voltage_v == pytest.approx(36.0)
    assert _accepts(_basic_cap("35V", "10uF"), floors, "capacitor", "target_farads", 10e-6) is False
    assert _accepts(_basic_cap("50V", "10uF"), floors, "capacitor", "target_farads", 10e-6) is True


@pytest.mark.parametrize("nets", [("12V", "SIG_NODE"), ("12V", ""), ("GND", "CHASSIS_GND"), ("AGND", "DGND")])
def test_capacitor_with_a_pin_on_a_net_of_unknown_voltage_is_left_alone(nets: tuple[str, str]) -> None:
    comp, ir = _two_pin("C3", "100nF", nets)

    floors, problem = derive_spec_floors(comp, ir, {})

    assert floors is None
    assert "耐压未知" in problem
    assert "已跳过替换" in problem


@pytest.mark.parametrize(
    ("footprint", "power"),
    [("0402", 1 / 16), ("0603", 1 / 10), ("0805", 1 / 8), ("1206", 1 / 4)],
)
def test_resistor_power_comes_from_the_footprint_when_the_original_is_unknown(footprint: str, power: float) -> None:
    comp, ir = _two_pin("R1", "10k", ("3V3", "GND"), **{"Supplier Footprint": footprint})

    floors, problem = derive_spec_floors(comp, ir, {})

    assert problem == ""
    assert floors is not None
    assert floors.min_power_w == pytest.approx(power)
    assert floors.max_tolerance_pct == pytest.approx(1.0)
    # A resistor has no dielectric or voltage limit to meet here.
    assert floors.min_dielectric_rank is None
    assert floors.min_voltage_v is None


def test_resistor_of_an_unknown_footprint_is_left_alone() -> None:
    comp, ir = _two_pin("R2", "10k", ("3V3", "GND"), **{"Supplier Footprint": "LGA-0201"})

    floors, problem = derive_spec_floors(comp, ir, {})

    assert floors is None
    assert "功率未知" in problem


def test_original_with_complete_parameters_is_judged_as_before() -> None:
    comp, ir = _two_pin(
        "R3",
        "10k",
        ("3V3", "GND"),
        **{"Supplier Footprint": "0805", "tolerance": "±0.1%", "power": "0.25W"},
    )

    floors, problem = derive_spec_floors(comp, ir, {})

    assert problem == ""
    assert floors is not None
    assert comp.tolerance_pct == pytest.approx(0.1)  # the part really does state its parameters
    assert floors.max_tolerance_pct == pytest.approx(comp.tolerance_pct)
    assert floors.min_power_w == pytest.approx(comp.power_rating_w)
    assert floors.min_voltage_v == comp.voltage_rating_v
    assert [origin[1] for origin in floors.origins] == ["原件参数", "原件参数"]
    # Judged as before: a 1 % part is still too loose to replace a 0.1 % part.
    candidate = DeviceRecord(name="10k 1%", jlc_part_class="Basic Part", footprint="0805", value="10kΩ", tolerance="±1%", power="0.25W")
    assert _accepts(candidate, floors, "resistor", "target_ohms", 10_000.0) is False


def test_operation_parameters_take_precedence_over_the_original_and_the_circuit() -> None:
    comp, ir = _two_pin("C4", "100nF", ("12V", "GND"))

    floors, _ = derive_spec_floors(comp, ir, {"min_voltage_v": 50, "min_dielectric_rank": 3})

    assert floors is not None
    assert floors.min_voltage_v == pytest.approx(50.0)
    assert floors.min_dielectric_rank == 3
    assert "耐压=操作参数（50V）" in floors.describe()
    assert "介质=操作参数（等级 3）" in floors.describe()


class _EdaWithoutExternalTools:
    """EdaClient stand-in for the executor: one open-and-shut session, nothing external runs."""

    def __init__(self, netlist: dict[str, Any]) -> None:
        self.netlist = netlist

    @contextmanager
    def session(self, project_path: Path, **kwargs: Any):
        yield SessionHandle(
            session_id="cli-headless-01",
            project_index=Path(project_path),
            project_dir=Path(project_path).parent,
            project_name=Path(project_path).parent.name,
            identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
        )

    def collect_baseline(self, handle: SessionHandle, **kwargs: Any):
        return self.netlist, DrcReport(), OverlapReport()

    def get_elements_in_region(self, handle: SessionHandle, **kwargs: Any) -> list[Any]:
        return []

    def format_validate(self, path: Path) -> Any:
        return type("Validation", (), {"ok": True, "error_count": 0, "record_count": 0})()


def test_executor_skips_a_replacement_whose_limits_cannot_be_derived(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from schguard.eco import executor as executor_module

    project = tmp_path / "case01"
    (project / "sch").mkdir(parents=True)
    (project / "case01.eprj3").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        executor_module,
        "load_esch2_overlays",
        lambda project_dir: [{"unique_id": "c1", "designator": "C1", "primitive_id": "prim-c1", "props": {}}],
    )
    netlist = {
        "projectId": "p1",
        "components": {
            "c1": {
                "props": {"Unique ID": "c1", "Designator": "C1", "DeviceName": "100nF", "Value": "100nF", "Supplier Footprint": "0603"},
                # One end on a signal node: the voltage across the capacitor cannot be known.
                "pinInfoMap": {"1": {"number": "1", "name": "1", "net": "12V"}, "2": {"number": "2", "name": "2", "net": "AMP_OUT"}},
            }
        },
    }

    report = execute_eco_transaction(
        project,
        operations=[
            EcoOperation(op_id="ECO-01", rule_id="R5_EXTENDED_PASSIVE", action_type="replace_component", target_designator="C1")
        ],
        export_screenshots=False,
        report_dir=tmp_path / "reports",
        client=_EdaWithoutExternalTools(netlist),  # type: ignore[arg-type]
    )

    assert report.status == "COMMITTED"
    assert [op.status for op in report.operations] == ["SKIPPED"]
    assert "耐压未知" in report.operations[0].detail
