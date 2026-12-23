"""Offline unit tests for SchGuard-AI closed-loop schematic synthesis engine."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from schguard import cli
from schguard.agent import LlmResponse, learn_chip_application_card
from schguard.core.ir import ComponentIR, NetIR, PinConnection, SchematicIR
from schguard.eco.layout import DEFAULT_SHEET_BOUNDS, DEFAULT_TITLE_BLOCK, rects_overlap
from schguard.eda import DeviceRecord, EdaCliError, PinGeometry, ProjectIdentity, SessionHandle
from schguard.synth import (
    BlockKind,
    BoardSynthesisSpec,
    DesignatorAllocator,
    FunctionalBlockSpec,
    IntendedCircuitGraph,
    PlacedComponentRecord,
    ZoneShelfPacker,
    are_pins_grid_aligned,
    check_topology_isomorphism,
    compute_pin_grid_shift,
    load_spec_file,
    place_component_grid_aligned,
    prepare_blank_project,
    score_search_candidate,
    solve_synthesis_divider,
)

runner = CliRunner()


def test_dsl_forbids_raw_coordinates_and_duplicate_blocks() -> None:
    with pytest.raises(ValidationError):
        FunctionalBlockSpec(
            block_id="b1",
            title="Bad Block",
            kind=BlockKind.USBC_POWER_IN,
            x=100,  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        BoardSynthesisSpec(project_name="empty", blocks=[])

    with pytest.raises(ValidationError):
        BoardSynthesisSpec(
            project_name="dup",
            blocks=[
                FunctionalBlockSpec(block_id="pwr", title="P1", kind=BlockKind.USBC_POWER_IN),
                FunctionalBlockSpec(block_id="PWR", title="P2", kind=BlockKind.LDO_REGULATOR),
            ],
        )


def test_load_spec_file_json_and_yaml(tmp_path: Path) -> None:
    payload = {
        "project_name": "esp32_sensor_node",
        "power_rails": {"VBUS": 5.0, "3V3": 3.3},
        "blocks": [
            {"block_id": "usbc", "title": "USB-C", "kind": "usbc_power_in"},
            {"block_id": "buck", "title": "3.3V Buck", "kind": "buck_regulator", "params": {"vout_v": 3.3}},
        ],
    }
    jf = tmp_path / "board.json"
    jf.write_text(json.dumps(payload), encoding="utf-8")
    spec = load_spec_file(jf)
    assert spec.project_name == "esp32_sensor_node"
    assert len(spec.blocks) == 2

    yf = tmp_path / "board.yaml"
    yf.write_text(
        "project_name: yaml_board\n"
        "blocks:\n"
        "  - block_id: i2c1\n"
        "    title: I2C EEPROM\n"
        "    kind: i2c_peripheral\n",
        encoding="utf-8",
    )
    spec_y = load_spec_file(yf)
    assert spec_y.project_name == "yaml_board"
    assert spec_y.blocks[0].kind == BlockKind.I2C_PERIPHERAL


def test_probe_and_snap_pin_grid_alignment_matches_lmr33630_half_grid() -> None:
    # Real-world LMR33630 (C2866787) pins when placed at (340, 520) land on half-grid (295, 535/525/515)
    offgrid_pins = [
        PinGeometry(pin_number="1", pin_name="PGND", x=295.0, y=535.0, side="left"),
        PinGeometry(pin_number="2", pin_name="VIN", x=295.0, y=525.0, side="left"),
        PinGeometry(pin_number="3", pin_name="EN", x=295.0, y=515.0, side="left"),
        PinGeometry(pin_number="8", pin_name="SW", x=385.0, y=535.0, side="right"),
        PinGeometry(pin_number="5", pin_name="FB", x=385.0, y=515.0, side="right"),
    ]
    assert are_pins_grid_aligned(offgrid_pins) is False
    dx, dy = compute_pin_grid_shift(offgrid_pins)
    assert (dx, dy) == (5.0, 5.0)

    class _FakeEda:
        def __init__(self) -> None:
            self.cx = 0.0
            self.cy = 0.0
            self.updates: list[tuple[float, float]] = []

        def add_component(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
            self.cx = float(kwargs["x"])
            self.cy = float(kwargs["y"])
            return {"primitiveId": "prim_u1", "designator": kwargs["designator"]}

        def update_component(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
            self.cx = float(kwargs["x"])
            self.cy = float(kwargs["y"])
            self.updates.append((self.cx, self.cy))
            return {"primitiveId": "prim_u1"}

        def get_pin_geometry(self, handle: SessionHandle, pid: str, **kwargs: Any) -> list[PinGeometry]:
            return [
                PinGeometry(pin_number="1", pin_name="PGND", x=self.cx - 45.0, y=self.cy + 15.0, side="left"),
                PinGeometry(pin_number="2", pin_name="VIN", x=self.cx - 45.0, y=self.cy + 5.0, side="left"),
                PinGeometry(pin_number="8", pin_name="SW", x=self.cx + 45.0, y=self.cy + 15.0, side="right"),
            ]

    fake = _FakeEda()
    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )
    dev = DeviceRecord(uuid="u", library_uuid="lib", name="LMR33630", lcsc_id="C2866787")
    rec, aligned_pins = place_component_grid_aligned(
        fake,  # type: ignore[arg-type]
        handle,
        device=dev,
        designator="U1",
        x=340.0,
        y=520.0,
    )
    assert fake.updates == [(345.0, 525.0)]
    assert (rec.x, rec.y) == (345.0, 525.0)
    assert (rec.grid_shift_dx, rec.grid_shift_dy) == (5.0, 5.0)
    assert rec.pins_aligned_to_grid is True
    assert rec.display_value == "LMR33630"
    assert are_pins_grid_aligned(aligned_pins) is True


def test_device_display_value_prefers_electrical_value_then_mpn_then_clean_name() -> None:
    from schguard.synth.placer import resolve_device_display_value

    assert (
        resolve_device_display_value(
            DeviceRecord(name="CC0603KRX7R9BB104", value="100nF", mpn="CC0603KRX7R9BB104")
        )
        == "100nF"
    )
    assert (
        resolve_device_display_value(
            DeviceRecord(name="CL10C220JB8NNNC", value="22pF", mpn="CL10C220JB8NNNC")
        )
        == "22pF"
    )
    assert (
        resolve_device_display_value(DeviceRecord(name="AMS1117-3.3_C6186", mpn="AMS1117-3.3"))
        == "AMS1117-3.3"
    )
    assert resolve_device_display_value(DeviceRecord(name="PART_C12345")) == "PART"
    assert resolve_device_display_value(DeviceRecord(name="X", value="={Value}", mpn="MPN1")) == "MPN1"

    verbose_crystal = DeviceRecord(
        name="8Mhz/20PF/10PPM/40R内阻/无源晶振3225",
        value="8Mhz/20PF/10PPM/40R内阻/无源晶振3225",
        mpn="8Mhz/20PF/10PPM/40R内阻/无源晶振3225",
    )
    assert resolve_device_display_value(verbose_crystal, category="crystal") == "8MHz"
    assert resolve_device_display_value(verbose_crystal) == "8MHz"
    assert (
        resolve_device_display_value(
            DeviceRecord(name="X", value="32.768kHz/12.5pF/20ppm/无源晶振3215"),
            category="crystal",
        )
        == "32.768kHz"
    )
    assert (
        resolve_device_display_value(DeviceRecord(name="X", value="12MHz/18pF/10ppm/3225"))
        == "12MHz"
    )


def test_resolve_led_green_never_short_circuits_to_red_basic_part() -> None:
    from schguard.synth.resolver import DEFAULT_LED_LCSC_BY_COLOR, CatalogResolver

    assert DEFAULT_LED_LCSC_BY_COLOR["red"] == "C2286"
    lcsc_calls: list[str] = []
    search_queries: list[str] = []

    class _LedEda:
        def get_device_by_lcsc(self, handle: SessionHandle, lcsc_id: str) -> DeviceRecord:
            lcsc_calls.append(lcsc_id)
            if lcsc_id in {"C2286", "C2290"}:
                return DeviceRecord(
                    uuid=lcsc_id,
                    name="KT-0603R" if lcsc_id == "C2286" else "KT-0603W",
                    lcsc_id=lcsc_id,
                    footprint="0603",
                    jlc_part_class="Basic Part",
                )
            raise EdaCliError(f"missing {lcsc_id}", code="DEVICE_NOT_FOUND")

        def batch_search_devices(
            self, handle: SessionHandle, queries: list[dict[str, Any]]
        ) -> dict[str, list[DeviceRecord]]:
            wd = str(queries[0]["wd"])
            search_queries.append(wd)
            return {
                wd: [
                    DeviceRecord(
                        uuid="green_led",
                        name="绿色LED0603",
                        lcsc_id="C9900005570",
                        footprint="0603",
                        description="发光颜色:绿色",
                        jlc_part_class="Extended Part",
                    )
                ]
            }

    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )
    resolver = CatalogResolver(_LedEda(), handle)  # type: ignore[arg-type]
    green = resolver.resolve_led(color="green", footprint="0603")
    assert green.lcsc_id != "C2286"
    assert "C2286" not in lcsc_calls
    assert search_queries and "绿色" in search_queries[0] and "0603" in search_queries[0]
    red = resolver.resolve_led(color="red", footprint="0603")
    assert red.lcsc_id == "C2286"


def test_blocks_source_contains_no_mojibake_question_mark_placeholders() -> None:
    source = Path("src/schguard/synth/blocks.py").read_text(encoding="utf-8")
    assert "??" not in source


def test_apply_synthesized_display_labels_batches_by_page_and_encodes_unicode() -> None:
    from schguard.synth.compiler import apply_synthesized_display_labels

    captured: dict[str, Any] = {}

    class _LabelEda:
        def apply_component_display_labels(
            self, handle: SessionHandle, entries_by_page: dict[str, list[dict[str, Any]]]
        ) -> list[dict[str, Any]]:
            captured.update(entries_by_page)
            out: list[dict[str, Any]] = []
            for entries in entries_by_page.values():
                for e in entries:
                    out.append({"primitiveId": e["primitiveId"], "designator": e["designator"], "ok": True})
            return out

    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="C8",
            primitive_id="pid_c8",
            page_name="P2",
            category="capacitor",
            display_value="22pF",
            bbox=(685.0, 480.0, 725.0, 540.0),
        )
    )
    graph.register_component(
        PlacedComponentRecord(
            designator="R6",
            primitive_id="pid_r6",
            page_name="P2",
            category="resistor",
            display_value="650Ω",
            bbox=(810.0, 365.0, 850.0, 395.0),
        )
    )
    graph.register_component(
        PlacedComponentRecord(
            designator="U1",
            primitive_id="pid_u1",
            page_name="P1",
            category="ic",
            display_value="AMS1117-3.3",
            bbox=(705.0, 595.0, 825.0, 665.0),
        )
    )
    notes: list[str] = []
    results = apply_synthesized_display_labels(
        _LabelEda(),  # type: ignore[arg-type]
        handle,
        graph,
        notes,
    )
    assert len(results) == 3
    assert set(captured) == {"P1", "P2"}
    c8_entry = next(e for e in captured["P2"] if e["designator"] == "C8")
    assert c8_entry["valueCodes"] == [ord("2"), ord("2"), ord("p"), ord("F")]
    assert c8_entry["compact"] is True
    assert c8_entry["fallbackX"] == 685.0 and c8_entry["fallbackY"] == 470.0
    r6_entry = next(e for e in captured["P2"] if e["designator"] == "R6")
    assert r6_entry["valueCodes"] == [ord("6"), ord("5"), ord("0"), ord("Ω")]
    u1_entry = captured["P1"][0]
    assert u1_entry["compact"] is False
    assert any("已统一显示 3 颗" in n for n in notes)


def test_apply_synthesized_display_labels_forces_led_and_crystal_positions() -> None:
    from schguard.synth.compiler import apply_synthesized_display_labels

    captured: dict[str, list[dict[str, Any]]] = {}

    class _LabelEda:
        def apply_component_display_labels(
            self, handle: SessionHandle, entries_by_page: dict[str, list[dict[str, Any]]]
        ) -> list[dict[str, Any]]:
            captured.update(entries_by_page)
            return [
                {"primitiveId": e["primitiveId"], "designator": e["designator"], "ok": True}
                for entries in entries_by_page.values()
                for e in entries
            ]

    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="D1",
            primitive_id="pid_d1",
            page_name="P1",
            category="led",
            display_value="绿色LED0603",
            bbox=(100.0, 200.0, 160.0, 260.0),
        )
    )
    graph.register_component(
        PlacedComponentRecord(
            designator="Y1",
            primitive_id="pid_y1",
            page_name="P1",
            category="crystal",
            display_value="8MHz",
            bbox=(300.0, 400.0, 360.0, 460.0),
        )
    )
    graph.register_component(
        PlacedComponentRecord(
            designator="R1",
            primitive_id="pid_r1",
            page_name="P1",
            category="resistor",
            display_value="10kΩ",
            bbox=(500.0, 600.0, 560.0, 630.0),
        )
    )
    results = apply_synthesized_display_labels(
        _LabelEda(),  # type: ignore[arg-type]
        handle,
        graph,
        [],
    )
    assert len(results) == 3
    entries = {str(e["designator"]): e for e in captured["P1"]}
    assert entries["D1"]["forcePosition"] is True
    assert entries["D1"]["fallbackX"] == 100.0
    assert entries["D1"]["fallbackY"] == 186.0
    assert entries["Y1"]["forcePosition"] is True
    assert entries["Y1"]["fallbackX"] == 300.0
    assert entries["Y1"]["fallbackY"] == 386.0
    assert entries["R1"]["forcePosition"] is False
    assert entries["R1"]["fallbackY"] == 590.0


def test_apply_synthesized_display_labels_records_failures_without_aborting() -> None:
    from schguard.synth.compiler import apply_synthesized_display_labels

    class _FailingLabelEda:
        def apply_component_display_labels(self, handle: SessionHandle, entries_by_page: Any) -> list[dict[str, Any]]:
            return [{"designator": "C5", "primitiveId": "p", "ok": False, "error": "NO_NAME_OR_VALUE_ATTR"}]

    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )
    graph = IntendedCircuitGraph()
    graph.register_component(
        PlacedComponentRecord(
            designator="C5",
            primitive_id="pid_c5",
            page_name="P1",
            category="capacitor",
            display_value="100nF",
        )
    )
    notes: list[str] = []
    apply_synthesized_display_labels(_FailingLabelEda(), handle, graph, notes)  # type: ignore[arg-type]
    assert any("显示失败 1 项" in n and "NO_NAME_OR_VALUE_ATTR" in n for n in notes)


def test_zone_shelf_packer_avoids_title_block_and_auto_paginates() -> None:
    created_pages: list[str] = []

    def _create_page(req: str) -> str:
        created_pages.append(req)
        return req

    packer = ZoneShelfPacker(sheet_size="A4", initial_page="P1")
    zones = [
        packer.allocate_zone(width=500, height=260, allow_auto_page=True, create_page_fn=_create_page),
        packer.allocate_zone(width=520, height=310, allow_auto_page=True, create_page_fn=_create_page),
        packer.allocate_zone(width=600, height=340, allow_auto_page=True, create_page_fn=_create_page),
        packer.allocate_zone(width=420, height=260, allow_auto_page=True, create_page_fn=_create_page),
    ]
    # All zones strictly within A4 bounds and disjoint from Title Block
    for z in zones:
        assert z.rect[0] >= DEFAULT_SHEET_BOUNDS[0]
        assert z.rect[1] >= DEFAULT_SHEET_BOUNDS[1]
        assert z.rect[2] <= DEFAULT_SHEET_BOUNDS[2]
        assert z.rect[3] <= DEFAULT_SHEET_BOUNDS[3]
        assert not rects_overlap(z.rect, DEFAULT_TITLE_BLOCK)

    # Same-page zones must never overlap
    for i in range(len(zones)):
        for j in range(i + 1, len(zones)):
            if zones[i].page_name == zones[j].page_name:
                assert not rects_overlap(zones[i].rect, zones[j].rect)

    # Overflow must trigger automatic pagination to P2
    assert "P2" in created_pages
    assert any(z.page_name == "P2" for z in zones)


def test_zone_shelf_packer_fails_closed_instead_of_clamping_overflow() -> None:
    packer = ZoneShelfPacker(sheet_size="A4", initial_page="P1")
    with pytest.raises(EdaCliError) as exc:
        packer.allocate_zone(width=2000.0, height=300.0, allow_auto_page=False)
    assert exc.value.code == "SYNTH_BLOCK_ZONE_OVERFLOW"

    # Width fits A4, but height cannot clear the lower-right title block; must not clamp.
    packer2 = ZoneShelfPacker(sheet_size="A4", initial_page="P1")
    with pytest.raises(EdaCliError) as exc2:
        packer2.allocate_zone(width=520.0, height=640.0, allow_auto_page=False)
    assert exc2.value.code == "SYNTH_BLOCK_ZONE_OVERFLOW"


def test_seed_sheet_pages_clones_a4_template_and_validates_size(tmp_path: Path) -> None:
    from schguard.synth.page_templates import (
        read_sheet_info,
        seed_sheet_pages,
        validate_page_sheet_sizes,
    )

    idx = prepare_blank_project(tmp_path / "paged_board", "PageTemplateTest")
    proj_dir = idx.parent
    seeded = seed_sheet_pages(proj_dir, sheet_size="A4", page_names=["P2", "P3"])
    assert set(seeded) == {"P2", "P3"}
    assert len(set(seeded.values())) == 2

    p2 = proj_dir / "sch" / "Schematic1" / "P2.esch2"
    assert p2.is_file()
    info2 = read_sheet_info(p2)
    assert info2["title"] == "Drawing-Symbol_A4"
    assert info2["size"].upper() == "A4"
    assert float(info2["width"]) == 1170.0
    assert float(info2["height"]) == 825.0

    index_data = json.loads(idx.read_text(encoding="utf-8"))
    by_title = {s["title"]: s for s in index_data["profile"]["sheets"].values()}
    assert {"P1", "P2", "P3"} <= set(by_title)
    assert by_title["P2"]["uuid"] == seeded["P2"]
    assert by_title["P3"]["zIndex"] == 3

    # All template pages validate as A4.
    validate_page_sheet_sizes(proj_dir, ["P1", "P2", "P3"], "A4")

    # An A4 project cannot silently seed an A3 page (template title mismatch).
    with pytest.raises(EdaCliError) as exc_a3_from_a4:
        seed_sheet_pages(proj_dir, sheet_size="A3", page_names=["P4"])
    assert exc_a3_from_a4.value.code == "SYNTH_PAGE_SIZE_MISMATCH"

    # Corrupting a cloned page back to A2 dimensions must fail closed with the size code.
    raw_p2 = p2.read_text(encoding="utf-8")
    p2.write_text(
        raw_p2.replace("Drawing-Symbol_A4", "Drawing-Symbol_A2").replace(
            '"value":"1170"', '"value":"2338"'
        ),
        encoding="utf-8",
    )
    with pytest.raises(EdaCliError) as exc_bad:
        validate_page_sheet_sizes(proj_dir, ["P2"], "A4")
    assert exc_bad.value.code == "SYNTH_PAGE_SIZE_MISMATCH"

    # Genuine A3 template chain: clone, seed, and validate.
    from schguard.synth.page_templates import page_esch2_path

    idx_a3 = prepare_blank_project(
        tmp_path / "paged_board_a3", "PageTemplateA3Test", sheet_size="A3"
    )
    proj_a3 = idx_a3.parent
    p1_a3 = proj_a3 / "sch" / "Schematic1" / "P1.esch2"
    info_p1_a3 = read_sheet_info(p1_a3)
    assert info_p1_a3["title"] == "Drawing-Symbol_A3"
    assert info_p1_a3["size"].upper() == "A3"
    assert float(info_p1_a3["width"]) == 1655.0
    assert float(info_p1_a3["height"]) == 1170.0
    seeded_a3 = seed_sheet_pages(proj_a3, sheet_size="A3", page_names=["P2"])
    assert set(seeded_a3) == {"P2"}
    p2_a3 = page_esch2_path(proj_a3, "P2")
    assert p2_a3 is not None and p2_a3.is_file()
    info_p2_a3 = read_sheet_info(p2_a3)
    assert info_p2_a3["title"] == "Drawing-Symbol_A3"
    assert info_p2_a3["size"].upper() == "A3"
    assert float(info_p2_a3["width"]) == 1655.0
    assert float(info_p2_a3["height"]) == 1170.0
    validate_page_sheet_sizes(proj_a3, ["P1", "P2"], "A3")

    # Unsupported A2 size still fails closed.
    with pytest.raises(EdaCliError) as exc_a2:
        seed_sheet_pages(proj_a3, sheet_size="A2", page_names=["P4"])
    assert exc_a2.value.code == "SYNTH_PAGE_SIZE_MISMATCH"

    # A4-sized fake A3 page must be rejected as SYNTH_PAGE_SIZE_MISMATCH.
    tampered_lines: list[str] = []
    for line in p2_a3.read_text(encoding="utf-8").splitlines():
        if "||" not in line:
            tampered_lines.append(line)
            continue
        head_s, body_s = line.split("||", 1)
        head = json.loads(head_s)
        body = json.loads(body_s.rstrip("|"))
        if head.get("type") == "META" and body.get("title") == "Drawing-Symbol_A3":
            body["title"] = "Drawing-Symbol_A4"
        elif head.get("type") == "ATTR":
            key = body.get("key")
            if key in {"Size", "Page Size"}:
                body["value"] = "A4"
            elif key == "Width":
                body["value"] = "1170"
            elif key == "Height":
                body["value"] = "825"
        tampered_lines.append(
            json.dumps(head, ensure_ascii=False, separators=(",", ":"))
            + "||"
            + json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            + "|"
        )
    p2_a3.write_bytes(("\n".join(tampered_lines) + "\n").encode("utf-8"))
    with pytest.raises(EdaCliError) as exc_fake_a3:
        validate_page_sheet_sizes(proj_a3, ["P2"], "A3")
    assert exc_fake_a3.value.code == "SYNTH_PAGE_SIZE_MISMATCH"


def test_sanitize_esch2_text_records_injects_missing_strikeout(tmp_path: Path) -> None:
    from schguard.synth.page_templates import sanitize_esch2_text_records, seed_sheet_pages

    idx = prepare_blank_project(tmp_path / "text_board", "TextSanitize")
    proj_dir = idx.parent
    seed_sheet_pages(proj_dir, sheet_size="A4", page_names=["P2"])
    p2 = proj_dir / "sch" / "Schematic1" / "P2.esch2"
    raw = p2.read_text(encoding="utf-8")
    bad_line = (
        '{"type":"TEXT","ticket":99,"id":"abcdef0123456789"}||'
        '{"x":114,"y":390,"rotation":0,"color":"#2B4C7E","fontFamily":"Microsoft YaHei",'
        '"fontSize":16,"fontWeight":true,"italic":false,"underline":false,"align":"LEFT_TOP",'
        '"value":"MCU 主控核心","fillColor":"#2B4C7E","zIndex":2,"yAxisDirection":"up"}|'
    )
    p2.write_bytes((raw + "\r\n" + bad_line).encode("utf-8"))
    patched = sanitize_esch2_text_records(proj_dir)
    assert p2 in patched
    new_raw = p2.read_text(encoding="utf-8")
    assert '"strikeout":null' in new_raw
    assert "MCU 主控核心" in new_raw
    # Idempotent: second pass must be a no-op.
    assert sanitize_esch2_text_records(proj_dir) == []


def test_solve_synthesis_divider_hits_high_accuracy_with_basic_parts() -> None:
    # SY8113 (0.6V -> 3.3V)
    sol1 = solve_synthesis_divider(0.6, 3.3)
    assert abs(sol1.rel_err_pct) < 1.5
    assert sol1.r_top_lcsc and sol1.r_bot_lcsc

    # TPS54332 (0.8V -> 3.3V)
    sol2 = solve_synthesis_divider(0.8, 3.3)
    assert abs(sol2.rel_err_pct) < 1.0
    assert sol2.r_top_lcsc == "C25819"  # 47k
    assert sol2.r_bot_lcsc == "C22809"  # 15k

    # LMR33630 (1.0V -> 5.0V and 3.3V)
    sol3 = solve_synthesis_divider(1.0, 5.0)
    assert abs(sol3.rel_err_pct) < 2.0
    sol4 = solve_synthesis_divider(1.0, 3.3)
    assert abs(sol4.rel_err_pct) < 2.0

    with pytest.raises(ValueError):
        solve_synthesis_divider(3.3, 3.3)


def test_topology_isomorphism_gate_catches_floating_and_shorted_nets() -> None:
    graph = IntendedCircuitGraph()
    graph.register_component(PlacedComponentRecord(designator="R1"))
    graph.register_component(PlacedComponentRecord(designator="R2"))
    graph.expect_pin(designator="R1", pin_number="1", pin_name="1", expected_net="USB_CC1")
    graph.expect_pin(designator="R1", pin_number="2", pin_name="2", expected_net="GND")
    graph.expect_pin(designator="R2", pin_number="1", pin_name="1", expected_net="USB_CC2")
    graph.expect_pin(designator="R2", pin_number="2", pin_name="2", expected_net="GND")

    # 1. Exact isomorphic IR -> PASS
    ir_ok = SchematicIR(
        project_name="ok",
        components=[
            ComponentIR(
                unique_id="1",
                designator="R1",
                pins={"1": PinConnection(number="1", net="USB_CC1"), "2": PinConnection(number="2", net="GND")},
            ),
            ComponentIR(
                unique_id="2",
                designator="R2",
                pins={"1": PinConnection(number="1", net="USB_CC2"), "2": PinConnection(number="2", net="GND")},
            ),
        ],
        nets={
            "USB_CC1": NetIR.from_name("USB_CC1"),
            "USB_CC2": NetIR.from_name("USB_CC2"),
            "GND": NetIR.from_name("GND"),
        },
    )
    ok, miss, mis, _msg = check_topology_isomorphism(graph, ir_ok)
    assert ok is True
    assert (miss, mis) == (0, 0)

    # 2. Floating pin -> FAIL
    ir_float = ir_ok.model_copy(deep=True)
    ir_float.components[0].pins["1"].net = ""
    ok_f, miss_f, _mis_f, msg_f = check_topology_isomorphism(graph, ir_float)
    assert ok_f is False
    assert miss_f == 1
    assert "虚连" in msg_f

    # 3. Accidental short-circuit (CC2 collapsed onto CC1) -> FAIL
    ir_short = ir_ok.model_copy(deep=True)
    ir_short.components[1].pins["1"].net = "USB_CC1"
    ok_s, _miss_s, mis_s, msg_s = check_topology_isomorphism(graph, ir_short)
    assert ok_s is False
    assert mis_s >= 1
    assert "错配" in msg_s or "短接" in msg_s


def test_learn_chip_application_card_verifies_quotes_and_symbol_pins(tmp_path: Path) -> None:
    ds_file = Path("tests/fixtures/datasheets/tps54332_counterfactual.txt")
    assert ds_file.is_file()
    ds_text = ds_file.read_text(encoding="utf-8")
    # Pick an exact verbatim line containing the voltage from the fixture
    quote_line = next(line.strip() for line in ds_text.splitlines() if "0.765" in line)

    class _StubLlm:
        def complete_structured(self, messages: list[dict[str, str]], schema: Any, max_retries: int = 2) -> tuple[Any, LlmResponse]:
            # Extract actual numeric voltage from quote_line so quote-binding check passes cleanly
            import re

            m = re.search(r"(\d+\.\d+)", quote_line)
            vref_num = float(m.group(1)) if m else 0.8
            out = schema.model_validate(
                {
                    "vref_v": vref_num,
                    "pin_roles": [
                        {"pin_name": "VIN", "role": "power_in"},
                        {"pin_name": "GND", "role": "ground"},
                        {"pin_name": "PHANTOM_PIN", "role": "gpio"},
                    ],
                    "typical_passives": ["10uF input cap", "10uF output cap"],
                    "evidence": [{"field": "vref_v", "page": 1, "quote": quote_line, "source": ""}],
                }
            )
            return out, LlmResponse(text="{}", model_reported="stub")

    card, _usage = learn_chip_application_card(
        mpn="TPS54332DDAR",
        lcsc_id="C41312",
        datasheet_path=ds_file,
        llm_client=_StubLlm(),  # type: ignore[arg-type]
        symbol_pin_names=["VIN", "GND", "VSENSE", "PH"],
        cache_dir=tmp_path / "chips",
    )
    assert card.spec.vref_v is not None
    assert "VIN" in card.symbol_bound_pins
    assert "GND" in card.symbol_bound_pins
    assert card.symbol_unbound_pins == ["PHANTOM_PIN"]
    assert (tmp_path / "chips" / "c41312.json").is_file()


def test_designator_allocator_and_prepare_blank_project_safety(tmp_path: Path) -> None:
    alloc = DesignatorAllocator({"U1", "R1", "R2"})
    assert alloc.claim(prefix="U") == "U2"
    assert alloc.claim("R1", prefix="R") == "R3"
    assert alloc.claim("J1", prefix="J") == "J1"

    # Safe creation into fresh directory
    out_dir = tmp_path / "new_board"
    idx = prepare_blank_project(out_dir, "My ESP32 Board")
    assert idx.is_file()
    assert idx.name == "My_ESP32_Board.eprj3"
    assert (out_dir / ".schguard_output").is_file()

    # Refuses overwriting non-owned non-empty directory
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("important", encoding="utf-8")
    with pytest.raises(Exception, match="OUTPUT_DIR_NOT_OWNED|标记"):
        prepare_blank_project(foreign, "test")


def test_catalog_candidate_scorer_prefers_basic_and_penalizes_adapters() -> None:
    basic = DeviceRecord(lcsc_id="C78989", mpn="SY8113BADC", footprint="SOT-23-6", jlc_part_class="Basic Part")
    ext_adapter = DeviceRecord(
        lcsc_id="C999999",
        mpn="SY8113-DEMO",
        description="SY8113 Evaluation Demo Board",
        jlc_part_class="Extended Part",
    )
    assert score_search_candidate(basic, "SY8113") > score_search_candidate(ext_adapter, "SY8113")


def test_cli_synth_help_and_validation() -> None:
    res_help = runner.invoke(cli.app, ["synth", "--help"], env={"COLUMNS": "200"})
    assert res_help.exit_code == 0
    # Rich/Typer may inject ANSI color sequences inside option tokens (e.g. `-\x1b[..m-spec`),
    # so assertions must inspect the color-stripped, whitespace-collapsed help text.
    plain_help = re.sub(r"\x1b\[[0-9;]*m", "", res_help.output)
    compact_help = "".join(plain_help.split())
    assert "--spec" in compact_help
    assert "--prompt" in compact_help
    assert "--new-page" in compact_help

    res_missing = runner.invoke(cli.app, ["synth"])
    assert res_missing.exit_code == 2


def test_extract_sheet_bounds_ignores_negative_table_and_full_sheet_border(tmp_path: Path) -> None:
    from schguard.eco.layout import extract_sheet_bounds_from_esch2

    # Case 1: A4 sheet with symbol-local negative TABLE.startY (-190) -> must still detect real lower-right title block!
    a4_esch2 = Path("src/schguard/synth/templates/minimal_board/sch/Schematic1/P1.esch2")
    bounds_a4, tbs_a4 = extract_sheet_bounds_from_esch2(a4_esch2)
    assert bounds_a4 == DEFAULT_SHEET_BOUNDS
    assert len(tbs_a4) == 1
    assert tbs_a4[0][3] > tbs_a4[0][1]  # strictly non-inverted positive height!
    assert tbs_a4[0][3] >= 190.0

    # Case 2: Newly created A2 sheet whose outer border PART.BBOX spans [0, 0, 2338, 1652]
    a2_esch2 = tmp_path / "P2.esch2"
    a2_esch2.write_text(
        '{"type":"META","id":"META"}||{"title":"Drawing-Symbol_A2"}|\n'
        '{"type":"PART","id":"border"}||{"BBOX":[0,0,2338,1652]}|\n',
        encoding="utf-8",
    )
    bounds_a2, tbs_a2 = extract_sheet_bounds_from_esch2(a2_esch2)
    assert bounds_a2 == (45.0, 40.0, 2280.0, 1620.0)
    assert len(tbs_a2) == 1
    # Title block must NOT swallow the entire A2 page!
    assert tbs_a2[0][0] >= 1400.0
    assert tbs_a2[0][3] <= 300.0

    # Case 3: Parametric `Sheet-Symbol_A2` overridden to A4 (Width=1170, Height=825) as created by JLCEDA v4.1.128
    param_esch2 = tmp_path / "P2_param.esch2"
    param_esch2.write_text(
        '{"type":"META","id":"META"}||{"title":"Sheet-Symbol_A2"}|\n'
        '{"type":"PART","id":"border"}||{"BBOX":[0,1652,2338,0]}|\n'
        '{"type":"ATTR","id":"w"}||{"key":"Width","value":"1170"}|\n'
        '{"type":"ATTR","id":"h"}||{"key":"Height","value":"825"}|\n',
        encoding="utf-8",
    )
    bounds_p, tbs_p = extract_sheet_bounds_from_esch2(param_esch2)
    assert bounds_p == (45.0, 40.0, 1125.0, 785.0)
    assert len(tbs_p) == 1
    assert tbs_p[0][0] <= 500.0 and tbs_p[0][3] <= 240.0


def test_mixed_parity_symbol_alignment_check() -> None:
    # Mimics real ESP32-S3-WROOM-1 / SY8113BADC whose side pins are on 10-grid while bottom pins are offset by 5
    aligned_mixed = [
        PinGeometry(pin_number="1", pin_name="GND", x=200.0, y=500.0, side="left"),
        PinGeometry(pin_number="2", pin_name="3V3", x=200.0, y=490.0, side="left"),
        PinGeometry(pin_number="3", pin_name="EN", x=200.0, y=480.0, side="left"),
        PinGeometry(pin_number="17", pin_name="IO9", x=245.0, y=455.0, side="bottom"),
    ]
    assert are_pins_grid_aligned(aligned_mixed) is True
    assert are_pins_grid_aligned(aligned_mixed, allow_mixed_symbol_parity=False) is False

    # Shifting the whole symbol by +5 misaligns the dominant side pin lattice -> MUST fail!
    misaligned_mixed = [
        PinGeometry(pin_number=p.pin_number, pin_name=p.pin_name, x=p.x + 5.0, y=p.y + 5.0, side=p.side)
        for p in aligned_mixed
    ]
    assert are_pins_grid_aligned(misaligned_mixed) is False


def test_apply_component_display_labels_client_builds_unicode_codepoint_payload() -> None:
    from schguard.eda.client import EdaClient

    client = EdaClient.__new__(EdaClient)
    captured: dict[str, Any] = {}

    def _fake_invoke(
        session_id: str, code: str, args: dict[str, Any] | None = None, timeout_ms: int = 60000
    ) -> dict[str, Any]:
        captured["session_id"] = session_id
        captured["code"] = code
        captured["args"] = args
        return {"results": [{"primitiveId": "p1", "designator": "C5", "ok": True}]}

    client.invoke_js = _fake_invoke  # type: ignore[method-assign]
    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(
            project_id="p1", schematic_name="Schematic1", page_name="P1", page_uuid="uuid-p1"
        ),
    )
    result = client.apply_component_display_labels(
        handle,
        {
            "P1": [
                {
                    "primitiveId": "p1",
                    "designator": "C5",
                    "valueCodes": [ord(c) for c in "100nF"],
                    "compact": True,
                    "fallbackX": 505.0,
                    "fallbackY": 480.0,
                }
            ],
            "P2": [],
        },
    )
    assert result == [{"primitiveId": "p1", "designator": "C5", "ok": True}]
    assert captured["session_id"] == "s1"
    pages = captured["args"]["pages"]
    assert len(pages) == 1
    assert pages[0]["pageName"] == "P1" and pages[0]["pageUuid"] == "uuid-p1"
    item = pages[0]["items"][0]
    assert item["primitiveId"] == "p1" and item["designator"] == "C5"
    assert item["valueCodes"] == [ord(c) for c in "100nF"]
    assert item["compact"] is True
    assert (item["fallbackX"], item["fallbackY"]) == (505.0, 480.0)
    assert "sch_PrimitiveAttribute.modify" in captured["code"]
    assert "valueVisible: true" in captured["code"]


def test_export_png_unpacks_multipage_zip(tmp_path: Path) -> None:
    import base64
    import io
    import zipfile

    from schguard.eda.client import EdaClient

    png_magic_p1 = b"\x89PNG\r\n\x1a\nP1DATA"
    png_magic_p2 = b"\x89PNG\r\n\x1a\nP2DATA"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SCH_Schematic1_1-P1_2026-12-13.png", png_magic_p1)
        zf.writestr("SCH_Schematic1_2-P2_2026-12-13.png", png_magic_p2)
    b64_zip = base64.b64encode(buf.getvalue()).decode("ascii")

    client = EdaClient.__new__(EdaClient)
    client.invoke_js = lambda *args, **kwargs: {"ok": True, "name": "schematic.zip", "b64": b64_zip}  # type: ignore[method-assign]
    handle = SessionHandle(
        session_id="s1",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )

    out_p2 = client.export_png(handle, tmp_path / "schematic_P2.png", page_name="P2")
    assert out_p2 is not None
    assert out_p2.read_bytes() == png_magic_p2
