"""Closed-loop 5-gate schematic synthesis compiler with topology isomorphism & auto-ECO self-healing."""

from __future__ import annotations

import shutil
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from typing import Literal, Sequence

from schguard.agent.providers import LlmClient
from schguard.core import (
    ChipKnowledgeStore,
    SchematicIR,
    build_ir_from_netlist,
    discover_nearby_datasheets,
    load_esch2_overlays,
)
from schguard.core.rules import run_audit
from schguard.eco import (
    ProjectSnapshot,
    check_drc_no_new_errors,
    check_format_no_new_errors,
    compile_eco_plan,
    execute_eco_transaction,
)
from schguard.eco.snapshot import compute_manifest, manifest_digest
from schguard.eda import CanvasElement, EdaClient, EdaCliError, SessionHandle, resolve_project_index

from .blocks import SynthesisContext, _zone_footprint_for_block, synthesize_functional_block
from .page_templates import (
    SHEET_SPECS,
    find_page_size_issues,
    page_esch2_path,
    rename_sheet_page,
    sanitize_esch2_text_records,
    seed_sheet_pages,
    validate_page_sheet_sizes,
)
from .page_titles import plan_page_titles, sanitize_page_name
from .placer import DesignatorAllocator, ZoneShelfPacker
from .preflight import PreflightReport, run_preflight
from .preview import write_schematic_preview
from .resolver import CatalogResolver
from .spec import (
    BoardSynthesisReport,
    BoardSynthesisSpec,
    IntendedCircuitGraph,
    IntendedPinBinding,
    SynthesisGateResult,
)

_OUTPUT_MARKER = ".schguard_output"
_TEMPLATE_ROOT = Path(__file__).resolve().parent / "templates"
_TEMPLATE_DIRS: dict[str, Path] = {
    "A4": _TEMPLATE_ROOT / "minimal_board",
    "A3": _TEMPLATE_ROOT / "minimal_board_a3",
}


def get_minimal_board_template(sheet_size: str = "A4") -> Path:
    """Locate the packaged blank `.eprj3` skeleton project for the requested sheet size."""
    want = (sheet_size or "A4").strip().upper()
    if want not in _TEMPLATE_DIRS:
        raise EdaCliError(
            f"不支持的图纸尺寸 {sheet_size!r}（仅支持 {sorted(_TEMPLATE_DIRS)}）。",
            code="SYNTH_TEMPLATE_MISSING",
        )
    template_dir = _TEMPLATE_DIRS[want]
    if template_dir.is_dir():
        return template_dir
    if want == "A4":
        repo_fallback = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "minimal_board"
        if repo_fallback.is_dir():
            return repo_fallback
    raise EdaCliError(
        f"未找到空白 .eprj3 模板工程 (minimal_board / {want})。",
        code="SYNTH_TEMPLATE_MISSING",
    )


def _safe_project_slug(name: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in {"_", "-"}) else "_" for ch in (name or "").strip())
    return cleaned.strip("_-") or "schguard_board"


def prepare_blank_project(
    output_dir: Path,
    project_name: str,
    *,
    sheet_size: str = "A4",
) -> Path:
    """Clone the packaged blank `.eprj3` skeleton into a safe new/owned `output_dir`."""
    dst = output_dir.resolve()
    if dst.exists():
        if not dst.is_dir():
            raise EdaCliError(f"输出路径已存在且不是目录: {dst}", code="OUTPUT_DIR_NOT_OWNED")
        has_content = any(dst.iterdir())
        if has_content and not (dst / _OUTPUT_MARKER).is_file():
            raise EdaCliError(
                f"输出目录已存在且非空，但并非 SchGuard 创建（缺少 {_OUTPUT_MARKER} 标记）: {dst}。"
                "为防止覆盖无关文件已拒绝，请更换新的空目录。",
                code="OUTPUT_DIR_NOT_OWNED",
            )
        if has_content:
            shutil.rmtree(dst)

    tpl = get_minimal_board_template(sheet_size)
    shutil.copytree(tpl, dst, dirs_exist_ok=True)
    slug = _safe_project_slug(project_name)
    existing_indexes = sorted(dst.glob("*.eprj3"))
    old_idx = existing_indexes[0] if existing_indexes else None
    new_idx = dst / f"{slug}.eprj3"
    if old_idx is not None and old_idx != new_idx:
        old_idx.rename(new_idx)
    (dst / _OUTPUT_MARKER).write_text("synthesized_by_schguard\n", encoding="utf-8")
    return resolve_project_index(dst)


def check_topology_isomorphism(
    graph: IntendedCircuitGraph,
    ir: SchematicIR,
    *,
    strict_pin_audit: bool = True,
) -> tuple[bool, int, int, str]:
    """Gate 3: verify realized JLCEDA netlist is 100% isomorphic to `IntendedCircuitGraph`.

    Full-pin contract: every physical pin of every synthesized component must either be bound to
    an expected net or explicitly declared no-connect. Catches:
    - Missing / floating pins (e.g. half-grid miss where a wire failed to connect to a pin);
    - Wrong-net or accidental short-circuit collapses (two distinct intended nets merging into one);
    - Stray connections on pins that were supposed to stay unconnected;
    - Same-pole tactile switch pins accidentally tied to different nets.
    """
    missing = 0
    mismatched = 0
    issues: list[str] = []
    checked = 0
    # Map actual realized net -> set of distinct intended net names touching it
    actual_to_intended: dict[str, set[str]] = defaultdict(set)

    expected: dict[tuple[str, str], IntendedPinBinding] = {}
    for bind in graph.bindings:
        expected[(bind.designator.strip().upper(), str(bind.pin_number).strip().upper())] = bind
    no_connect = {
        (b.designator.strip().upper(), str(b.pin_number).strip().upper())
        for b in graph.no_connect_bindings
    }

    def _ir_pin(comp: object, pin_number: str) -> object | None:
        pins = getattr(comp, "pins", {}) or {}
        hit = pins.get(pin_number)
        if hit is not None:
            return hit
        return next(
            (p for k, p in pins.items() if str(k).strip().upper() == pin_number.upper()),
            None,
        )

    for comp_rec in graph.components:
        des = comp_rec.designator.strip().upper()
        ir_comp = ir.component_by_designator(comp_rec.designator)
        if ir_comp is None:
            missing += 1
            issues.append(f"器件 {comp_rec.designator} 未出现在真实网表中")
            continue

        inventory = dict(comp_rec.pins)
        if not inventory:
            inventory = {str(p.number): p.name for p in ir_comp.pins.values()}
        if not inventory:
            continue

        for pin_number, pin_name in inventory.items():
            key = (des, str(pin_number).strip().upper())
            real_pin = _ir_pin(ir_comp, str(pin_number))
            actual_net = ""
            if real_pin is not None:
                actual_net = str(getattr(real_pin, "net", "") or "").strip()
            bind_expected = expected.get(key)
            if bind_expected is not None:
                checked += 1
                if not actual_net:
                    missing += 1
                    issues.append(
                        f"虚连/悬空: {bind_expected.designator}.{bind_expected.pin_number}({pin_name}) "
                        f"预期 {bind_expected.expected_net}，实际未连接"
                    )
                    continue
                if actual_net.upper() != bind_expected.expected_net.strip().upper():
                    mismatched += 1
                    issues.append(
                        f"网络错配: {bind_expected.designator}.{bind_expected.pin_number} "
                        f"预期 {bind_expected.expected_net}，实际 {actual_net}"
                    )
                actual_to_intended[actual_net.upper()].add(bind_expected.expected_net.strip().upper())
            elif key in no_connect:
                checked += 1
                if actual_net:
                    mismatched += 1
                    issues.append(
                        f"悬空脚被误连: {comp_rec.designator}.{pin_number}({pin_name}) "
                        f"声明 no_connect，实际 {actual_net}"
                    )
            elif strict_pin_audit:
                checked += 1
                if actual_net:
                    mismatched += 1
                    issues.append(
                        f"未声明连接: {comp_rec.designator}.{pin_number}({pin_name}) "
                        f"本应悬空，实际 {actual_net}"
                    )
                else:
                    missing += 1
                    issues.append(
                        f"未声明悬空: {comp_rec.designator}.{pin_number}({pin_name}) "
                        "既无预期网络也无 no_connect 声明"
                    )

        if strict_pin_audit:
            for group in comp_rec.pin_groups:
                group_nets: dict[str, str] = {}
                for pin_number in group:
                    real_pin = _ir_pin(ir_comp, str(pin_number))
                    group_nets[str(pin_number)] = (
                        str(getattr(real_pin, "net", "") or "").strip() if real_pin is not None else ""
                    )
                distinct = {n.upper() for n in group_nets.values() if n}
                if len(distinct) > 1:
                    mismatched += len(distinct) - 1
                    issues.append(
                        f"同极短接组不一致: {comp_rec.designator} 引脚组 {group} -> {group_nets}"
                    )

    for actual_u, intended_set in sorted(actual_to_intended.items()):
        if len(intended_set) > 1:
            mismatched += len(intended_set) - 1
            issues.append(f"意外短接: 实际网络 {actual_u} 合并了多个独立预期网络 ({', '.join(sorted(intended_set))})")

    passed = missing == 0 and mismatched == 0
    if passed:
        return (
            True,
            0,
            0,
            f"全部 {len(graph.components)} 颗器件、{checked} 个物理引脚与实读 JLCEDA 网表 100% 同构"
            "（全引脚审计：0 虚连、0 短接、0 意外连接）。",
        )
    return False, missing, mismatched, "; ".join(issues[:8])


def find_label_component_collisions(
    elements_by_page: dict[str, list[CanvasElement]],
    graph: IntendedCircuitGraph,
) -> list[str]:
    """Return net-label anchors that fall inside a placed component bbox (readability lint)."""
    collisions: list[str] = []
    for page_name, elements in sorted(elements_by_page.items()):
        boxes = [
            c.bbox
            for c in graph.components
            if c.page_name == page_name and c.bbox is not None
        ]
        if not boxes:
            continue
        for el in elements:
            is_label = "label" in (el.type or "").lower() or "label" in str(
                el.raw.get("type") or ""
            ).lower()
            if not is_label or el.x is None or el.y is None:
                continue
            x, y = float(el.x), float(el.y)
            for box in boxes:
                x0, y0, x1, y1 = box
                if x0 + 2.0 < x < x1 - 2.0 and y0 + 2.0 < y < y1 - 2.0:
                    collisions.append(
                        f"{page_name}: 网络标签 {el.net or el.text or '?'} @({x:g},{y:g}) 落在器件 bbox {box} 内"
                    )
                    break
    return collisions


def find_netflag_collisions(
    elements_by_page: dict[str, list[CanvasElement]],
    *,
    min_dist: float = 20.0,
) -> list[str]:
    """Return same-page NetFlag pairs whose anchors overlap or sit too close (readability lint)."""
    collisions: list[str] = []
    for page_name, elements in sorted(elements_by_page.items()):
        flags: list[tuple[float, float, str]] = []
        for el in elements:
            is_flag = "netflag" in (el.type or "").lower() or "netflag" in str(
                el.raw.get("type") or ""
            ).lower()
            if not is_flag or el.x is None or el.y is None:
                continue
            flags.append((float(el.x), float(el.y), str(el.net or el.text or "?")))
        for i in range(len(flags)):
            ax, ay, anet = flags[i]
            for j in range(i + 1, len(flags)):
                bx, by, bnet = flags[j]
                if abs(ax - bx) < 25.0 and abs(ay - by) < min_dist:
                    collisions.append(
                        f"{page_name}: 电源/地符号 {anet}@({ax:g},{ay:g}) 与 "
                        f"{bnet}@({bx:g},{by:g}) 重叠/距离过近"
                    )
    return collisions


def compute_direct_wire_ratio(graph: IntendedCircuitGraph) -> float:
    """Fraction of intended pins realized by direct pin-to-pin wires (0.0–1.0)."""
    total = len(graph.bindings)
    if total <= 0:
        return 0.0
    direct = {
        (d.strip().upper(), str(p).strip().upper()) for d, p in graph.direct_wire_pins
    }
    bound = {
        (b.designator.strip().upper(), str(b.pin_number).strip().upper()) for b in graph.bindings
    }
    return round(len(direct & bound) / total, 4)


def _count_offgrid_warnings(drc_violations: Sequence[object]) -> int:
    return sum(
        1
        for v in drc_violations
        if str(getattr(v, "rule", "") or "").strip().upper() == "NETOBJECTONGRID"
    )


def apply_synthesized_display_labels(
    eda: EdaClient,
    handle: SessionHandle,
    graph: IntendedCircuitGraph,
    notes: list[str],
) -> list[dict[str, object]]:
    """Write each synthesized component's concrete value/part label as a visible attribute."""
    method = getattr(eda, "apply_component_display_labels", None)
    if not callable(method):
        return []
    entries_by_page: dict[str, list[dict[str, object]]] = {}
    for comp in graph.components:
        if not comp.primitive_id or not comp.display_value:
            continue
        bbox = comp.bbox
        fallback_x = float(bbox[0]) if bbox is not None else None
        fallback_y = float(bbox[1]) - 10.0 if bbox is not None else None
        compact = comp.category in {"resistor", "capacitor", "led", "crystal"} or (
            bbox is not None
            and (bbox[2] - bbox[0]) <= 60.0
            and (bbox[3] - bbox[1]) <= 100.0
        )
        force_position = comp.category in {"led", "crystal"} and bbox is not None
        if force_position and bbox is not None:
            fallback_x = float(bbox[0])
            fallback_y = float(bbox[1]) - 14.0
        entries_by_page.setdefault(comp.page_name or "P1", []).append(
            {
                "primitiveId": comp.primitive_id,
                "designator": comp.designator,
                "valueCodes": [ord(ch) for ch in comp.display_value],
                "compact": compact,
                "fallbackX": fallback_x,
                "fallbackY": fallback_y,
                "forcePosition": force_position,
            }
        )
    if not entries_by_page:
        return []
    try:
        results = method(handle, entries_by_page)
    except EdaCliError as exc:
        notes.append(f"器件值标签规范化失败: {exc}")
        return []
    failed = [r for r in results if not r.get("ok")]
    if failed:
        preview = ", ".join(
            f"{r.get('designator') or r.get('primitiveId')}:{r.get('error') or 'FAILED'}"
            for r in failed[:5]
        )
        notes.append(f"器件值标签显示失败 {len(failed)} 项: {preview}")
    elif results:
        notes.append(f"已统一显示 {len(results)} 颗合成器件的具体值/型号标签")
    return results


def validate_layout_gate2(
    *,
    spec: BoardSynthesisSpec,
    graph: IntendedCircuitGraph,
    zone_frames: Sequence[dict[str, object]],
    pages_used: Sequence[str],
    proj_dir: Path,
    block_geometry_boxes: dict[str, list[tuple[float, float, float, float]]] | None = None,
) -> list[str]:
    """Gate 2 layout assertions: sheet bounds, page template sizes, and module frame enclosure."""
    issues: list[str] = []
    issues.extend(find_page_size_issues(proj_dir, pages_used, spec.sheet_size))
    sheet_spec = SHEET_SPECS.get(spec.sheet_size.upper())
    if sheet_spec is None:
        return issues or [f"不支持的图纸尺寸 {spec.sheet_size!r}"]
    bounds = sheet_spec["bounds"]
    sx0, sy0, sx1, sy1 = bounds
    for comp in graph.components:
        if comp.bbox is None:
            continue
        bx0, by0, bx1, by1 = comp.bbox
        if bx0 < sx0 - 1.0 or by0 < sy0 - 1.0 or bx1 > sx1 + 1.0 or by1 > sy1 + 1.0:
            issues.append(
                f"{comp.page_name}: 器件 {comp.designator} bbox {comp.bbox} 超出 {spec.sheet_size} "
                f"图纸安全区 {bounds}"
            )
    if block_geometry_boxes:
        frame_by_block: dict[str, tuple[float, float, float, float]] = {}
        for frame_obj in zone_frames:
            raw_rect = frame_obj.get("rect")
            if isinstance(raw_rect, tuple) and len(raw_rect) == 4:
                bid = str(frame_obj.get("block_id") or "")
                if bid:
                    frame_by_block[bid] = tuple(float(v) for v in raw_rect)  # type: ignore[assignment]
        for block_id, geo_boxes in sorted(block_geometry_boxes.items()):
            geo_frame = frame_by_block.get(block_id)
            for geo_box in geo_boxes:
                gx0, gy0, gx1, gy1 = geo_box
                if gx0 < sx0 - 1.0 or gy0 < sy0 - 1.0 or gx1 > sx1 + 1.0 or gy1 > sy1 + 1.0:
                    issues.append(
                        f"模块 {block_id} 的走线/标签/符号包络 {geo_box} 超出 {spec.sheet_size} 图纸安全区 {bounds}"
                    )
                if geo_frame is not None:
                    gfx0, gfy0, gfx1, gfy1 = geo_frame
                    if gx0 < gfx0 - 0.5 or gy0 < gfy0 - 0.5 or gx1 > gfx1 + 0.5 or gy1 > gfy1 + 0.5:
                        issues.append(
                            f"模块 {block_id} 的走线/标签/符号包络 {geo_box} 超出模块图框 {geo_frame}"
                        )
    if spec.draw_zone_frames:
        frames_by_key: dict[tuple[str, str], tuple[float, float, float, float]] = {}
        for frame in zone_frames:
            rect = frame.get("rect")
            if not isinstance(rect, tuple) or len(rect) != 4:
                continue
            page = str(frame.get("page_name") or "")
            bid = str(frame.get("block_id") or "")
            fx0, fy0, fx1, fy1 = (float(v) for v in rect)
            frames_by_key[(page, bid)] = (fx0, fy0, fx1, fy1)
            if fx0 < sx0 - 1.0 or fy0 < sy0 - 1.0 or fx1 > sx1 + 1.0 or fy1 > sy1 + 1.0:
                issues.append(
                    f"{page}: 模块 {bid or frame.get('title')} 图框 {(fx0, fy0, fx1, fy1)} "
                    f"超出 {spec.sheet_size} 图纸安全区 {bounds}"
                )
        for block in spec.blocks:
            comps = [
                c
                for c in graph.components
                if c.block_id == block.block_id and c.bbox is not None
            ]
            if not comps:
                continue
            for comp in comps:
                page = comp.page_name
                frame_rect = frames_by_key.get((page, block.block_id))
                if frame_rect is None:
                    issues.append(f"{page}: 模块 {block.block_id} 缺少分区图框")
                    continue
                fx0, fy0, fx1, fy1 = frame_rect
                assert comp.bbox is not None
                bx0, by0, bx1, by1 = comp.bbox
                if bx0 < fx0 - 0.5 or by0 < fy0 - 0.5 or bx1 > fx1 + 0.5 or by1 > fy1 + 0.5:
                    issues.append(
                        f"{page}: 模块 {block.block_id} 图框 {frame_rect} 未完全包住器件 "
                        f"{comp.designator} bbox {comp.bbox}"
                    )
    return issues


def synthesize_board(
    spec: BoardSynthesisSpec,
    *,
    output_dir: Path | None = None,
    existing_project: Path | None = None,
    existing_handle: SessionHandle | None = None,
    new_page_name: str | None = None,
    headless: bool = True,
    export_pngs: bool = True,
    auto_heal: bool = True,
    fetch_remote_datasheets: bool = True,
    local_datasheet_paths: Sequence[Path] | None = None,
    knowledge_store: ChipKnowledgeStore | None = None,
    llm_client: LlmClient | None = None,
    client: EdaClient | None = None,
    simulate_fault: bool = False,
    preflight: bool = True,
    preview_markdown: bool = True,
) -> BoardSynthesisReport:
    """Compile a coordinate-free BoardSynthesisSpec into a 5-gate-verified `.eprj3` schematic."""
    preflight_report: PreflightReport | None = None
    if preflight:
        preflight_report = run_preflight(spec, auto_complete_power=True)
        spec = preflight_report.normalized_spec or spec
        if not preflight_report.feasible:
            return BoardSynthesisReport(
                project_name=spec.project_name,
                status="REFUSED",
                preflight_refusal_reasons=preflight_report.refusal_reasons,
                auto_completions=preflight_report.auto_completions,
                notes=preflight_report.notes,
                spec_used=spec,
            )
    eda = client or EdaClient()
    mode: Literal["from_scratch", "attach_incremental"] = (
        "attach_incremental" if (existing_handle is not None or existing_project is not None) else "from_scratch"
    )

    if mode == "from_scratch":
        if output_dir is None:
            raise ValueError("from_scratch synthesis requires `output_dir`")
        idx_path = prepare_blank_project(
            output_dir, spec.project_name, sheet_size=spec.sheet_size
        )
        proj_dir = idx_path.parent
    else:
        if existing_handle is not None:
            if not existing_handle.is_local_eprj3 or existing_handle.project_index is None or existing_handle.project_dir is None:
                raise EdaCliError(
                    "增量许愿合成需要本地 `.eprj3` 文件夹工程，当前窗口为云端或 `.eprj2` 工程，已按安全策略拒绝写入。",
                    code="NOT_LOCAL_EPRJ3",
                )
            if not existing_handle.owned_by_cli:
                eda.save_and_sync(existing_handle)
            idx_path = existing_handle.project_index
            proj_dir = existing_handle.project_dir
        else:
            assert existing_project is not None
            idx_path = resolve_project_index(existing_project)
            proj_dir = idx_path.parent

    store = knowledge_store or ChipKnowledgeStore()
    proj_chip_cache = proj_dir / ".schguard_cache" / "chips"
    if proj_chip_cache.is_dir():
        store.load_cache_dir(proj_chip_cache)
    preview_dir = proj_dir.parent / f".schguard_synth_previews_{proj_dir.name}"

    discovered_ds: list[Path] = [Path(p) for p in (local_datasheet_paths or [])]
    discovered_ds.extend(Path(p) for p in discover_nearby_datasheets(proj_dir))
    owns_session = existing_handle is None

    with ProjectSnapshot(proj_dir) as snap:
        baseline_digest = snap.baseline_digest
        gates: list[SynthesisGateResult] = []
        notes: list[str] = []
        png_paths: dict[str, str] = {}
        pages_used: list[str] = []
        graph = IntendedCircuitGraph()
        learned_specs = []
        auto_eco_applied = False
        audit_after = None
        auto_completions: list[str] = list(preflight_report.auto_completions) if preflight_report else []
        preview_markdown_path = ""
        if auto_completions:
            notes.append(f"离线预检自动补全 {len(auto_completions)} 项电源/引脚决策。")
            notes.extend(auto_completions)

        seeded_pages: set[str] = set()
        block_actual_page: dict[str, str] = {}
        needed_pages: list[str] = []
        try:
            if mode == "from_scratch":
                # Dry-run page planning with the final normalized footprints BEFORE opening the
                # editor session, then offline-clone exactly the required A4 template pages.
                # Logical keys P1/P2/... are temporary only; every page is renamed to a concise
                # Chinese content-summary title derived from the blocks that actually land on it.
                dry_packer = ZoneShelfPacker(
                    sheet_size=spec.sheet_size,
                    proj_dir=proj_dir,
                    initial_page="P1",
                )
                allow_auto = spec.multi_page_strategy != "single_page"
                logical_pages: list[str] = []
                block_logical_page: dict[str, str] = {}
                for blk in spec.blocks:
                    fw, fh = _zone_footprint_for_block(blk, sheet_size=spec.sheet_size)
                    zone = dry_packer.allocate_zone(
                        width=fw,
                        height=fh,
                        preferred_page=None,
                        allow_auto_page=allow_auto,
                        create_page_fn=lambda req: req,
                    )
                    block_logical_page[blk.block_id] = zone.page_name
                    if zone.page_name not in logical_pages:
                        logical_pages.append(zone.page_name)
                if not logical_pages:
                    logical_pages = list(dry_packer.page_order) or ["P1"]
                titles_by_logical = plan_page_titles(
                    spec.blocks,
                    block_logical_page,
                    logical_pages,
                )
                first_logical = logical_pages[0]
                if new_page_name:
                    titles_by_logical[first_logical] = sanitize_page_name(new_page_name)
                needed_pages = [titles_by_logical[key] for key in logical_pages]
                block_actual_page = {
                    blk.block_id: titles_by_logical[block_logical_page[blk.block_id]]
                    for blk in spec.blocks
                    if blk.block_id in block_logical_page
                }
                rename_sheet_page(
                    proj_dir,
                    current_name="P1",
                    new_name=needed_pages[0],
                )
                to_seed = needed_pages[1:]
                if to_seed:
                    seed_sheet_pages(proj_dir, sheet_size=spec.sheet_size, page_names=to_seed)
                seeded_pages = set(needed_pages)
                validate_page_sheet_sizes(proj_dir, needed_pages, spec.sheet_size)
                if needed_pages:
                    notes.append("已按页面内容自动命名图页: " + " / ".join(needed_pages))
            elif mode == "attach_incremental" and new_page_name and owns_session:
                # The EDA page-creation API always injects its default Sheet-Symbol_A2 template;
                # clone the project's verified A4/A3 template page offline before opening so the
                # new incremental page matches spec.sheet_size and passes the strict size gate.
                attach_page = sanitize_page_name(new_page_name)
                seed_sheet_pages(
                    proj_dir, sheet_size=spec.sheet_size, page_names=[attach_page]
                )
                seeded_pages.add(attach_page)
                validate_page_sheet_sizes(proj_dir, [attach_page], spec.sheet_size)

            session_ctx = (
                eda.session(idx_path, headless=headless)
                if owns_session
                else nullcontext(existing_handle)
            )
            with session_ctx as handle:
                assert handle is not None
                nl_before, drc_before, ov_before = eda.collect_baseline(handle, all_pages_overlaps=True)
                ir_before = build_ir_from_netlist(
                    nl_before,
                    project_name=proj_dir.name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=load_esch2_overlays(proj_dir),
                )
                format_before = {
                    p.resolve(): eda.format_validate(p)
                    for p in sorted((proj_dir / "sch").rglob("*.esch2"))
                }

                # Prepare obstacle map & designator allocator respecting any existing circuitry
                canvas_by_page: dict[str, list[CanvasElement]] = {}
                for pg in handle.pages or []:
                    canvas_by_page[pg.page_name] = eda.get_elements_in_region(handle, page_name=pg.page_name)

                target_initial_page = handle.identity.page_name
                if mode == "from_scratch":
                    if needed_pages:
                        target_initial_page = needed_pages[0]
                elif new_page_name:
                    attach_page = sanitize_page_name(new_page_name)
                    if attach_page in seeded_pages:
                        target_initial_page = attach_page
                    else:
                        created_pg = eda.create_schematic_page(handle, page_name=new_page_name)
                        target_initial_page = created_pg.page_name

                def _create_page(req_name: str) -> str:
                    if mode == "from_scratch":
                        if req_name in seeded_pages and page_esch2_path(proj_dir, req_name) is not None:
                            return req_name
                        raise EdaCliError(
                            f"图页 {req_name} 未在离线模板预置阶段创建；拒绝通过 API 创建默认 "
                            "Sheet-Symbol_A2 图页导致图纸尺寸不一致。",
                            code="SYNTH_PAGE_SIZE_MISMATCH",
                            details={"requested_page": req_name, "seeded_pages": sorted(seeded_pages)},
                        )
                    pg_id = eda.create_schematic_page(handle, page_name=req_name)
                    return pg_id.page_name

                packer = ZoneShelfPacker(
                    sheet_size=spec.sheet_size,
                    proj_dir=proj_dir,
                    existing_ir=ir_before if mode == "attach_incremental" else None,
                    canvas_elements_by_page=canvas_by_page if mode == "attach_incremental" else None,
                    initial_page=target_initial_page,
                )
                des_alloc = DesignatorAllocator({c.designator for c in ir_before.components})
                resolver = CatalogResolver(
                    eda,
                    handle,
                    knowledge_store=store,
                    prefer_basic_parts=spec.prefer_basic_parts,
                    fetch_remote_datasheets=fetch_remote_datasheets,
                    local_datasheet_paths=discovered_ds,
                    project_chip_cache_dir=proj_chip_cache,
                    llm_client=llm_client,
                )
                ctx = SynthesisContext(
                    eda=eda,
                    handle=handle,
                    spec=spec,
                    resolver=resolver,
                    packer=packer,
                    des_alloc=des_alloc,
                    graph=graph,
                    create_page_fn=_create_page,
                )

                # Synthesize every functional block
                for blk in spec.blocks:
                    eff_blk = blk
                    if mode == "from_scratch":
                        actual_page = block_actual_page.get(blk.block_id)
                        if actual_page:
                            eff_blk = blk.model_copy(update={"page_hint": actual_page})
                    elif new_page_name and mode == "attach_incremental":
                        eff_blk = blk.model_copy(update={"page_hint": target_initial_page})
                    synthesize_functional_block(ctx, eff_blk)

                # Optional rollback test fault injection: intentionally collide two components
                if simulate_fault and graph.components:
                    first = graph.components[0]
                    dev_dup = resolver.resolve_resistor(10_000.0, footprint="0603", preferred_lcsc="C25804")
                    eda.add_component(
                        handle,
                        library_uuid=dev_dup.library_uuid,
                        name=dev_dup.name,
                        x=first.x,
                        y=first.y,
                        designator=des_alloc.claim(prefix="R"),
                        page_name=first.page_name,
                    )

                notes.extend(resolver.notes)
                notes.extend(ctx.notes)
                learned_specs = list(resolver.learned_specs)
                pages_used = list(dict.fromkeys(c.page_name for c in graph.components)) or [target_initial_page]

                # Dual consistency + disk persistence barrier
                eda.wait_dual_barriers(handle)

                # Strict page template/size gate: every used page must match spec.sheet_size
                validate_page_sheet_sizes(proj_dir, pages_used, spec.sheet_size)

                # Post-synthesis verification pass
                nl_after, drc_after, ov_after = eda.collect_baseline(handle, all_pages_overlaps=True)
                ir_after = build_ir_from_netlist(
                    nl_after,
                    project_name=proj_dir.name,
                    schematic_name=handle.identity.schematic_name,
                    page_name=handle.identity.page_name,
                    esch2_overlays=load_esch2_overlays(proj_dir),
                )
                audit_after = run_audit(
                    ir_after,
                    knowledge_store=store,
                    drc_errors=drc_after.error_count,
                    drc_warnings=drc_after.warn_count,
                    overlap_count=ov_after.overlap_count,
                )

                # Optional closed-loop auto-ECO self-healing when fixable R1-R6 findings remain
                if auto_heal and not simulate_fault:
                    heal_plan = compile_eco_plan(audit_after)
                    if heal_plan:
                        notes.append(f"Gate 5 自检发现 {len(heal_plan)} 项可自动收敛项，触发闭环 ECO 自愈。")
                        eco_rep = execute_eco_transaction(
                            proj_dir,
                            operations=heal_plan,
                            knowledge_store=store,
                            headless=headless,
                            export_screenshots=False,
                            client=eda,
                            existing_handle=handle,
                            precomputed_baseline=(ir_after, audit_after, drc_after, ov_after),
                        )
                        if eco_rep.status == "COMMITTED":
                            auto_eco_applied = True
                            eda.wait_dual_barriers(handle)
                            nl_after, drc_after, ov_after = eda.collect_baseline(handle, all_pages_overlaps=True)
                            ir_after = build_ir_from_netlist(
                                nl_after,
                                project_name=proj_dir.name,
                                schematic_name=handle.identity.schematic_name,
                                page_name=handle.identity.page_name,
                                esch2_overlays=load_esch2_overlays(proj_dir),
                            )
                            audit_after = run_audit(
                                ir_after,
                                knowledge_store=store,
                                drc_errors=drc_after.error_count,
                                drc_warnings=drc_after.warn_count,
                                overlap_count=ov_after.overlap_count,
                            )

                # Ensure every synthesized component displays a concrete value / part label.
                # Run after any Gate-5 auto-ECO replacement so replaced parts keep their labels too.
                apply_synthesized_display_labels(eda, handle, graph, notes)

                # Gate 1: DRC 0 new errors + 0 new NETOBJECTONGRID
                g1_err_ok, g1_err_msg = check_drc_no_new_errors(drc_before, drc_after)
                offgrid_before = _count_offgrid_warnings(drc_before.violations)
                offgrid_after = _count_offgrid_warnings(drc_after.violations)
                new_offgrid = max(0, offgrid_after - offgrid_before)
                g1_ok = g1_err_ok and (new_offgrid == 0)
                g1_detail = f"{g1_err_msg}；NETOBJECTONGRID: {offgrid_before} -> {offgrid_after}（新增 {new_offgrid} 项）"
                gates.append(SynthesisGateResult(gate_id="G1_DRC_GRID", name="增量 DRC 零错误 + 零离格", passed=g1_ok, detail=g1_detail))

                # Gate 2: Zero new overlaps across all schematic pages + layout/frame + label readability
                new_overlaps = max(0, ov_after.overlap_count - ov_before.overlap_count)
                overlaps_ok = new_overlaps == 0 if mode == "attach_incremental" else ov_after.overlap_count == 0
                layout_issues = validate_layout_gate2(
                    spec=spec,
                    graph=graph,
                    zone_frames=ctx.zone_frames,
                    pages_used=pages_used,
                    proj_dir=proj_dir,
                    block_geometry_boxes=ctx.block_geometry_boxes,
                )
                layout_ok = not layout_issues
                if layout_issues:
                    notes.append(f"布局/图框校验失败 {len(layout_issues)} 项")
                    notes.extend(layout_issues[:5])
                label_collisions: list[str] = []
                flag_collisions: list[str] = []
                try:
                    canvas_after: dict[str, list[CanvasElement]] = {
                        pg_name: eda.get_elements_in_region(handle, page_name=pg_name)
                        for pg_name in pages_used
                    }
                    label_collisions = find_label_component_collisions(canvas_after, graph)
                    flag_collisions = find_netflag_collisions(canvas_after)
                except EdaCliError as exc:
                    notes.append(f"网络标签遮挡检查跳过: {exc}")
                if label_collisions:
                    notes.append(f"网络标签遮挡 {len(label_collisions)} 处")
                    notes.extend(label_collisions[:5])
                if flag_collisions:
                    notes.append(f"电源/地符号重叠 {len(flag_collisions)} 处")
                    notes.extend(flag_collisions[:5])
                g2_ok = (
                    overlaps_ok
                    and layout_ok
                    and len(label_collisions) == 0
                    and len(flag_collisions) == 0
                )
                gates.append(
                    SynthesisGateResult(
                        gate_id="G2_OVERLAP",
                        name="多页器件零重叠校验 + 页面边界/模块图框/网络标签可读性",
                        passed=g2_ok,
                        detail=(
                            f"组件重叠数: {ov_before.overlap_count} -> {ov_after.overlap_count}"
                            f"；布局/图框校验: {'OK' if layout_ok else '; '.join(layout_issues[:3])}"
                            f"；网络标签遮挡: {len(label_collisions)} 处"
                            f"；电源/地符号重叠: {len(flag_collisions)} 处"
                        ),
                    )
                )

                # Gate 3: Realized netlist 100% isomorphic to IntendedCircuitGraph (full-pin audit)
                g3_ok, topo_miss, topo_mis, g3_detail = check_topology_isomorphism(graph, ir_after)
                direct_wire_ratio = compute_direct_wire_ratio(graph)
                gates.append(
                    SynthesisGateResult(
                        gate_id="G3_TOPOLOGY",
                        name="目标拓扑与实读网表 100% 同构校验（全引脚）",
                        passed=g3_ok,
                        detail=f"{g3_detail}；直接连线比例={direct_wire_ratio:.1%}",
                    )
                )

                # Normalize EasyEDA API-created TEXT records (missing schema-required strikeout)
                patched_text_files = sanitize_esch2_text_records(proj_dir)
                if patched_text_files:
                    notes.append(
                        "已补齐 EasyEDA API 文本记录的 strikeout 字段: "
                        + ", ".join(p.name for p in patched_text_files)
                    )

                # Gate 4: Official `lceda-pro format validate` on every .esch2 file
                fmt_details: list[str] = []
                g4_ok = True
                total_fmt_errors = 0
                for esch2 in sorted((proj_dir / "sch").rglob("*.esch2")):
                    rep_after = eda.format_validate(esch2)
                    total_fmt_errors += rep_after.error_count
                    ok_one, msg_one = check_format_no_new_errors(
                        rep_after,
                        format_before.get(esch2.resolve()),
                        file_label=esch2.name,
                    )
                    if not ok_one:
                        g4_ok = False
                    fmt_details.append(msg_one)
                gates.append(
                    SynthesisGateResult(
                        gate_id="G4_FORMAT",
                        name="磁盘 .esch2 官方格式静态校验",
                        passed=g4_ok,
                        detail="; ".join(fmt_details) or "未发现 .esch2 文件",
                    )
                )

                # Gate 5: SchGuard R1-R6 electrical & BOM audit
                g5_ok = audit_after.critical_or_error_count == 0
                gates.append(
                    SynthesisGateResult(
                        gate_id="G5_SCHGUARD_AUDIT",
                        name="SchGuard R1–R6 硬件设计规范闭环体检",
                        passed=g5_ok,
                        detail=(
                            f"Critical/Error={audit_after.critical_or_error_count}, "
                            f"Total Findings={len(audit_after.findings)}, "
                            f"Auto-ECO={'YES' if auto_eco_applied else 'NO'}"
                        ),
                    )
                )

                all_passed = all(g.passed for g in gates)
                if not all_passed:
                    failed_str = "; ".join(f"{g.gate_id}: {g.detail}" for g in gates if not g.passed)
                    raise RuntimeError(f"合成质量闸门未通过 -> {failed_str}")

                # Export per-page schematic PNG previews before closing session
                if export_pngs:
                    preview_dir = proj_dir.parent / f".schguard_synth_previews_{proj_dir.name}"
                    for pg_name in pages_used:
                        _sn, _pn, pg_uuid = handle.resolve_page(pg_name)
                        if pg_uuid and pg_uuid != handle.identity.page_uuid:
                            try:
                                eda.restore_document(handle, pg_uuid)
                            except EdaCliError:
                                pass
                        out_png = eda.export_png(
                            handle,
                            preview_dir / f"schematic_{pg_name}.png",
                            page_name=pg_name,
                        )
                        if out_png is not None:
                            png_paths[pg_name] = str(out_png)

            # Compute final digest and passive Basic Part statistics (ProjectSnapshot cleans up on exit)
            final_digest = manifest_digest(compute_manifest(proj_dir))
            if preview_markdown:
                try:
                    preview_markdown_path = str(
                        write_schematic_preview(
                            preview_dir,
                            spec=spec,
                            graph=graph,
                            status="COMMITTED",
                            gates=gates,
                            notes=notes,
                        )
                    )
                except OSError as exc:
                    notes.append(f"原理图 Markdown 预览写入失败: {exc}")
            passives = [c for c in graph.components if c.category in {"resistor", "capacitor"}]
            basic_cnt = sum(1 for c in passives if c.is_basic_part)
            ext_cnt = len(passives) - basic_cnt
            ratio = round(basic_cnt / len(passives), 4) if passives else 1.0

            return BoardSynthesisReport(
                project_name=spec.project_name,
                project_dir=str(proj_dir),
                mode=mode,
                status="COMMITTED",
                pages_used=pages_used,
                placed_components=graph.components,
                learned_specs=learned_specs,
                gates=gates,
                drc_errors=drc_after.error_count,
                offgrid_warnings=offgrid_after,
                overlaps=ov_after.overlap_count,
                topology_missing_bindings=topo_miss,
                topology_mismatched_bindings=topo_mis,
                unconnected_mandatory_pins=topo_miss,
                direct_wire_ratio=direct_wire_ratio,
                preview_markdown_path=preview_markdown_path,
                auto_completions=auto_completions,
                format_errors=total_fmt_errors,
                audit_critical_or_error_count=audit_after.critical_or_error_count if audit_after else 0,
                audit_report=audit_after,
                auto_eco_applied=auto_eco_applied,
                basic_passive_count=basic_cnt,
                extended_passive_count=ext_cnt,
                basic_passive_ratio=ratio,
                png_paths=png_paths,
                baseline_digest=baseline_digest,
                final_digest=final_digest,
                notes=notes,
                spec_used=spec,
            )

        except Exception as exc:
            restored = snap.restore()
            rollback_reason = (
                f"[{exc.code}] {exc}" if isinstance(exc, EdaCliError) else str(exc)
            )
            if preview_markdown:
                try:
                    preview_markdown_path = str(
                        write_schematic_preview(
                            preview_dir,
                            spec=spec,
                            graph=graph,
                            status="ROLLED_BACK",
                            gates=gates,
                            notes=notes + [f"回滚原因: {rollback_reason}"],
                        )
                    )
                except OSError:
                    pass
            return BoardSynthesisReport(
                project_name=spec.project_name,
                project_dir=str(proj_dir),
                mode=mode,
                status="ROLLED_BACK",
                pages_used=pages_used,
                placed_components=graph.components,
                learned_specs=learned_specs,
                gates=gates,
                audit_report=audit_after,
                baseline_digest=baseline_digest,
                final_digest=restored,
                rollback_reason=rollback_reason,
                preview_markdown_path=preview_markdown_path,
                auto_completions=auto_completions,
                notes=notes,
                spec_used=spec,
            )
