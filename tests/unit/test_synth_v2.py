"""Offline tests for Synth v2 correctness: preflight solver, fail-closed bindings, full-pin Gate 3, motifs."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from schguard import cli
from schguard.core.ir import ComponentIR, PinConnection, SchematicIR
from schguard.core.knowledge import ChipSpecCard
from schguard.eco.bom_matcher import VERIFIED_BASIC_RESISTORS
from schguard.eco.layout import signal_stub_length
from schguard.eda import DeviceRecord, EdaCliError, PinGeometry, ProjectIdentity, SessionHandle
from schguard.synth import (
    BlockKind,
    BoardSynthesisReport,
    BoardSynthesisSpec,
    DesignatorAllocator,
    FunctionalBlockSpec,
    IntendedCircuitGraph,
    PassiveAttachmentSpec,
    PlacedComponentRecord,
    RoutingEnvelope,
    check_topology_isomorphism,
    compute_direct_wire_ratio,
    estimate_ic_side_reaches,
    find_label_component_collisions,
    find_netflag_collisions,
    render_schematic_preview_markdown,
    run_preflight,
    synthesize_board,
)
from schguard.synth.blocks import (
    SynthesisContext,
    _apply_explicit_bindings,
    _draw_zone_frame,
    _ExtraCell,
    _place_extra_cell,
    _place_extra_passives,
    _shift_component_right_for_left_margin,
    _snap_led_current_limit_ohms,
    _synth_header_io,
    _synth_ldo_regulator,
    _synth_usbc_power_in,
)
from schguard.synth.placer import AllocatedZone, ZoneShelfPacker, place_component_grid_aligned
from schguard.synth.resolver import CatalogResolver, _looks_like_capacitor
from schguard.synth.router import (
    pick_crystal_signal_pins,
    place_and_wire_cap_bank,
    place_and_wire_crystal_sandwich,
    place_and_wire_led_chain,
    place_and_wire_tactile_button,
    route_ic_pins_zero_crossing,
)

runner = CliRunner()

# ----------------------------------------------------------------------
# Fake EDA harness: records every primitive, serves deterministic pin geometry
# ----------------------------------------------------------------------

# name -> (pin_number, pin_name, dx, dy) at rotation 0, mirror off.
_FAKE_SYMBOLS: dict[str, list[tuple[str, str, float, float]]] = {
    "TEST_RES_H": [("1", "1", -40.0, 0.0), ("2", "2", 40.0, 0.0)],
    "TEST_CAP_H": [("1", "1", -40.0, 0.0), ("2", "2", 40.0, 0.0)],
    "TEST_IND_H": [("1", "1", -40.0, 0.0), ("2", "2", 40.0, 0.0)],
    "TEST_LED_A_LEFT": [("1", "A", -40.0, 0.0), ("2", "K", 40.0, 0.0)],
    "TEST_LED_A_RIGHT": [("1", "K", -40.0, 0.0), ("2", "A", 40.0, 0.0)],
    "TEST_BTN_4P": [
        ("1", "1", -40.0, 20.0),
        ("2", "2", -40.0, -20.0),
        ("3", "3", 40.0, 20.0),
        ("4", "4", 40.0, -20.0),
    ],
    "TEST_LDO_EN_WIDE": [
        ("1", "GND", -100.0, 20.0),
        ("2", "EN", -100.0, 10.0),
        ("3", "VIN", -100.0, -10.0),
        ("4", "VOUT", 120.0, 0.0),
    ],
    "TEST_XTAL_2P": [("1", "1", -40.0, 0.0), ("2", "2", 40.0, 0.0)],
    "TEST_XTAL_4P": [
        ("1", "1", -40.0, 0.0),
        ("2", "2", 0.0, -60.0),
        ("3", "3", 40.0, 0.0),
        ("4", "4", 0.0, 60.0),
    ],
    "TEST_HEADER_2P": [("1", "1", -30.0, 0.0), ("2", "2", 30.0, 0.0)],
    "TEST_LDO": [
        ("1", "GND", -45.0, 10.0),
        ("2", "VOUT", -45.0, 0.0),
        ("3", "VIN", -45.0, -10.0),
        ("4", "VOUT", 45.0, 0.0),
    ],
    "TEST_USBC": [
        ("A1B12", "GND", -35.0, 55.0, "left"),
        ("A4B9", "VBUS", -35.0, 45.0, "left"),
        ("A5", "CC1", -35.0, 25.0, "left"),
        ("B5", "CC2", -35.0, -35.0, "left"),
        ("B4A9", "VBUS", -35.0, -45.0, "left"),
        ("B1A12", "GND", -35.0, -55.0, "left"),
        ("13", "EH", 35.0, 55.0, "right"),
        ("14", "EH", 35.0, -55.0, "right"),
    ],
}


class FakeEda:
    """Minimal in-memory EdaClient double recording components, wires, flags and labels."""

    def __init__(self) -> None:
        self.components: dict[str, dict[str, Any]] = {}
        self.wires: list[list[list[float]]] = []
        self.flags: list[dict[str, Any]] = []
        self.labels: list[dict[str, Any]] = []
        self.zone_boxes: list[dict[str, Any]] = []
        self.zone_box_result: dict[str, Any] = {"rectOk": True, "textOk": True, "subtitleOk": True}
        self._next = 1

    def add_component(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
        pid = f"prim{self._next}"
        self._next += 1
        self.components[pid] = {
            "name": str(kwargs.get("name") or ""),
            "x": float(kwargs.get("x") or 0.0),
            "y": float(kwargs.get("y") or 0.0),
            "rotation": int(kwargs.get("rotation") or 0),
            "mirror": bool(kwargs.get("mirror") or False),
            "designator": str(kwargs.get("designator") or ""),
        }
        return {"primitiveId": pid, "designator": kwargs.get("designator")}

    def remove_component(self, handle: SessionHandle, *, primitive_id: str, page_name: str | None = None) -> None:
        self.components.pop(primitive_id, None)

    def get_pin_geometry(
        self, handle: SessionHandle, pid: str, page_name: str | None = None
    ) -> list[PinGeometry]:
        comp = self.components[pid]
        template = _FAKE_SYMBOLS.get(comp["name"], [])
        rad = math.radians(float(comp["rotation"]))
        cos_r, sin_r = math.cos(rad), math.sin(rad)
        out: list[PinGeometry] = []
        for entry in template:
            number, name, dx, dy = entry[0], entry[1], entry[2], entry[3]
            side_override = entry[4] if len(entry) > 4 else ""
            if comp["mirror"]:
                dx = -dx
            rx = dx * cos_r - dy * sin_r
            ry = dx * sin_r + dy * cos_r
            if side_override:
                side = side_override
                if comp["mirror"]:
                    side = {"left": "right", "right": "left"}.get(side, side)
            elif abs(rx) >= abs(ry):
                side = "right" if rx >= 0 else "left"
            else:
                side = "top" if ry >= 0 else "bottom"
            out.append(
                PinGeometry(
                    pin_number=number,
                    pin_name=name,
                    x=comp["x"] + rx,
                    y=comp["y"] + ry,
                    side=side,
                )
            )
        return out

    def add_wire(
        self,
        handle: SessionHandle,
        *,
        points: list[list[float]],
        net: str | None = None,
        page_name: str | None = None,
    ) -> None:
        self.wires.append([[float(p[0]), float(p[1])] for p in points])

    def add_canvas_wires(
        self,
        handle: SessionHandle,
        *,
        segments: list[list[list[float]]],
        page_name: str | None = None,
    ) -> None:
        for seg in segments:
            self.wires.append([[float(p[0]), float(p[1])] for p in seg])

    def add_net_flag(
        self,
        handle: SessionHandle,
        *,
        flag_type: str,
        net: str,
        x: float,
        y: float,
        rotation: int = 0,
        mirror: bool = False,
        page_name: str | None = None,
    ) -> None:
        self.flags.append({"type": flag_type, "net": net, "x": float(x), "y": float(y)})

    def add_net_label(
        self,
        handle: SessionHandle,
        *,
        x: float,
        y: float,
        net: str,
        rotation: int = 0,
        page_name: str | None = None,
    ) -> None:
        self.labels.append({"net": net, "x": float(x), "y": float(y)})

    def add_zone_box(
        self,
        handle: SessionHandle,
        *,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        title: str,
        subtitle: str = "",
        page_name: str | None = None,
    ) -> dict[str, Any]:
        self.zone_boxes.append(
            {
                "x0": float(x0),
                "y0": float(y0),
                "x1": float(x1),
                "y1": float(y1),
                "title": title,
                "subtitle": subtitle,
                "page_name": page_name,
                **self.zone_box_result,
            }
        )
        return dict(self.zone_box_result)


def _handle() -> SessionHandle:
    return SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )


def _dev(name: str, lcsc: str = "") -> DeviceRecord:
    return DeviceRecord(uuid=name, library_uuid="lib", name=name, lcsc_id=lcsc or name, mpn=name)


class _FixedZonePacker:
    """Test packer returning a fixed pre-sized zone for wide-symbol layout assertions."""

    def __init__(self, rect: tuple[float, float, float, float]) -> None:
        self.rect = rect

    def allocate_zone(
        self,
        *,
        width: float,
        height: float,
        preferred_page: str | None = None,
        allow_auto_page: bool = True,
        create_page_fn: Any = None,
    ) -> AllocatedZone:
        del width, height, preferred_page, allow_auto_page, create_page_fn
        return AllocatedZone(page_name="P1", rect=self.rect)


def test_apply_explicit_bindings_fails_closed_on_unmatched_key() -> None:
    pins = [
        PinGeometry(pin_number="1", pin_name="VIN", x=0.0, y=0.0),
        PinGeometry(pin_number="2", pin_name="GND", x=0.0, y=-10.0),
        PinGeometry(pin_number="3", pin_name="EN/CHIP_PU", x=10.0, y=0.0),
    ]
    pin_to_net: dict[str, str] = {"1": "5V"}
    _apply_explicit_bindings(pins, {"GND": "GND", "CHIP_PU": "EN_NET"}, pin_to_net)
    assert pin_to_net == {"1": "5V", "2": "GND", "3": "EN_NET"}

    with pytest.raises(EdaCliError) as exc:
        _apply_explicit_bindings(pins, {"VINX": "5V"}, {})
    assert exc.value.code == "SYNTH_PIN_BINDING_UNMATCHED"
    assert "VIN" in str(exc.value)


def test_gate3_full_pin_audit_requires_expected_or_no_connect() -> None:
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(designator="U9", pins={"1": "VIN", "2": "GND", "3": "EN"})
    )
    graph.expect_pin(designator="U9", pin_number="1", pin_name="VIN", expected_net="5V")
    graph.expect_pin(designator="U9", pin_number="2", pin_name="GND", expected_net="GND")
    graph.expect_no_connect(designator="U9", pin_number="3", pin_name="EN")

    def _ir(en_net: str) -> SchematicIR:
        return SchematicIR(
            project_name="t",
            components=[
                ComponentIR(
                    unique_id="1",
                    designator="U9",
                    pins={
                        "1": PinConnection(number="1", net="5V"),
                        "2": PinConnection(number="2", net="GND"),
                        "3": PinConnection(number="3", net=en_net),
                    },
                )
            ],
        )

    ok, _miss, _mis, detail = check_topology_isomorphism(graph, _ir(""))
    assert ok is True
    assert "3" in detail or "100% 同构" in detail

    ok_stray, _m1, mis_stray, msg_stray = check_topology_isomorphism(graph, _ir("STRAY"))
    assert ok_stray is False
    assert mis_stray >= 1
    assert "误连" in msg_stray

    # Undeclared pin (neither binding nor no_connect) must fail even when it is floating.
    graph2 = IntendedCircuitGraph()
    graph2.register_component(
        PlacedComponentRecord(designator="U10", pins={"1": "VIN", "2": "GND"})
    )
    graph2.expect_pin(designator="U10", pin_number="1", pin_name="VIN", expected_net="5V")
    ir_undeclared = SchematicIR(
        project_name="t",
        components=[
            ComponentIR(
                unique_id="2",
                designator="U10",
                pins={
                    "1": PinConnection(number="1", net="5V"),
                    "2": PinConnection(number="2", net=""),
                },
            )
        ],
    )
    ok_u, miss_u, _mis_u, msg_u = check_topology_isomorphism(graph2, ir_undeclared)
    assert ok_u is False
    assert miss_u >= 1
    assert "未声明悬空" in msg_u


def test_enforce_required_roles_allows_optional_unbound_pins() -> None:
    from schguard.synth.blocks import _enforce_required_roles

    pins = [
        PinGeometry(pin_number="1", pin_name="VBUS", x=0.0, y=0.0),
        PinGeometry(pin_number="2", pin_name="CC1", x=0.0, y=-10.0),
        PinGeometry(pin_number="3", pin_name="Dp1", x=10.0, y=0.0),
    ]
    # Power-only USB-C: D+/D- are optional and will be auto no-connected later.
    _enforce_required_roles(
        designator="J1",
        pins=pins,
        pin_to_net={"1": "VBUS", "2": "USB_CC1"},
        roles={"power_in": True, "cc1": True, "dp": False},
        block_id="usbc_in",
    )
    with pytest.raises(EdaCliError) as exc:
        _enforce_required_roles(
            designator="J1",
            pins=pins,
            pin_to_net={"1": "VBUS", "2": "USB_CC1"},
            roles={"power_in": True, "cc1": True, "dp": True},
            block_id="usbc_in",
        )
    assert exc.value.code == "SYNTH_REQUIRED_PIN_UNCONNECTED"


def test_preflight_routes_24v_buck_to_lmr33630_offline() -> None:
    spec = BoardSynthesisSpec(
        project_name="hv",
        power_rails={"24V": 24.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="buck",
                title="24V->3V3",
                kind=BlockKind.BUCK_REGULATOR,
                params={"vin_rail": "24V", "vout_rail": "3V3", "vout_v": 3.3, "load_current_ma": 500},
            ),
            FunctionalBlockSpec(
                block_id="mcu",
                title="MCU",
                kind=BlockKind.MCU_CORE,
                params={"vdd_rail": "3V3"},
            ),
        ],
    )
    report = run_preflight(spec)
    assert report.feasible is True
    assert report.refusal_reasons == []
    normalized = report.normalized_spec
    assert normalized is not None
    buck = next(b for b in normalized.blocks if b.block_id == "buck")
    assert buck.primary_lcsc == "C2866787"
    assert buck.params.get("vref_v") == 1.0
    assert any("LMR33630" in note for note in report.auto_completions)


def test_preflight_refuses_buck_without_power_inductor() -> None:
    spec = BoardSynthesisSpec(
        project_name="no_inductor",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        blocks=[
            FunctionalBlockSpec(
                block_id="buck",
                title="SW shorted to VOUT",
                kind=BlockKind.BUCK_REGULATOR,
                params={
                    "vin_rail": "VBUS",
                    "vout_rail": "3V3",
                    "vout_v": 3.3,
                    "add_inductor": False,
                },
            )
        ],
    )
    report = run_preflight(spec)
    assert report.feasible is False
    reason = next(r for r in report.refusal_reasons if r.code == "SYNTH_BUCK_INDUCTOR_REQUIRED")
    assert len(reason.alternatives) <= 3


def test_preflight_keeps_explicit_stm32_swd_bindings() -> None:
    spec = BoardSynthesisSpec(
        project_name="stm32_swd",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        blocks=[
            FunctionalBlockSpec(
                block_id="mcu",
                title="STM32F103C8T6",
                kind=BlockKind.MCU_CORE,
                primary_lcsc="C8734",
                params={"vdd_rail": "3V3", "mcu_family": "STM32F103"},
                pin_bindings={"PA13": "SWDIO", "PA14": "SWCLK", "PA9": "UART_TX"},
            )
        ],
    )
    report = run_preflight(spec)
    assert report.feasible
    assert report.normalized_spec is not None
    mcu = next(b for b in report.normalized_spec.blocks if b.block_id == "mcu")
    # PA13/PA14 are the real SWD pins and must NOT be remapped to random safe GPIOs.
    assert mcu.pin_bindings["PA13"] == "SWDIO"
    assert mcu.pin_bindings["PA14"] == "SWCLK"
    assert mcu.pin_bindings["PA9"] == "UART_TX"


def test_preflight_refuses_unsafe_ldo_with_alternatives() -> None:
    spec = BoardSynthesisSpec(
        project_name="bad_ldo",
        power_rails={"24V": 24.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo",
                title="24V->3V3 LDO",
                kind=BlockKind.LDO_REGULATOR,
                params={"vin_rail": "24V", "vout_rail": "3V3", "vout_v": 3.3},
            )
        ],
    )
    report = run_preflight(spec)
    assert report.feasible is False
    codes = {r.code for r in report.refusal_reasons}
    assert "PART_OVERVOLTAGE" in codes
    reason = next(r for r in report.refusal_reasons if r.code == "PART_OVERVOLTAGE")
    assert len(reason.alternatives) >= 2
    assert any("buck" in alt for alt in reason.alternatives)

    warm = BoardSynthesisSpec(
        project_name="thermal",
        power_rails={"VBUS": 5.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo2",
                title="5V->3V3 800mA",
                kind=BlockKind.LDO_REGULATOR,
                params={"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3, "load_current_ma": 800},
            )
        ],
    )
    warm_report = run_preflight(warm)
    assert warm_report.feasible is False
    assert "LDO_THERMAL_RISK" in {r.code for r in warm_report.refusal_reasons}


def test_synthesize_board_refused_never_touches_eda(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import schguard.synth.compiler as compiler_mod

    def _forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("REFUSED preflight must never construct EdaClient")

    monkeypatch.setattr(compiler_mod, "EdaClient", _forbidden)
    spec = BoardSynthesisSpec(
        project_name="refused",
        power_rails={"24V": 24.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo",
                title="bad",
                kind=BlockKind.LDO_REGULATOR,
                params={"vin_rail": "24V", "vout_rail": "3V3", "vout_v": 3.3},
            )
        ],
    )
    report = synthesize_board(spec, output_dir=tmp_path / "board")
    assert isinstance(report, BoardSynthesisReport)
    assert report.status == "REFUSED"
    assert report.project_dir == ""
    assert report.preflight_refusal_reasons
    assert not (tmp_path / "board").exists()


def test_preview_markdown_lists_nets_and_no_connect() -> None:
    spec = BoardSynthesisSpec(
        project_name="preview_board",
        power_rails={"3V3": 3.3},
        blocks=[
            FunctionalBlockSpec(block_id="mcu", title="MCU", kind=BlockKind.MCU_CORE)
        ],
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="U1",
            lcsc_id="C1",
            category="ic",
            page_name="P1",
            display_value="AMS1117-3.3",
        )
    )
    graph.expect_pin(designator="U1", pin_number="1", pin_name="VDD", expected_net="3V3")
    graph.expect_no_connect(designator="U1", pin_number="2", pin_name="IO0")
    md = render_schematic_preview_markdown(spec=spec, graph=graph, status="COMMITTED")
    assert "preview_board" in md
    assert "**3V3**" in md
    assert "U1.2(IO0)" in md
    assert "| `U1` | ic | AMS1117-3.3 |" in md
    assert "Intent" in md or "网络连接" in md


def test_dynamic_zone_frame_shrinks_to_content_but_stays_inside_zone() -> None:
    fake = FakeEda()
    spec = BoardSynthesisSpec(
        project_name="frames",
        blocks=[FunctionalBlockSpec(block_id="mcu", title="MCU", kind=BlockKind.MCU_CORE)],
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(designator="U1", page_name="P1", bbox=(200.0, 200.0, 400.0, 300.0))
    )
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=None,  # type: ignore[arg-type]
        packer=None,  # type: ignore[arg-type]
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    zone = AllocatedZone(page_name="P1", rect=(100.0, 100.0, 700.0, 500.0))
    _draw_zone_frame(ctx, zone, "MCU")
    assert len(fake.zone_boxes) == 1
    box = fake.zone_boxes[0]
    assert box["x0"] >= 100.0 and box["x1"] <= 700.0
    assert box["y0"] >= 100.0 and box["y1"] <= 500.0
    assert box["x0"] <= 200.0 and box["x1"] >= 400.0
    assert box["x1"] - box["x0"] < 600.0  # content-aware, not the whole zone
    assert box["textOk"] is True


class _ExtraPassiveResolver:
    """Stub catalog resolver returning deterministic fake symbols for extra passives."""

    def get_by_lcsc(self, lcsc_id: str) -> DeviceRecord:
        return _dev("TEST_CAP_H", lcsc_id)

    def resolve_capacitor(
        self, farads: float, *, rail_voltage_v: float = 5.0, footprint: str = "0603", preferred_lcsc: str = ""
    ) -> DeviceRecord:
        return _dev("TEST_CAP_H", preferred_lcsc or "C_CAP")

    def resolve_resistor(
        self, ohms: float, *, footprint: str = "0603", preferred_lcsc: str = ""
    ) -> DeviceRecord:
        return _dev("TEST_RES_H", preferred_lcsc or "C_RES")

    def resolve_crystal(
        self, *, frequency_hz: float = 12e6, footprint: str = "3225", preferred_lcsc: str = ""
    ) -> DeviceRecord:
        return _dev("TEST_XTAL_4P", preferred_lcsc or "C_XTAL")

    def resolve_crystal_load_cap(self, farads: float = 22e-12, *, footprint: str = "0603") -> DeviceRecord:
        return _dev("TEST_CAP_H", "C_XTAL_CAP")

    def resolve_led(
        self, *, forward_v: float = 2.0, color: str = "red", footprint: str = "0603", preferred_lcsc: str = ""
    ) -> DeviceRecord:
        return _dev("TEST_LED_A_LEFT", preferred_lcsc or "C_LED")


def test_route_merges_same_side_power_rail_into_single_trunk_and_zero_crossing() -> None:
    fake = FakeEda()
    pins = [
        PinGeometry(pin_number="1", pin_name="VBAT", x=200.0, y=500.0, side="left"),
        PinGeometry(pin_number="2", pin_name="PA0", x=200.0, y=480.0, side="left"),
        PinGeometry(pin_number="3", pin_name="PA1", x=200.0, y=460.0, side="left"),
        PinGeometry(pin_number="4", pin_name="PA2", x=200.0, y=440.0, side="left"),
        PinGeometry(pin_number="5", pin_name="VDDA", x=200.0, y=420.0, side="left"),
        PinGeometry(pin_number="6", pin_name="VDD_1", x=200.0, y=400.0, side="left"),
    ]
    pin_to_net = {
        "1": "3V3",
        "2": "SIG1",
        "3": "SIG2",
        "4": "SIG3",
        "5": "3V3",
        "6": "3V3",
    }
    graph = IntendedCircuitGraph()
    rec = PlacedComponentRecord(
        designator="U2",
        page_name="P1",
        x=280.0,
        y=450.0,
        bbox=(185.0, 385.0, 215.0, 515.0),
    )
    graph.register_component(rec)
    env = route_ic_pins_zero_crossing(
        fake,  # type: ignore[arg-type]
        _handle(),
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=graph,
        page_name="P1",
    )
    assert isinstance(env, RoutingEnvelope)
    # All three 3V3 pins collapse into ONE outer Power flag/trunk (old router emitted 3).
    flags_3v3 = [f for f in fake.flags if f["net"] == "3V3"]
    assert len(flags_3v3) == 1
    # Left reach is compact (single outer lane beyond the inner signal stubs) and reported identically.
    assert env.left_reach == estimate_ic_side_reaches(pins, pin_to_net, rec.x, rec.y)["left"]
    assert env.left_reach <= 125.0

    # No orthogonal wire crossing: a vertical segment must never pass strictly through a horizontal span.
    horizontal: list[tuple[float, float, float]] = []
    vertical: list[tuple[float, float, float]] = []
    for pts in fake.wires:
        for p0, p1 in zip(pts, pts[1:], strict=False):
            if abs(p0[1] - p1[1]) < 1e-6 and abs(p0[0] - p1[0]) > 1e-6:
                horizontal.append((min(p0[0], p1[0]), max(p0[0], p1[0]), p0[1]))
            elif abs(p0[0] - p1[0]) < 1e-6 and abs(p0[1] - p1[1]) > 1e-6:
                vertical.append((p0[0], min(p0[1], p1[1]), max(p0[1], p1[1])))
    for vx, vy0, vy1 in vertical:
        for hx0, hx1, hy in horizontal:
            if vy0 < hy < vy1 and hx0 < vx < hx1:
                raise AssertionError(f"wire crossing at ({vx}, {hy})")
    # One vertical trunk only, reaching all three 3V3 pin ys.
    trunk_xs = {round(v[0], 3) for v in vertical}
    assert len(trunk_xs) == 1
    trunk_x = next(iter(trunk_xs))
    for pin_y in (500.0, 420.0, 400.0):
        assert any(
            abs(hx0 - trunk_x) < 1e-6 and abs(hx1 - 200.0) < 1e-6 and abs(hy - pin_y) < 1e-6
            for hx0, hx1, hy in horizontal
        )


def test_right_side_signal_labels_never_inside_component_bbox() -> None:
    from schguard.eda import CanvasElement

    fake = FakeEda()
    pins = [
        PinGeometry(pin_number="1", pin_name="SIG_A", x=400.0, y=300.0, side="right"),
        PinGeometry(pin_number="2", pin_name="LONG_SIGNAL_NAME", x=400.0, y=280.0, side="right"),
    ]
    pin_to_net = {"1": "SIG_A", "2": "LONG_SIGNAL_NAME"}
    graph = IntendedCircuitGraph()
    rec = PlacedComponentRecord(
        designator="U3",
        page_name="P1",
        x=320.0,
        y=290.0,
        bbox=(385.0, 265.0, 415.0, 315.0),
    )
    graph.register_component(rec)
    route_ic_pins_zero_crossing(
        fake,  # type: ignore[arg-type]
        _handle(),
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=graph,
        page_name="P1",
    )
    assert fake.labels
    for lbl in fake.labels:
        assert lbl["x"] >= 420.0  # pin.x + 20, strictly outside bbox pad_x = 15
    elements = {
        "P1": [
            CanvasElement(type="NetLabel", net=lbl["net"], x=lbl["x"], y=lbl["y"])
            for lbl in fake.labels
        ]
    }
    assert find_label_component_collisions(elements, graph) == []


def test_find_netflag_collisions_flags_close_and_coincident_flags() -> None:
    from schguard.eda import CanvasElement

    close = {
        "P1": [
            CanvasElement(type="NetFlag", net="VBUS", x=100.0, y=100.0),
            CanvasElement(type="NetFlag", net="VBUS", x=110.0, y=110.0),
        ]
    }
    hits = find_netflag_collisions(close)
    assert len(hits) == 1
    assert "VBUS" in hits[0]

    coincident = {
        "P1": [
            CanvasElement(type="NetFlag", net="3V3", x=200.0, y=200.0),
            CanvasElement(type="NetFlag", net="3V3", x=200.0, y=200.0),
        ]
    }
    assert len(find_netflag_collisions(coincident)) == 1

    far_apart = {
        "P1": [
            CanvasElement(type="NetFlag", net="VBUS", x=100.0, y=100.0),
            CanvasElement(type="NetFlag", net="GND", x=100.0, y=160.0),
            CanvasElement(type="NetFlag", net="3V3", x=200.0, y=100.0),
        ]
    }
    assert find_netflag_collisions(far_apart) == []


def test_led_indicator_snaps_computed_resistor_to_basic_part_and_passes_footprint() -> None:
    snapped = _snap_led_current_limit_ohms(650.0, "0603")
    assert snapped == 680.0
    assert snapped in {float(v) for v, _cid in VERIFIED_BASIC_RESISTORS["0603"]}

    class _LedResolver:
        def __init__(self) -> None:
            self.resistor_ohms: list[float] = []
            self.led_kwargs: dict[str, Any] = {}

        def resolve_resistor(
            self, ohms: float, *, footprint: str = "0603", preferred_lcsc: str = ""
        ) -> DeviceRecord:
            self.resistor_ohms.append(float(ohms))
            return _dev("TEST_RES_H", preferred_lcsc or "C23228")

        def resolve_led(
            self,
            *,
            forward_v: float = 2.0,
            color: str = "red",
            footprint: str = "0603",
            preferred_lcsc: str = "",
        ) -> DeviceRecord:
            self.led_kwargs = {
                "forward_v": forward_v,
                "color": color,
                "footprint": footprint,
                "preferred_lcsc": preferred_lcsc,
            }
            return _dev("TEST_LED_A_LEFT", preferred_lcsc or "C_LED_GREEN")

        def get_by_lcsc(self, lcsc_id: str) -> DeviceRecord:
            return _dev("TEST_LED_A_LEFT", lcsc_id)

    fake = FakeEda()
    resolver = _LedResolver()
    spec = BoardSynthesisSpec(
        project_name="led_snap",
        power_rails={"3V3": 3.3, "GND": 0.0},
        blocks=[FunctionalBlockSpec(block_id="mcu", title="MCU", kind=BlockKind.MCU_CORE)],
    )
    graph = IntendedCircuitGraph()
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=resolver,  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P1"),
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    zone = AllocatedZone(page_name="P1", rect=(0.0, 0.0, 800.0, 600.0))
    cell = _ExtraCell(
        item=PassiveAttachmentSpec(
            kind="led_indicator",
            net_a="3V3",
            net_b="GND",
            led_color="green",
            current_ma=2.0,
            footprint="0603",
        ),
        kind="led_indicator",
        width=300.0,
        height=120.0,
    )
    _place_extra_cell(
        ctx,
        cell,
        zone=zone,
        cell_x=100.0,
        row_top=500.0,
        block_id="mcu",
        page_name="P1",
    )
    assert resolver.resistor_ohms == [680.0]
    assert resolver.led_kwargs["color"] == "green"
    assert resolver.led_kwargs["footprint"] == "0603"

    # Explicit user-specified ohms must be respected verbatim (no snapping).
    resolver_explicit = _LedResolver()
    ctx_explicit = SynthesisContext(
        eda=FakeEda(),  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=resolver_explicit,  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P1"),
        des_alloc=DesignatorAllocator(),
        graph=IntendedCircuitGraph(),
    )
    explicit_cell = _ExtraCell(
        item=PassiveAttachmentSpec(
            kind="led_indicator",
            net_a="3V3",
            net_b="GND",
            led_color="green",
            ohms=1234.0,
            footprint="0603",
        ),
        kind="led_indicator",
        width=300.0,
        height=120.0,
    )
    _place_extra_cell(
        ctx_explicit,
        explicit_cell,
        zone=zone,
        cell_x=100.0,
        row_top=500.0,
        block_id="mcu",
        page_name="P1",
    )
    assert resolver_explicit.resistor_ohms == [1234.0]


def test_extra_passives_wrap_inside_zone_and_frame_encloses_block() -> None:
    fake = FakeEda()
    spec = BoardSynthesisSpec(
        project_name="wrap_extras",
        power_rails={"3V3": 3.3, "VBUS": 5.0},
        blocks=[FunctionalBlockSpec(block_id="mcu_core", title="MCU", kind=BlockKind.MCU_CORE)],
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="U2",
            block_id="mcu_core",
            page_name="P2",
            bbox=(145.0, 425.0, 345.0, 705.0),
        )
    )
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=_ExtraPassiveResolver(),  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P2"),
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    zone = AllocatedZone(page_name="P2", rect=(60.0, 240.0, 1120.0, 940.0))
    extras = [
        PassiveAttachmentSpec(kind="crystal", net_a="OSC_IN", net_b="OSC_OUT", frequency_hz=8e6, farads=22e-12),
        PassiveAttachmentSpec(kind="decoupling_cap", net_a="3V3", net_b="GND"),
        PassiveAttachmentSpec(kind="decoupling_cap", net_a="3V3", net_b="GND"),
        PassiveAttachmentSpec(kind="pull_down", net_a="BOOT1", net_b="GND"),
        PassiveAttachmentSpec(kind="led_indicator", net_a="3V3", net_b="GND"),
    ]
    _place_extra_passives(
        ctx,
        extras,
        zone=zone,
        start_x=640.0,
        center_y=590.0,
        block_id="mcu_core",
    )
    assert len(graph.components) > 1
    for comp in graph.components:
        assert comp.bbox is not None
        b = comp.bbox
        assert b[0] >= zone.rect[0] and b[2] <= zone.rect[2], (comp.designator, b, zone.rect)
        assert b[1] >= zone.rect[1] and b[3] <= zone.rect[3], (comp.designator, b, zone.rect)
    # Extras must wrap onto multiple rows instead of overhanging the zone's right edge.
    xs = sorted({round(c.x, 1) for c in graph.components[1:]})
    ys = sorted({round(c.y, 1) for c in graph.components[1:]})
    assert len(xs) >= 2 and len(ys) >= 2

    _draw_zone_frame(ctx, zone, "MCU 主控核心", block_id="mcu_core", subtitle="MCU")
    box = fake.zone_boxes[-1]
    assert box["title"] == "MCU 主控核心"
    assert box["subtitle"] == "MCU"
    assert box["page_name"] == "P2"
    assert box["rectOk"] is True and box["textOk"] is True
    for comp in graph.components:
        assert comp.bbox is not None
        b = comp.bbox
        assert box["x0"] <= b[0] and box["x1"] >= b[2], (comp.designator, b, box)
        assert box["y0"] <= b[1] and box["y1"] >= b[3], (comp.designator, b, box)


def test_extra_passives_fail_closed_with_zone_overflow_when_too_small() -> None:
    fake = FakeEda()
    spec = BoardSynthesisSpec(
        project_name="overcrowd",
        power_rails={"3V3": 3.3},
        blocks=[FunctionalBlockSpec(block_id="mcu_core", title="MCU", kind=BlockKind.MCU_CORE)],
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="U2", block_id="mcu_core", page_name="P1", bbox=(100.0, 100.0, 140.0, 140.0)
        )
    )
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=_ExtraPassiveResolver(),  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P1"),
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    tiny = AllocatedZone(page_name="P1", rect=(60.0, 60.0, 260.0, 200.0))
    extras = [
        PassiveAttachmentSpec(kind="crystal", net_a="OSC_IN", net_b="OSC_OUT", frequency_hz=8e6),
        PassiveAttachmentSpec(kind="led_indicator", net_a="3V3", net_b="GND"),
    ]
    with pytest.raises(EdaCliError) as exc:
        _place_extra_passives(ctx, extras, zone=tiny, start_x=180.0, center_y=130.0, block_id="mcu_core")
    assert exc.value.code == "SYNTH_BLOCK_ZONE_OVERFLOW"


def test_zone_frame_fails_closed_when_text_or_rect_not_created() -> None:
    fake = FakeEda()
    fake.zone_box_result = {"rectOk": True, "textOk": False, "subtitleOk": False}
    spec = BoardSynthesisSpec(
        project_name="frame_fail",
        blocks=[FunctionalBlockSpec(block_id="mcu", title="MCU", kind=BlockKind.MCU_CORE)],
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="U1", block_id="mcu", page_name="P1", bbox=(200.0, 200.0, 400.0, 300.0)
        )
    )
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=None,  # type: ignore[arg-type]
        packer=None,  # type: ignore[arg-type]
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    zone = AllocatedZone(page_name="P1", rect=(100.0, 100.0, 700.0, 500.0))
    with pytest.raises(EdaCliError) as exc:
        _draw_zone_frame(ctx, zone, "MCU 主控核心", block_id="mcu")
    assert exc.value.code == "SYNTH_ZONE_FRAME_FAILED"


def test_zone_content_outside_zone_fails_closed() -> None:
    fake = FakeEda()
    spec = BoardSynthesisSpec(
        project_name="outside_zone",
        blocks=[FunctionalBlockSpec(block_id="mcu", title="MCU", kind=BlockKind.MCU_CORE)],
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="U1", block_id="mcu", page_name="P1", bbox=(900.0, 200.0, 1000.0, 300.0)
        )
    )
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=None,  # type: ignore[arg-type]
        packer=None,  # type: ignore[arg-type]
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    zone = AllocatedZone(page_name="P1", rect=(100.0, 100.0, 700.0, 500.0))
    with pytest.raises(EdaCliError) as exc:
        _draw_zone_frame(ctx, zone, "MCU 主控核心", block_id="mcu")
    assert exc.value.code == "SYNTH_BLOCK_ZONE_OVERFLOW"
    assert fake.zone_boxes == []


def test_block_display_title_defaults_to_chinese_and_honors_title_zh() -> None:
    mcu = FunctionalBlockSpec(block_id="mcu", title="[03] STM32 MCU", kind=BlockKind.MCU_CORE)
    assert mcu.title_zh == ""
    assert "MCU" in mcu.display_title
    assert any("\u4e00" <= ch <= "\u9fff" for ch in mcu.display_title)
    assert mcu.display_subtitle == "[03] STM32 MCU"

    for kind in BlockKind:
        blk = FunctionalBlockSpec(block_id=f"b_{kind.value}", title="English", kind=kind)
        assert blk.display_title
        assert any("\u4e00" <= ch <= "\u9fff" for ch in blk.display_title), kind

    custom = FunctionalBlockSpec(
        block_id="mcu2", title="MCU", kind=BlockKind.MCU_CORE, title_zh="STM32F103 最小系统"
    )
    assert custom.display_title == "STM32F103 最小系统"
    assert custom.display_subtitle == "MCU"

    same = FunctionalBlockSpec(
        block_id="mcu3", title="主控核心", kind=BlockKind.MCU_CORE, title_zh="主控核心"
    )
    assert same.display_subtitle == ""


def test_label_clearance_lint_flags_anchor_inside_component_bbox() -> None:
    from schguard.eda import CanvasElement

    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(designator="U1", page_name="P1", bbox=(100.0, 100.0, 300.0, 200.0))
    )
    elements = {
        "P1": [
            CanvasElement(type="NetLabel", net="I2C_SCL", x=200.0, y=150.0),
            CanvasElement(type="NetLabel", net="I2C_SDA", x=400.0, y=150.0),
        ]
    }
    hits = find_label_component_collisions(elements, graph)
    assert len(hits) == 1
    assert "I2C_SCL" in hits[0]


def test_header_io_refuses_signal_overflow_instead_of_silently_dropping() -> None:
    class _Resolver:
        def resolve_primary_device(self, block: FunctionalBlockSpec) -> DeviceRecord:
            return _dev("TEST_HEADER_2P")

    fake = FakeEda()
    spec = BoardSynthesisSpec(
        project_name="headers",
        blocks=[
            FunctionalBlockSpec(
                block_id="hdr",
                title="2-pin header",
                kind=BlockKind.HEADER_IO,
                params={"signals": ["3V3", "SWDIO", "SWCLK", "GND"]},
            )
        ],
    )
    graph = IntendedCircuitGraph()
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=_Resolver(),  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P1"),
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    with pytest.raises(EdaCliError) as exc:
        _synth_header_io(ctx, spec.blocks[0])
    assert exc.value.code == "SYNTH_HEADER_SIGNAL_OVERFLOW"


def test_capacitor_candidate_validation_rejects_relay() -> None:
    relay = DeviceRecord(
        uuid="relay",
        lcsc_id="C9900096297",
        name="G2RL-1-E-DC24V",
        mpn="G2RL-1-E-DC24V",
        description="24V relay",
    )
    cap = DeviceRecord(
        uuid="cap",
        lcsc_id="C1653",
        name="CL10C220JB8NNNC",
        description="容值:22pF;精度:±5%;额定电压:50V;温度系数:C0G;",
    )
    assert not _looks_like_capacitor(relay)
    assert _looks_like_capacitor(cap)


# ----------------------------------------------------------------------
# Router motif geometry with the fake EDA
# ----------------------------------------------------------------------


def test_led_chain_left_anode_places_resistor_before_anode() -> None:
    fake = FakeEda()
    handle = _handle()
    graph = IntendedCircuitGraph()
    res_rec, led_rec = place_and_wire_led_chain(
        fake,  # type: ignore[arg-type]
        handle,
        resistor=_dev("TEST_RES_H"),
        resistor_designator="R20",
        led_device=_dev("TEST_LED_A_LEFT"),
        led_designator="D1",
        x=300.0,
        y=200.0,
        source_net="3V3",
        ground_net="GND",
        graph=graph,
        link_net="D1_A",
        block_id="led",
        page_name="P1",
    )
    assert res_rec.x < led_rec.x
    nets = {(b.designator, b.pin_number): b.expected_net for b in graph.bindings}
    assert nets[("R20", "2")] == "D1_A"
    assert nets[("D1", "1")] == "D1_A"
    assert nets[("R20", "1")] == "3V3"
    assert nets[("D1", "2")] == "GND"
    # The direct wire must physically join the resistor inner pin and the LED anode.
    assert fake.wires, "expected a direct pin-to-pin wire"
    assert any(lbl["net"] == "D1_A" for lbl in fake.labels)
    assert compute_direct_wire_ratio(graph) > 0.0


def test_led_chain_right_anode_flips_resistor_side_and_keeps_polarity() -> None:
    fake = FakeEda()
    graph = IntendedCircuitGraph()
    res_rec, led_rec = place_and_wire_led_chain(
        fake,  # type: ignore[arg-type]
        _handle(),
        resistor=_dev("TEST_RES_H"),
        resistor_designator="R21",
        led_device=_dev("TEST_LED_A_RIGHT"),
        led_designator="D2",
        x=300.0,
        y=200.0,
        source_net="3V3",
        ground_net="GND",
        graph=graph,
        link_net="D2_A",
        page_name="P1",
    )
    assert res_rec.x > led_rec.x
    nets = {(b.designator, b.pin_number): b.expected_net for b in graph.bindings}
    # LED pin 2 is the real anode on this symbol -> must join the series link, pin 1 K -> GND.
    assert nets[("D2", "2")] == "D2_A"
    assert nets[("D2", "1")] == "GND"
    assert nets[("R21", "1")] == "D2_A"
    assert nets[("R21", "2")] == "3V3"


def test_tactile_button_binds_same_pole_groups_to_identical_nets() -> None:
    fake = FakeEda()
    graph = IntendedCircuitGraph()
    rec = place_and_wire_tactile_button(
        fake,  # type: ignore[arg-type]
        _handle(),
        device=_dev("TEST_BTN_4P"),
        designator="SW1",
        x=300.0,
        y=200.0,
        net_a="BTN1",
        net_b="GND",
        graph=graph,
        block_id="btn",
        page_name="P1",
    )
    assert rec.pin_groups == [["1", "2"], ["3", "4"]]
    nets = {b.pin_number: b.expected_net for b in graph.bindings if b.designator == "SW1"}
    assert nets["1"] == nets["2"] == "BTN1"
    assert nets["3"] == nets["4"] == "GND"


def test_crystal_sandwich_binds_electrodes_and_grounds_shell() -> None:
    fake = FakeEda()
    graph = IntendedCircuitGraph()
    place_and_wire_crystal_sandwich(
        fake,  # type: ignore[arg-type]
        _handle(),
        crystal_device=_dev("TEST_XTAL_4P"),
        crystal_designator="Y1",
        x=300.0,
        y=200.0,
        net_a="OSC_IN",
        net_b="OSC_OUT",
        ground_net="GND",
        graph=graph,
        load_cap_device=_dev("TEST_CAP_H"),
        load_cap_designator_a="C30",
        load_cap_designator_b="C31",
        block_id="mcu",
        page_name="P1",
    )
    pins = [p for p in graph.components if p.designator == "Y1"][0].pins
    signal, shell = pick_crystal_signal_pins(
        [PinGeometry(pin_number=num, pin_name=name, x=0.0, y=0.0) for num, name in pins.items()]
    )
    assert {p.pin_number for p in signal} == {"1", "3"}
    assert {p.pin_number for p in shell} == {"2", "4"}
    nets = {b.pin_number: b.expected_net for b in graph.bindings if b.designator == "Y1"}
    assert nets["1"] == "OSC_IN"
    assert nets["3"] == "OSC_OUT"
    assert nets["2"] == nets["4"] == "GND"
    cap_nets = {(b.designator, b.pin_number): b.expected_net for b in graph.bindings}
    # rotation=90 on the fake horizontal cap puts pin 2 on top (rail) and pin 1 at the bottom (GND)
    assert cap_nets[("C30", "2")] == "OSC_IN"
    assert cap_nets[("C30", "1")] == "GND"
    assert cap_nets[("C31", "2")] == "OSC_OUT"
    assert cap_nets[("C31", "1")] == "GND"
    assert compute_direct_wire_ratio(graph) > 0.0
    assert ("Y1", "1") in graph.direct_wire_pins
    assert ("C30", "2") in graph.direct_wire_pins
    assert ("Y1", "3") in graph.direct_wire_pins
    assert ("C31", "2") in graph.direct_wire_pins
    # Any shell-GND wire must never cross the electrode-to-load-cap horizontal segments
    # (Y1 left/right electrodes are at y=200, load caps below at y=100).
    electrode_horizontals: list[tuple[float, float, float]] = []
    for pts in fake.wires:
        for p0, p1 in zip(pts, pts[1:], strict=False):
            if abs(p0[1] - 200.0) < 1e-6 and abs(p1[1] - 200.0) < 1e-6:
                electrode_horizontals.append((min(p0[0], p1[0]), max(p0[0], p1[0]), 200.0))
    assert len(electrode_horizontals) == 2
    shell_wires = [
        pts
        for pts in fake.wires
        if all(abs(p[1] - 200.0) > 1e-6 or not (220.0 <= p[0] <= 380.0) for p in pts)
    ]
    for pts in shell_wires:
        for p0, p1 in zip(pts, pts[1:], strict=False):
            if abs(p0[0] - p1[0]) < 1e-6:  # vertical
                vx = p0[0]
                vy0, vy1 = sorted((p0[1], p1[1]))
                for hx0, hx1, hy in electrode_horizontals:
                    assert not (vy0 <= hy <= vy1 and hx0 - 1e-6 <= vx <= hx1 + 1e-6)
            elif abs(p0[1] - p1[1]) < 1e-6:  # horizontal
                hy = p0[1]
                hx0, hx1 = sorted((p0[0], p1[0]))
                for ex0, ex1, ey in electrode_horizontals:
                    assert not (abs(hy - ey) < 1e-6 and max(hx0, ex0) <= min(hx1, ex1))


def test_ldo_direct_bus_has_single_vbus_flag_zero_overlap_and_marks_direct_wires() -> None:
    class _LdoResolver:
        def resolve_primary_device(self, block: FunctionalBlockSpec) -> DeviceRecord:
            return _dev("TEST_LDO", "C6186")

        def resolve_chip_spec(self, dev: DeviceRecord, **kwargs: Any) -> tuple[ChipSpecCard, None]:
            return (
                ChipSpecCard(lcsc_id="C6186", mpn="AMS1117-3.3", vin_max_v=15.0, dropout_v=1.1),
                None,
            )

        def resolve_capacitor(
            self, farads: float, *, rail_voltage_v: float = 5.0, footprint: str = "0603", preferred_lcsc: str = ""
        ) -> DeviceRecord:
            return _dev("TEST_CAP_H", preferred_lcsc or "C_CAP")

        def resolve_resistor(
            self, ohms: float, *, footprint: str = "0603", preferred_lcsc: str = ""
        ) -> DeviceRecord:
            return _dev("TEST_RES_H", preferred_lcsc or "C_RES")

        def get_by_lcsc(self, lcsc_id: str) -> DeviceRecord:
            return _dev("TEST_CAP_H", lcsc_id)

    fake = FakeEda()
    resolver = _LdoResolver()
    spec = BoardSynthesisSpec(
        project_name="ldo_direct",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo_3v3",
                title="5V -> 3.3V LDO",
                kind=BlockKind.LDO_REGULATOR,
                primary_lcsc="C6186",
                params={"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3},
            )
        ],
    )
    graph = IntendedCircuitGraph()
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=resolver,  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P1"),
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    _synth_ldo_regulator(ctx, spec.blocks[0])

    vbus_flags = [f for f in fake.flags if f["net"] == "VBUS"]
    assert len(vbus_flags) == 1
    from schguard.eda import CanvasElement

    flag_elements = {
        "P1": [
            CanvasElement(type="NetFlag", net=f["net"], x=f["x"], y=f["y"])
            for f in fake.flags
        ]
    }
    assert find_netflag_collisions(flag_elements) == []
    direct_pairs = {(d.upper(), p) for d, p in graph.direct_wire_pins}
    assert ("U1", "3") in direct_pairs  # VIN -> C_in.top
    assert ("U1", "4") in direct_pairs  # right VOUT -> output cap bank bus
    cap_designators = [c.designator for c in graph.components if c.category == "capacitor"]
    for des in cap_designators:
        assert (des.upper(), "2") in direct_pairs
    assert compute_direct_wire_ratio(graph) > 0.0


def test_usbc_places_cc_pulldowns_clear_of_j1_vbus_trunk() -> None:
    class _UsbcResolver:
        def resolve_primary_device(self, block: FunctionalBlockSpec) -> DeviceRecord:
            return _dev("TEST_USBC", "C2765186")

        def resolve_resistor(
            self, ohms: float, *, footprint: str = "0603", preferred_lcsc: str = ""
        ) -> DeviceRecord:
            return _dev("TEST_RES_H", preferred_lcsc or "C23186")

        def resolve_capacitor(
            self, farads: float, *, rail_voltage_v: float = 5.0, footprint: str = "0603", preferred_lcsc: str = ""
        ) -> DeviceRecord:
            return _dev("TEST_CAP_H", preferred_lcsc or "C19702")

        def get_by_lcsc(self, lcsc_id: str) -> DeviceRecord:
            return _dev("TEST_CAP_H", lcsc_id)

    fake = FakeEda()
    spec = BoardSynthesisSpec(
        project_name="usbc_direct",
        power_rails={"VBUS": 5.0},
        blocks=[
            FunctionalBlockSpec(
                block_id="usbc_in",
                title="USB-C",
                kind=BlockKind.USBC_POWER_IN,
                primary_lcsc="C2765186",
                params={"add_vbus_cap": True},
            )
        ],
    )
    graph = IntendedCircuitGraph()
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=_UsbcResolver(),  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P1"),
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    _synth_usbc_power_in(ctx, spec.blocks[0])
    r_cc1 = next(c for c in graph.components if c.role == "usbc_cc1_pulldown")
    vbus_flag_xs = [f["x"] for f in fake.flags if f["net"] == "VBUS"]
    assert len(vbus_flag_xs) >= 2  # J1 VBUS trunk + VBUS bulk cap flag
    j1_vbus_trunk_x = min(vbus_flag_xs)
    r1_stub_min_x = r_cc1.x - signal_stub_length("USB_CC1")
    assert r1_stub_min_x > j1_vbus_trunk_x + 10.0
    from schguard.eda import CanvasElement

    flag_elements = {
        "P1": [
            CanvasElement(type="NetFlag", net=f["net"], x=f["x"], y=f["y"])
            for f in fake.flags
        ]
    }
    assert find_netflag_collisions(flag_elements) == []


def test_ldo_wide_shifted_placements_keep_ox1_clear_of_ic_and_cin_inside_zone() -> None:
    class _WideLdoResolver:
        def resolve_primary_device(self, block: FunctionalBlockSpec) -> DeviceRecord:
            del block
            return _dev("TEST_LDO_EN_WIDE", "C_LDO_WIDE")

        def resolve_chip_spec(self, dev: DeviceRecord, **kwargs: Any) -> tuple[ChipSpecCard, None]:
            del dev, kwargs
            return (
                ChipSpecCard(lcsc_id="C_LDO_WIDE", mpn="WIDE-LDO", vin_max_v=15.0, dropout_v=0.3),
                None,
            )

        def resolve_capacitor(
            self,
            farads: float,
            *,
            rail_voltage_v: float = 5.0,
            footprint: str = "0603",
            preferred_lcsc: str = "",
        ) -> DeviceRecord:
            del farads, rail_voltage_v, footprint
            return _dev("TEST_CAP_H", preferred_lcsc or "C_CAP")

        def get_by_lcsc(self, lcsc_id: str) -> DeviceRecord:
            return _dev("TEST_CAP_H", lcsc_id)

    fake = FakeEda()
    spec = BoardSynthesisSpec(
        project_name="ldo_wide",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo_3v3",
                title="5V -> 3.3V LDO",
                kind=BlockKind.LDO_REGULATOR,
                primary_lcsc="C_LDO_WIDE",
                params={"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3},
            )
        ],
    )
    graph = IntendedCircuitGraph()
    zone_rect = (60.0, 400.0, 1000.0, 760.0)
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=_WideLdoResolver(),  # type: ignore[arg-type]
        packer=_FixedZonePacker(zone_rect),  # type: ignore[arg-type]
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    zone = _synth_ldo_regulator(ctx, spec.blocks[0])
    ic = next(c for c in graph.components if c.role == "ldo_regulator")
    cin = next(c for c in graph.components if c.role == "ldo_input_cap")
    out_caps = [
        c
        for c in graph.components
        if c.role in {"ldo_output_bulk_cap", "ldo_output_hf_cap"}
    ]
    assert len(out_caps) == 2
    # Wide symbol + EN pin forces a real right shift and leaves room for C_in + its VBUS flag.
    assert ic.x > 290.0
    assert cin.x - 20.0 >= zone.rect[0] + 10.0
    ic_bbox = ic.bbox
    assert ic_bbox is not None
    for cap in out_caps:
        assert cap.bbox is not None
        assert cap.bbox[0] > ic_bbox[2]
        assert cap.x >= ic.x + 110.0
    for gx0, gy0, gx1, gy1 in ctx.block_geometry_boxes[spec.blocks[0].block_id]:
        assert gx0 >= zone.rect[0] - 1.0 and gy0 >= zone.rect[1] - 1.0
        assert gx1 <= zone.rect[2] + 1.0 and gy1 <= zone.rect[3] + 1.0


def test_cap_bank_unaligned_direct_left_pin_routes_and_registers_binding() -> None:
    fake = FakeEda()
    graph = IntendedCircuitGraph()
    direct = PinGeometry(pin_number="4", pin_name="VOUT", x=300.0, y=205.0, side="right")
    recs = place_and_wire_cap_bank(
        fake,  # type: ignore[arg-type]
        _handle(),
        devices=[_dev("TEST_CAP_H", "C1"), _dev("TEST_CAP_H", "C2")],
        designators=["C1", "C2"],
        x=400.0,
        y=200.0,
        rail_net="3V3",
        ground_net="GND",
        graph=graph,
        direct_left_pin=direct,
        direct_left_designator="U1",
        block_id="ldo",
        page_name="P1",
    )
    assert len(recs) == 2
    bindings = {(b.designator.upper(), b.pin_number): b.expected_net for b in graph.bindings}
    assert bindings[("U1", "4")] == "3V3"
    assert ("U1", "4") in {(d.upper(), p) for d, p in graph.direct_wire_pins}

    horiz: list[tuple[float, float, float]] = []
    vert: list[tuple[float, float, float]] = []
    for pts in fake.wires:
        for p0, p1 in zip(pts, pts[1:], strict=False):
            if abs(p0[1] - p1[1]) < 1e-6 and abs(p0[0] - p1[0]) > 1e-6:
                horiz.append((min(p0[0], p1[0]), max(p0[0], p1[0]), p0[1]))
            elif abs(p0[0] - p1[0]) < 1e-6 and abs(p0[1] - p1[1]) > 1e-6:
                vert.append((p0[0], min(p0[1], p1[1]), max(p0[1], p1[1])))
    l_horiz = next(
        (
            h
            for h in horiz
            if abs(h[2] - 205.0) < 1e-6 and h[0] <= 300.0 + 1e-6 and h[1] > 300.5
        ),
        None,
    )
    assert l_horiz is not None
    bend_x = l_horiz[1]
    l_vert = next(
        (
            v
            for v in vert
            if abs(v[0] - bend_x) < 1e-6
            and v[1] <= 205.0 + 1e-6
            and v[2] >= 205.0 - 1e-6
            and v[2] - v[1] > 1.0
        ),
        None,
    )
    assert l_vert is not None
    bus_y = l_vert[2] if abs(l_vert[1] - 205.0) < 1e-6 else l_vert[1]
    assert any(
        abs(h[2] - bus_y) < 1e-6 and h[0] <= bend_x + 1e-6 and h[1] > bend_x
        for h in horiz
    )

    # When the bank is not to the right of the pin, fall back to a right-side power flag.
    fake_flag = FakeEda()
    graph_flag = IntendedCircuitGraph()
    direct_flag = PinGeometry(pin_number="4", pin_name="VOUT", x=300.0, y=205.0, side="right")
    place_and_wire_cap_bank(
        fake_flag,  # type: ignore[arg-type]
        _handle(),
        devices=[_dev("TEST_CAP_H", "C9")],
        designators=["C9"],
        x=100.0,
        y=200.0,
        rail_net="3V3",
        ground_net="GND",
        graph=graph_flag,
        direct_left_pin=direct_flag,
        direct_left_designator="U9",
        block_id="ldo",
        page_name="P1",
    )
    bindings_flag = {
        (b.designator.upper(), b.pin_number): b.expected_net for b in graph_flag.bindings
    }
    assert bindings_flag[("U9", "4")] == "3V3"
    assert ("U9", "4") not in {(d.upper(), p) for d, p in graph_flag.direct_wire_pins}
    assert any(
        f["net"] == "3V3" and f["x"] > 300.0 and f["y"] > 205.0 for f in fake_flag.flags
    )


def test_cap_bank_remove_failure_does_not_duplicate_capacitors() -> None:
    class _FailingRemoveEda(FakeEda):
        def __init__(self) -> None:
            super().__init__()
            self.add_calls = 0

        def add_component(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
            self.add_calls += 1
            return super().add_component(handle, **kwargs)

        def remove_component(
            self,
            handle: SessionHandle,
            *,
            primitive_id: str,
            page_name: str | None = None,
        ) -> None:
            del handle, primitive_id, page_name
            raise EdaCliError("remove failed", code="TEST_REMOVE_FAILED")

    fake = _FailingRemoveEda()
    graph = IntendedCircuitGraph()
    direct = PinGeometry(pin_number="4", pin_name="VOUT", x=300.0, y=205.0, side="right")
    with pytest.raises(EdaCliError) as exc:
        place_and_wire_cap_bank(
            fake,  # type: ignore[arg-type]
            _handle(),
            devices=[_dev("TEST_CAP_H", "C1")],
            designators=["C1"],
            x=400.0,
            y=200.0,
            rail_net="3V3",
            ground_net="GND",
            graph=graph,
            direct_left_pin=direct,
            direct_left_designator="U1",
            block_id="ldo",
            page_name="P1",
        )
    assert exc.value.code == "TEST_REMOVE_FAILED"
    assert fake.add_calls == 1
    assert len(fake.components) == 1


def test_outer_power_trunk_flag_rises_above_top_side_pin() -> None:
    fake = FakeEda()
    pins = [
        PinGeometry(pin_number="1", pin_name="SIG_TOP", x=340.0, y=360.0, side="right"),
        PinGeometry(pin_number="2", pin_name="GND", x=340.0, y=340.0, side="right"),
        PinGeometry(pin_number="3", pin_name="VBUS", x=340.0, y=320.0, side="right"),
    ]
    pin_to_net = {"1": "SIG_TOP", "2": "GND", "3": "VBUS"}
    graph = IntendedCircuitGraph()
    rec = PlacedComponentRecord(
        designator="U5",
        page_name="P1",
        x=300.0,
        y=340.0,
        bbox=(325.0, 310.0, 355.0, 370.0),
    )
    graph.register_component(rec)
    route_ic_pins_zero_crossing(
        fake,  # type: ignore[arg-type]
        _handle(),
        comp_record=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        graph=graph,
        page_name="P1",
    )
    vbus_flags = [f for f in fake.flags if f["net"] == "VBUS"]
    assert len(vbus_flags) == 1
    assert vbus_flags[0]["y"] > 360.0


def test_resolve_capacitor_fallback_fetches_full_record_before_strict_validation() -> None:
    class _CapFallbackEda:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        def get_device_by_lcsc(self, handle: SessionHandle, lcsc_id: str) -> DeviceRecord:
            del handle
            self.get_calls.append(lcsc_id)
            if lcsc_id == "C19702":
                return DeviceRecord(
                    uuid="basic_10u",
                    lcsc_id="C19702",
                    name="CL10A106KP8NNNC",
                    mpn="CL10A106KP8NNNC",
                    footprint="0603",
                    value="10uF",
                    description="容值:10uF;精度:±10%;额定电压:6.3V;温度系数:X5R;",
                    jlc_part_class="Basic Part",
                )
            if lcsc_id == "C9900020910":
                return DeviceRecord(
                    uuid="junk",
                    lcsc_id="C9900020910",
                    name="CAP-SMD 4*5 10uF ±10% 16V",
                    mpn="CAP-SMD 4*5 10uF ±10% 16V",
                    footprint="CAP-SMD 4*5 10uF ±10% 16V",
                )
            if lcsc_id == "C1234567":
                return DeviceRecord(
                    uuid="good",
                    lcsc_id="C1234567",
                    name="C1206X7R106K500NT",
                    mpn="C1206X7R106K500NT",
                    footprint="1206",
                    value="10uF",
                    description="容值:10uF;精度:±10%;额定电压:50V;温度系数:X7R;",
                )
            raise EdaCliError(f"unknown LCSC {lcsc_id}", code="LCSC_NOT_FOUND")

        def batch_search_devices(
            self, handle: SessionHandle, queries: list[dict[str, Any]]
        ) -> dict[str, list[DeviceRecord]]:
            del handle
            out: dict[str, list[DeviceRecord]] = {}
            for item in queries:
                wd = str(item.get("wd") or "")
                if wd == "10uF 18V 1206 X7R":
                    out[wd] = [
                        DeviceRecord(
                            uuid="summary_junk",
                            lcsc_id="C9900020910",
                            name="CAP-SMD 4*5 10uF ±10% 16V",
                            mpn="CAP-SMD 4*5 10uF ±10% 16V",
                        ),
                        DeviceRecord(
                            uuid="summary_good",
                            lcsc_id="C1234567",
                            name="C1206X7R106K500NT",
                            mpn="C1206X7R106K500NT",
                        ),
                    ]
                else:
                    out[wd] = []
            return out

    fake_eda = _CapFallbackEda()
    resolver = CatalogResolver(fake_eda, _handle())  # type: ignore[arg-type]
    picked = resolver.resolve_capacitor(10e-6, rail_voltage_v=12.0, footprint="0603")
    assert picked.lcsc_id == "C1234567"
    assert "C9900020910" in fake_eda.get_calls
    assert "C1234567" in fake_eda.get_calls
    assert fake_eda.get_calls.index("C9900020910") < fake_eda.get_calls.index("C1234567")
    assert any("降级" in note for note in resolver.notes)


def test_shift_component_without_remove_component_returns_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(FakeEda, "remove_component")
    fake = FakeEda()
    device = _dev("TEST_LDO_EN_WIDE", "C_LDO_WIDE")
    rec, pins = place_component_grid_aligned(
        fake,  # type: ignore[arg-type]
        _handle(),
        device=device,
        designator="U1",
        x=300.0,
        y=300.0,
        page_name="P1",
        role="ldo_regulator",
        block_id="ldo",
        category="ic",
    )
    graph = IntendedCircuitGraph()
    graph.register_component(rec)
    spec = BoardSynthesisSpec(
        project_name="shift_no_remove",
        power_rails={"VBUS": 5.0, "3V3": 3.3},
        blocks=[
            FunctionalBlockSpec(
                block_id="ldo",
                title="LDO",
                kind=BlockKind.LDO_REGULATOR,
            )
        ],
    )
    ctx = SynthesisContext(
        eda=fake,  # type: ignore[arg-type]
        handle=_handle(),
        spec=spec,
        resolver=None,  # type: ignore[arg-type]
        packer=ZoneShelfPacker(sheet_size="A4", initial_page="P1"),
        des_alloc=DesignatorAllocator(),
        graph=graph,
    )
    pin_to_net = {
        p.pin_number: (
            "VBUS" if p.pin_name in {"VIN", "EN"} else "GND" if p.pin_name == "GND" else "3V3"
        )
        for p in pins
    }
    before_count = len(fake.components)
    new_rec, new_pins = _shift_component_right_for_left_margin(
        ctx,
        device=device,
        designator="U1",
        rec=rec,
        pins=pins,
        pin_to_net=pin_to_net,
        x0=500.0,
        page_name="P1",
        role="ldo_regulator",
        category="ic",
    )
    assert new_rec is rec
    assert new_pins is pins
    assert len(fake.components) == before_count == 1


def test_crystal_sandwich_short_nets_join_junctions_and_clear_labels() -> None:
    fake = FakeEda()
    graph = IntendedCircuitGraph()
    place_and_wire_crystal_sandwich(
        fake,  # type: ignore[arg-type]
        _handle(),
        crystal_device=_dev("TEST_XTAL_4P"),
        crystal_designator="Y1",
        x=300.0,
        y=200.0,
        net_a="XI",
        net_b="XO",
        ground_net="GND",
        graph=graph,
        load_cap_device=_dev("TEST_CAP_H"),
        load_cap_designator_a="C30",
        load_cap_designator_b="C31",
        block_id="mcu",
        page_name="P1",
    )
    labels = {str(lbl["net"]): lbl for lbl in fake.labels}
    assert set(labels) == {"XI", "XO"}
    cap_a = next(c for c in graph.components if c.role == "crystal_load_cap_a")
    cap_b = next(c for c in graph.components if c.role == "crystal_load_cap_b")
    ca_x = float(cap_a.x)
    cb_x = float(cap_b.x)
    lx_a = float(labels["XI"]["x"])
    lx_b = float(labels["XO"]["x"])
    assert lx_a <= ca_x - 19.0
    assert lx_b >= cb_x + 19.0

    horiz: list[tuple[float, float, float]] = []
    vert: list[tuple[float, float, float]] = []
    for pts in fake.wires:
        for p0, p1 in zip(pts, pts[1:], strict=False):
            if abs(p0[1] - p1[1]) < 1e-6 and abs(p0[0] - p1[0]) > 1e-6:
                horiz.append((min(p0[0], p1[0]), max(p0[0], p1[0]), p0[1]))
            elif abs(p0[0] - p1[0]) < 1e-6 and abs(p0[1] - p1[1]) > 1e-6:
                vert.append((p0[0], min(p0[1], p1[1]), max(p0[1], p1[1])))
    for label_x, node_x in ((lx_a, ca_x), (lx_b, cb_x)):
        assert any(
            abs(hy - 200.0) < 1e-6
            and hx0 <= min(label_x, node_x) + 1e-6
            and hx1 >= max(label_x, node_x) - 1e-6
            for hx0, hx1, hy in horiz
        )
        assert any(
            abs(vx - node_x) < 1e-6 and vy0 <= 140.0 + 1e-6 and vy1 >= 200.0 - 1e-6
            for vx, vy0, vy1 in vert
        )


# ----------------------------------------------------------------------
# CLI offline modes (zero EDA construction)
# ----------------------------------------------------------------------


def test_cli_list_blocks_is_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("--list-blocks must not construct EdaClient")

    monkeypatch.setattr(cli, "EdaClient", _forbidden)
    res = runner.invoke(cli.app, ["synth", "--list-blocks"], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    assert "liion_charger" in res.output
    assert "C2866787" in res.output


def test_cli_preflight_only_is_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("--preflight-only must not construct EdaClient")

    monkeypatch.setattr(cli, "EdaClient", _forbidden)
    spec_file = tmp_path / "board.json"
    spec_file.write_text(
        """
        {
          "project_name": "pf_board",
          "power_rails": {"VBUS": 5.0},
          "blocks": [
            {"block_id": "usbc", "title": "USB-C", "kind": "usbc_power_in"},
            {"block_id": "ldo", "title": "3V3", "kind": "ldo_regulator",
             "params": {"vin_rail": "VBUS", "vout_rail": "3V3", "vout_v": 3.3}},
            {"block_id": "mcu", "title": "MCU", "kind": "mcu_core",
             "params": {"vdd_rail": "3V3"}}
          ]
        }
        """,
        encoding="utf-8",
    )
    res = runner.invoke(
        cli.app,
        ["synth", "--spec", str(spec_file), "--preflight-only", "--json"],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    assert '"feasible":true' in res.output.replace(" ", "")
