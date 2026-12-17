"""Offline sheet-template cloning and strict page-size validation for synthesis.

JLCEDA Pro's public API creates new schematic pages with its default ``Sheet-Symbol_A2``
template, which makes generated multi-page boards violate ``spec.sheet_size``. Instead of
calling that API, synthesis clones the packaged A4 template page offline (``.esch2`` + index
entry) before opening the editor session, then fails closed with ``SYNTH_PAGE_SIZE_MISMATCH``
for any page whose template or physical dimensions do not match the requested sheet size.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from schguard.eco.layout import Rect, extract_sheet_bounds_from_esch2
from schguard.eda import EdaCliError

# Strict expected sheet metadata per supported size. A3 has no packaged template yet, so
# `seed_sheet_pages` refuses it explicitly instead of silently reusing A4.
SHEET_SPECS: dict[str, dict[str, Any]] = {
    "A4": {
        "template_title": "Drawing-Symbol_A4",
        "size": "A4",
        "width": 1170.0,
        "height": 825.0,
        "bounds": (45.0, 40.0, 1125.0, 785.0),
    },
    "A3": {
        "template_title": "Drawing-Symbol_A3",
        "size": "A3",
        "width": 1665.0,
        "height": 1180.0,
        "bounds": (45.0, 40.0, 1620.0, 1140.0),
    },
}

_BOUND_TOLERANCE = 1.0
_DIM_TOLERANCE = 1.0


def _record_parts(raw_line: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Split one ``head||body|`` record line into decoded JSON dicts."""
    if "||" not in raw_line:
        return None
    head_s, body_s = raw_line.split("||", 1)
    body_s = body_s.strip()
    if body_s.endswith("|"):
        body_s = body_s[:-1].strip()
    if not body_s.startswith("{"):
        return None
    try:
        head = json.loads(head_s)
        body = json.loads(body_s)
    except (ValueError, TypeError):
        return None
    if not isinstance(head, dict) or not isinstance(body, dict):
        return None
    return head, body


def read_sheet_info(esch2_path: Path) -> dict[str, Any]:
    """Extract the drawing-symbol title, Size/Width/Height attributes from a page file."""
    title = ""
    size = ""
    width: float | None = None
    height: float | None = None
    for raw_line in esch2_path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = _record_parts(raw_line)
        if parts is None:
            continue
        head, body = parts
        rec_type = str(head.get("type") or "")
        if rec_type == "META":
            candidate = str(body.get("title") or "")
            if candidate and (body.get("docType") == 20 or candidate.startswith(("Drawing-Symbol", "Sheet-Symbol"))):
                title = candidate
        elif rec_type == "ATTR":
            key = str(body.get("key") or "")
            value = body.get("value")
            if value in (None, ""):
                continue
            if key == "Size":
                size = str(value).strip()
            elif key == "Width":
                try:
                    width = float(value)
                except (TypeError, ValueError):
                    pass
            elif key == "Height":
                try:
                    height = float(value)
                except (TypeError, ValueError):
                    pass
    return {"title": title, "size": size, "width": width, "height": height}


def _approx_rect(a: Rect, b: Rect, tol: float = _BOUND_TOLERANCE) -> bool:
    return all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b, strict=True))


def page_esch2_path(proj_dir: Path, page_name: str) -> Path | None:
    sch_dir = proj_dir / "sch"
    if not sch_dir.is_dir():
        return None
    matches = sorted(p for p in sch_dir.rglob("*.esch2") if p.stem == page_name)
    return matches[0] if matches else None


def _escape_json_string(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)[1:-1]


def find_page_size_issues(
    proj_dir: Path,
    page_names: Sequence[str],
    sheet_size: str,
) -> list[str]:
    """Return strict layout/template mismatches for each used page (empty list = OK)."""
    want = sheet_size.upper()
    spec = SHEET_SPECS.get(want)
    issues: list[str] = []
    if spec is None:
        return [f"不支持的图纸尺寸 {sheet_size!r}（仅支持 {sorted(SHEET_SPECS)}）"]
    for page_name in page_names:
        path = page_esch2_path(proj_dir, page_name)
        if path is None:
            issues.append(f"{page_name}: 未找到对应的 .esch2 图页文件")
            continue
        info = read_sheet_info(path)
        title = str(info.get("title") or "")
        accepted_titles = {spec["template_title"], f"Sheet-Symbol_{want}"}
        if title not in accepted_titles:
            issues.append(
                f"{page_name}: 图页模板标题为 {title!r}，与请求图纸 {want} "
                f"（应为 {spec['template_title']!r}）不一致"
            )
        if info.get("size") and str(info["size"]).upper() != want:
            issues.append(
                f"{page_name}: Size 属性为 {info['size']!r}，与请求图纸 {want} 不一致"
            )
        width, height = info.get("width"), info.get("height")
        if width is None or height is None:
            issues.append(f"{page_name}: 缺少 Width/Height 图幅属性，无法证明图纸尺寸为 {want}")
        elif abs(float(width) - float(spec["width"])) > _DIM_TOLERANCE or abs(
            float(height) - float(spec["height"])
        ) > _DIM_TOLERANCE:
            issues.append(
                f"{page_name}: 图幅 {float(width):g}x{float(height):g} 与请求图纸 {want} "
                f"（{spec['width']:g}x{spec['height']:g}）不一致"
            )
        bounds, _title_blocks = extract_sheet_bounds_from_esch2(path)
        if not _approx_rect(bounds, spec["bounds"]):
            issues.append(
                f"{page_name}: 图纸安全区 {bounds} 与请求图纸 {want} 期望 {spec['bounds']} 不一致"
            )
    return issues


def validate_page_sheet_sizes(
    proj_dir: Path,
    page_names: Sequence[str],
    sheet_size: str,
) -> None:
    """Raise ``SYNTH_PAGE_SIZE_MISMATCH`` if any page does not match ``sheet_size``."""
    issues = find_page_size_issues(proj_dir, page_names, sheet_size)
    if issues:
        raise EdaCliError(
            "图页模板/尺寸校验失败，已按防静默降级策略拒绝合成: " + "; ".join(issues),
            code="SYNTH_PAGE_SIZE_MISMATCH",
            details=issues,
        )


def sanitize_esch2_text_records(proj_dir: Path) -> list[Path]:
    """Inject required ``strikeout:null`` into TEXT records that EasyEDA's API omitted.

    ``eda.sch_PrimitiveText.create`` saves TEXT records without the schema-required ``strikeout``
    field in JLCEDA Pro v4.1.128, which makes ``format validate`` fail. Insert only the missing
    field in-place (preserving record ordering, UTF-8 encoding and CRLF/LF line endings).
    """
    patched: list[Path] = []
    sch_dir = proj_dir / "sch"
    if not sch_dir.is_dir():
        return patched
    for path in sorted(sch_dir.rglob("*.esch2")):
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.split(newline)
        changed = False
        for idx, line in enumerate(lines):
            if '"type":"TEXT"' not in line or "||" not in line:
                continue
            parts = _record_parts(line)
            if parts is None:
                continue
            head, body = parts
            if str(head.get("type") or "") != "TEXT" or "strikeout" in body:
                continue
            body_end = line.rfind("}")
            if body_end < 0:
                continue
            lines[idx] = line[:body_end] + ',"strikeout":null' + line[body_end:]
            changed = True
        if changed:
            path.write_bytes(newline.join(lines).encode("utf-8"))
            patched.append(path)
    return patched


def _clone_page_bytes(
    template_bytes: bytes,
    *,
    new_uuid: str,
    title: str,
    z_index: int,
    page_no: int,
) -> bytes:
    """Clone a template page, changing only DOCHEAD uuid, page META, @Page Name and @Page No."""
    text = template_bytes.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    changed = {"dochead": False, "page_meta": False, "page_name": False, "page_no": False}
    title_escaped = _escape_json_string(title)

    def _replace_title(_m: re.Match[str]) -> str:
        return f'"title":"{title_escaped}"'

    def _replace_page_name(_m: re.Match[str]) -> str:
        return f'"value":"{title_escaped}"'

    for idx, line in enumerate(lines):
        if '"type":"DOCHEAD"' in line and '"docType":"SCH_PAGE"' in line:
            updated, count = re.subn(
                r'"uuid":"[0-9a-fA-F]{16}"', f'"uuid":"{new_uuid}"', line, count=1
            )
            if count:
                lines[idx] = updated
                changed["dochead"] = True
        elif '"type":"META"' in line and '"schematic":' in line:
            updated, c1 = re.subn(r'"title":"[^"]*"', _replace_title, line, count=1)
            updated, c2 = re.subn(r'"zIndex":\d+', f'"zIndex":{z_index}', updated, count=1)
            if c1 and c2:
                lines[idx] = updated
                changed["page_meta"] = True
        elif '"key":"@Page Name"' in line:
            updated, count = re.subn(r'"value":"[^"]*"', _replace_page_name, line, count=1)
            if count:
                lines[idx] = updated
                changed["page_name"] = True
        elif '"key":"@Page No"' in line:
            updated, count = re.subn(r'"value":"[^"]*"', f'"value":"{page_no}"', line, count=1)
            if count:
                lines[idx] = updated
                changed["page_no"] = True

    missing = [key for key, ok in changed.items() if not ok]
    if missing:
        raise EdaCliError(
            f"模板图页结构不符合预期，无法克隆（缺少记录: {missing}）。",
            code="SYNTH_TEMPLATE_INVALID",
            details=missing,
        )
    return newline.join(lines).encode("utf-8")


def _find_template_page(proj_dir: Path) -> Path:
    preferred = sorted((proj_dir / "sch").rglob("P1.esch2"))
    if preferred:
        return preferred[0]
    any_page = sorted((proj_dir / "sch").rglob("*.esch2"))
    if any_page:
        return any_page[0]
    raise EdaCliError(
        f"模板工程中未找到任何 .esch2 图页文件: {proj_dir}",
        code="SYNTH_TEMPLATE_MISSING",
    )


def _find_project_index(proj_dir: Path) -> Path:
    indexes = sorted(proj_dir.glob("*.eprj3"))
    if not indexes:
        raise EdaCliError(
            f"模板工程中未找到 .eprj3 索引文件: {proj_dir}",
            code="SYNTH_TEMPLATE_MISSING",
        )
    return indexes[0]


def rename_sheet_page(
    proj_dir: Path,
    *,
    current_name: str,
    new_name: str,
) -> Path:
    """Offline-rename an existing sheet page (title metadata, @Page Name, filename and index)."""
    new_title = new_name.strip()
    if not new_title:
        raise EdaCliError("新图页名称不能为空。", code="SYNTH_TEMPLATE_INVALID")
    old_path = page_esch2_path(proj_dir, current_name)
    if old_path is None:
        raise EdaCliError(
            f"未找到待重命名的图页文件: {current_name}.esch2",
            code="SYNTH_TEMPLATE_INVALID",
        )
    if current_name == new_title:
        return old_path

    raw = old_path.read_bytes()
    text = raw.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    escaped = _escape_json_string(new_title)
    changed = {"page_meta": False, "page_name": False}
    for idx, line in enumerate(lines):
        if '"type":"META"' in line and '"schematic":' in line:
            updated, count = re.subn(
                r'"title":"[^"]*"', lambda _m: f'"title":"{escaped}"', line, count=1
            )
            if count:
                lines[idx] = updated
                changed["page_meta"] = True
        elif '"key":"@Page Name"' in line and '"value":"' in line:
            updated, count = re.subn(
                r'"value":"[^"]*"', lambda _m: f'"value":"{escaped}"', line, count=1
            )
            if count:
                lines[idx] = updated
                changed["page_name"] = True
    if not all(changed.values()):
        raise EdaCliError(
            f"图页 {current_name} 缺少可重命名的 META/@Page Name 记录，无法离线重命名。",
            code="SYNTH_TEMPLATE_INVALID",
            details=changed,
        )

    idx_path = _find_project_index(proj_dir)
    index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    profile = index_data.setdefault("profile", {})
    sheets: dict[str, Any] = profile.setdefault("sheets", {})
    matched = False
    for entry in sheets.values():
        if isinstance(entry, dict) and str(entry.get("title") or "") == current_name:
            entry["title"] = new_title
            matched = True
    if not matched:
        raise EdaCliError(
            f"工程索引 profile.sheets 中未找到图页 {current_name!r}，无法重命名。",
            code="SYNTH_TEMPLATE_INVALID",
        )

    new_path = old_path.with_name(f"{new_title}.esch2")
    if new_path.exists() and new_path.resolve() != old_path.resolve():
        raise EdaCliError(
            f"目标图页文件已存在，拒绝覆盖: {new_path}",
            code="SYNTH_TEMPLATE_INVALID",
        )
    new_path.write_bytes(newline.join(lines).encode("utf-8"))
    if old_path.resolve() != new_path.resolve():
        old_path.unlink()
    idx_path.write_text(json.dumps(index_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return new_path


def seed_sheet_pages(
    proj_dir: Path,
    *,
    sheet_size: str,
    page_names: Sequence[str],
) -> dict[str, str]:
    """Offline-clone packaged template pages and add matching ``profile.sheets`` entries.

    Must run before opening the editor session so EasyEDA discovers the cloned pages directly.
    Returns a mapping of page name -> page UUID for the requested pages.
    """
    want = sheet_size.upper()
    if want not in SHEET_SPECS:
        raise EdaCliError(
            f"不支持的图纸尺寸 {sheet_size!r}（仅支持 {sorted(SHEET_SPECS)}）。",
            code="SYNTH_PAGE_SIZE_MISMATCH",
        )
    if want == "A3":
        raise EdaCliError(
            "当前模板包仅提供 A4 图页模板，A3 图纸缺少可用模板（Drawing-Symbol_A3），"
            "已按防静默降级策略拒绝合成。请改用 A4 或补充 A3 模板后再试。",
            code="SYNTH_PAGE_SIZE_MISMATCH",
        )
    requested = [n.strip() for n in page_names if n and n.strip()]
    if not requested:
        return {}

    template_path = _find_template_page(proj_dir)
    template_bytes = template_path.read_bytes()
    template_info = read_sheet_info(template_path)
    spec = SHEET_SPECS[want]
    if template_info.get("title") != spec["template_title"] or not _approx_rect(
        extract_sheet_bounds_from_esch2(template_path)[0], spec["bounds"]
    ):
        raise EdaCliError(
            f"模板图页 {template_path.name} 不是期望的 {spec['template_title']} "
            f"({spec['width']:g}x{spec['height']:g})，无法用于 {want} 图纸。",
            code="SYNTH_PAGE_SIZE_MISMATCH",
        )

    idx_path = _find_project_index(proj_dir)
    index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    profile = index_data.setdefault("profile", {})
    sheets: dict[str, Any] = profile.setdefault("sheets", {})
    by_title = {str(s.get("title") or ""): str(s.get("uuid") or "") for s in sheets.values()}

    template_entry: dict[str, Any] = next(
        (s for s in sheets.values() if str(s.get("title") or "") == "P1"),
        next(iter(sheets.values()), {}),
    )
    schematic_uuid = str(template_entry.get("schematic_uuid") or "")
    if not schematic_uuid:
        schematics = profile.get("schematics") or {}
        if schematics:
            schematic_uuid = str(next(iter(schematics)))
    if not schematic_uuid:
        raise EdaCliError(
            "模板工程索引缺少 schematic_uuid，无法创建新图页。",
            code="SYNTH_TEMPLATE_INVALID",
        )
    version = str(template_entry.get("version") or "")
    update_time = str(template_entry.get("updateTime") or "")

    existing_z = []
    for s in sheets.values():
        try:
            existing_z.append(int(s.get("zIndex") or 0))
        except (TypeError, ValueError):
            pass
    next_z = max(existing_z, default=0) + 1

    result: dict[str, str] = {}
    for page_name in requested:
        if page_name in by_title and by_title[page_name]:
            result[page_name] = by_title[page_name]
            continue
        new_uuid = secrets.token_hex(8)
        while new_uuid in sheets:
            new_uuid = secrets.token_hex(8)
        new_bytes = _clone_page_bytes(
            template_bytes,
            new_uuid=new_uuid,
            title=page_name,
            z_index=next_z,
            page_no=next_z,
        )
        out_path = template_path.parent / f"{page_name}.esch2"
        out_path.write_bytes(new_bytes)
        sheets[new_uuid] = {
            "uuid": new_uuid,
            "title": page_name,
            "schematic_uuid": schematic_uuid,
            "zIndex": next_z,
            "source": "",
            "version": version,
            "updateTime": update_time,
        }
        by_title[page_name] = new_uuid
        result[page_name] = new_uuid
        next_z += 1

    idx_path.write_text(json.dumps(index_data, ensure_ascii=False, indent=2), encoding="utf-8")
    # Validate every cloned page immediately; never leave a wrong-size page in the project.
    validate_page_sheet_sizes(proj_dir, list(result), want)
    return result
