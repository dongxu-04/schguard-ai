"""Regression tests for real-board bugs discovered during live C3-qian testing.

Covers:
1. Headless `openDocument` missing `activateDocument` / `documentType !== 1` guard (`SCH_DrcUtil: doctype(0)`).
2. Gate 4 `format validate` incremental diff so pre-existing legacy FOOTPRINT errors do not trigger false rollbacks,
   while any new SCH/FOOTPRINT error still fails and rolls back.
3. AES-encrypted datasheet PDF decryption (`pypdf[crypto]`) and clear DependencyError messaging.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from schguard.agent.datasheet import extract_datasheet_excerpts
from schguard.eco import (
    EcoOperation,
    ProjectSnapshot,
    check_format_no_new_errors,
    execute_eco_transaction,
)
from schguard.eco import executor as executor_module
from schguard.eda import (
    DeviceRecord,
    DrcReport,
    EdaClient,
    FormatValidationReport,
    OverlapReport,
    PageIdentity,
    ProjectIdentity,
    SessionHandle,
)
from schguard.eda.client import _DISCOVER_PROJECT_SCOPE_JS

# ---------------------------------------------------------------------------
# 1. Headless activateDocument & doctype(1) guard in EdaClient JS bridges
# ---------------------------------------------------------------------------


def _make_handle() -> SessionHandle:
    return SessionHandle(
        session_id="sess-1",
        project_name="C3-qian",
        headless=True,
        owned_by_cli=True,
        origin="cli",
        identity=ProjectIdentity(
            project_id="proj-1",
            schematic_uuid="sch-1",
            schematic_name="Schematic1",
            page_uuid="page-uuid-1",
            page_name="P1",
            board_name="Board1",
        ),
        pages=[
            PageIdentity(
                schematic_uuid="sch-1",
                schematic_name="Schematic1",
                page_uuid="page-uuid-1",
                page_name="P1",
            )
        ],
    )


def test_discover_scope_js_activates_document_after_open() -> None:
    assert "eda.dmt_EditorControl.openDocument(activePage.pageUuid)" in _DISCOVER_PROJECT_SCOPE_JS
    assert "eda.dmt_EditorControl.activateDocument(tabId)" in _DISCOVER_PROJECT_SCOPE_JS


def test_collect_baseline_and_context_pass_active_page_and_doctype_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    client = EdaClient(executable="fake-lceda-pro")
    handle = _make_handle()

    def fake_invoke(
        session_id: str,
        script: str,
        *,
        args: dict[str, Any] | None = None,
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        calls.append((script, dict(args or {})))
        return {
            "netlist": {"components": {}},
            "drc": [],
            "overlaps": {"pageUuid": "page-uuid-1", "checkedCount": 0, "overlaps": []},
            "pageData": [],
        }

    monkeypatch.setattr(client, "invoke_js", fake_invoke)

    client.collect_baseline(handle)
    client.collect_context_bundle(handle)
    client.restore_document(handle, "page-uuid-1")
    client.add_canvas_wires(handle, segments=[[[0.0, 0.0], [10.0, 0.0]]])

    assert len(calls) == 4
    baseline_js, baseline_args = calls[0]
    context_js, context_args = calls[1]
    restore_js, _ = calls[2]
    wires_js, _ = calls[3]

    assert baseline_args["activePageUuid"] == "page-uuid-1"
    assert context_args["activePageUuid"] == "page-uuid-1"
    for js in (baseline_js, context_js):
        assert "Number(initDoc?.documentType) !== 1" in js
        assert "eda.dmt_EditorControl.activateDocument" in js
    assert "eda.dmt_EditorControl.activateDocument(tabId)" in restore_js
    assert "eda.dmt_EditorControl.activateDocument(tabId)" in wires_js


# ---------------------------------------------------------------------------
# 2. Gate 4 incremental `format validate` diff
# ---------------------------------------------------------------------------


def _legacy_footprint_problem(doc_uuid: str, field: str, line: int) -> dict[str, Any]:
    return {
        "severity": "error",
        "code": "SCHEMA_REQUIRED",
        "field": field,
        "docType": "FOOTPRINT",
        "docUuid": doc_uuid,
        "type": "CANVAS",
        "fileLine": line,
        "offset": line * 100,
    }


def test_check_format_no_new_errors_tolerates_unchanged_legacy_footprint_errors() -> None:
    before = FormatValidationReport(
        ok=False,
        file_path="P1.esch2",
        record_count=7091,
        error_count=2,
        problems=[
            _legacy_footprint_problem("fp-1", "layerBrightness", 1671),
            _legacy_footprint_problem("fp-2", "preferenceConfig", 1932),
        ],
    )
    # After adding a wire, line numbers shift by +5, but exact error signatures are identical.
    after = FormatValidationReport(
        ok=False,
        file_path="P1.esch2",
        record_count=7096,
        error_count=2,
        problems=[
            _legacy_footprint_problem("fp-1", "layerBrightness", 1676),
            _legacy_footprint_problem("fp-2", "preferenceConfig", 1937),
        ],
    )
    ok, detail = check_format_no_new_errors(after, before, file_label="P1.esch2")
    assert ok is True
    assert "新增 0 项" in detail
    assert "SCH 0 错" in detail


def test_check_format_no_new_errors_rejects_new_sch_error_even_if_total_same() -> None:
    before = FormatValidationReport(
        ok=False,
        file_path="P1.esch2",
        record_count=7091,
        error_count=2,
        problems=[
            _legacy_footprint_problem("fp-1", "layerBrightness", 1671),
            _legacy_footprint_problem("fp-2", "preferenceConfig", 1932),
        ],
    )
    after = FormatValidationReport(
        ok=False,
        file_path="P1.esch2",
        record_count=7092,
        error_count=2,
        problems=[
            _legacy_footprint_problem("fp-1", "layerBrightness", 1671),
            {
                "severity": "error",
                "code": "INVALID_REF",
                "field": "parentId",
                "docType": "SCH",
                "docUuid": "sch-1",
                "type": "WIRE",
                "fileLine": 7092,
            },
        ],
    )
    ok, detail = check_format_no_new_errors(after, before, file_label="P1.esch2")
    assert ok is False
    assert "新增 1 项格式错误" in detail
    assert "SCH:INVALID_REF:parentId" in detail


def test_check_format_no_new_errors_rejects_clean_baseline_regression() -> None:
    before = FormatValidationReport(ok=True, file_path="P1.esch2", record_count=100, error_count=0)
    after = FormatValidationReport(
        ok=False,
        file_path="P1.esch2",
        record_count=101,
        error_count=1,
        problems=[{"severity": "error", "code": "BROKEN_JSON", "docType": "SCH"}],
    )
    ok, detail = check_format_no_new_errors(after, before, file_label="P1.esch2")
    assert ok is False
    assert "0 -> 1" in detail


def test_snapshot_baseline_file_returns_backup_copy(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    sch = proj / "sch" / "Schematic1"
    sch.mkdir(parents=True)
    p1 = sch / "P1.esch2"
    p1.write_text("before", encoding="utf-8")

    with ProjectSnapshot(proj) as snap:
        p1.write_text("after", encoding="utf-8")
        base_p1 = snap.baseline_file(p1)
        assert base_p1 is not None
        assert base_p1.read_text(encoding="utf-8") == "before"
        assert snap.baseline_file(sch / "nonexistent.esch2") is None


def test_execute_eco_transaction_commits_with_unchanged_legacy_format_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "legacy_proj"
    sch = proj / "sch" / "Schematic1"
    sch.mkdir(parents=True)
    (proj / "legacy_proj.eprj3").write_text("{}", encoding="utf-8")
    p1 = sch / "P1.esch2"
    p1.write_text("orig-esch2", encoding="utf-8")
    monkeypatch.setattr(
        executor_module,
        "load_esch2_overlays",
        lambda project_dir: [
            {
                "unique_id": "r1",
                "designator": "R1",
                "primitive_id": "prim-r1",
                "page_name": "P1",
                "props": {},
            }
        ],
    )

    base_netlist: dict[str, Any] = {
        "projectId": "p1",
        "components": {
            "r1": {
                "props": {
                    "Unique ID": "r1",
                    "Designator": "R1",
                    "Value": "10kΩ",
                    "Footprint": "0603",
                    "Supplier Part": "C999999",
                    "JLCPCB Part Class": "Extended Part",
                    "Resistance": "10kΩ",
                    "Tolerance": "±1%",
                    "Power(Watts)": "100mW",
                },
                "pinInfoMap": {
                    "1": {"number": "1", "name": "1", "net": "3V3"},
                    "2": {"number": "2", "name": "2", "net": "GND"},
                },
            }
        },
    }

    class _LegacyFormatEda:
        def __init__(self, *, inject_new_sch_error: bool) -> None:
            self.nl = copy.deepcopy(base_netlist)
            self.inject_new_sch_error = inject_new_sch_error

        def collect_baseline(self, handle: SessionHandle, **kwargs: Any) -> tuple[dict[str, Any], DrcReport, OverlapReport]:
            return copy.deepcopy(self.nl), DrcReport(), OverlapReport()

        def get_device_by_lcsc(self, handle: SessionHandle, lcsc_id: str) -> DeviceRecord:
            return DeviceRecord(
                uuid="dev-c25804",
                library_uuid="sys-lib",
                name="0603WAF1002T5E",
                lcsc_id=lcsc_id,
                mpn="0603WAF1002T5E",
                footprint="0603",
                jlc_part_class="Basic Part",
                description="电阻类型:厚膜电阻;阻值:10kΩ;精度:±1%;功率:100mW;工作电压:75V;",
                raw={"Resistance": "10kΩ", "Tolerance": "±1%", "Power(Watts)": "100mW"},
            )

        def replace_component(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
            self.nl["components"]["r1"]["props"]["Supplier Part"] = "C25804"
            self.nl["components"]["r1"]["props"]["JLCPCB Part Class"] = "Basic Part"
            p1.write_text("edited-esch2", encoding="utf-8")
            return {"ok": True}

        def wait_dual_barriers(self, handle: SessionHandle, **kwargs: Any) -> dict[str, Any]:
            return {}

        def get_elements_in_region(self, handle: SessionHandle, **kwargs: Any) -> list[Any]:
            return []

        def close_session(self, session_id: str, destroy: bool = True) -> None:
            return None

        def format_validate(self, path: Path) -> FormatValidationReport:
            content = path.read_text(encoding="utf-8")
            problems = [_legacy_footprint_problem("fp-old", "layerBrightness", 100)]
            if self.inject_new_sch_error and content == "edited-esch2":
                problems.append(
                    {
                        "severity": "error",
                        "code": "SCHEMA_REQUIRED",
                        "field": "parentId",
                        "docType": "SCH",
                        "docUuid": "sch-1",
                        "type": "ATTR",
                    }
                )
            return FormatValidationReport(
                ok=False,
                file_path=str(path),
                record_count=50,
                error_count=len(problems),
                problems=problems,
            )

    handle = SessionHandle(
        session_id="cli-sess",
        project_index=proj / "legacy_proj.eprj3",
        project_dir=proj,
        project_name="legacy_proj",
        headless=True,
        owned_by_cli=True,
        origin="cli",
        identity=ProjectIdentity(project_id="p1", schematic_name="Schematic1", page_name="P1"),
    )
    op = EcoOperation(
        op_id="ECO-01",
        rule_id="R5_BOM_EXTENDED_TO_BASIC",
        action_type="replace_component",
        target_designator="R1",
        params={"lcsc_id": "C25804", "value": "10kΩ", "footprint": "0603"},
    )

    # Case A: unchanged legacy FOOTPRINT error -> Gate 4 PASSES, transaction COMMITTED
    rep_ok = execute_eco_transaction(
        proj,
        operations=[op],
        export_screenshots=False,
        report_dir=tmp_path / "rep_ok",
        client=_LegacyFormatEda(inject_new_sch_error=False),  # type: ignore[arg-type]
        existing_handle=handle,
    )
    assert rep_ok.status == "COMMITTED"
    assert rep_ok.operations[0].status == "APPLIED"
    g4_ok = next(g for g in rep_ok.gates if g.gate_id == "G4_FORMAT_VALIDATE")
    assert g4_ok.passed is True
    assert "新增 0 项" in g4_ok.detail

    # Reset file & Case B: newly introduced SCH error -> Gate 4 FAILS, transaction ROLLED_BACK
    p1.write_text("orig-esch2", encoding="utf-8")
    rep_fail = execute_eco_transaction(
        proj,
        operations=[op],
        export_screenshots=False,
        report_dir=tmp_path / "rep_fail",
        client=_LegacyFormatEda(inject_new_sch_error=True),  # type: ignore[arg-type]
        existing_handle=handle,
    )
    assert rep_fail.status == "ROLLED_BACK"
    g4_fail = next(g for g in rep_fail.gates if g.gate_id == "G4_FORMAT_VALIDATE")
    assert g4_fail.passed is False
    assert "SCH:SCHEMA_REQUIRED:parentId" in g4_fail.detail
    assert p1.read_text(encoding="utf-8") == "orig-esch2"


# ---------------------------------------------------------------------------
# 3. AES-encrypted datasheet PDF decryption (`pypdf[crypto]`)
# ---------------------------------------------------------------------------


def _build_aes_encrypted_pdf(out_path: Path, body_text: str) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
    safe = body_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    # Empty user password + owner password (exact pattern used by LCSC AES-encrypted datasheets like TP4057)
    writer.encrypt(user_password="", owner_password="vendor-owner-lock", algorithm="AES-256")
    with out_path.open("wb") as fh:
        writer.write(fh)


def test_extract_datasheet_excerpts_reads_aes_encrypted_pdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "aes_chip.pdf"
    _build_aes_encrypted_pdf(pdf_path, "Reference Voltage VREF is 1.0 V typical.")

    excerpts = extract_datasheet_excerpts(pdf_path)
    assert len(excerpts) == 1
    page_num, text = excerpts[0]
    assert page_num == 1
    assert "VREF" in text
    assert "1.0 V" in text


def test_extract_datasheet_excerpts_reports_clear_error_on_missing_crypto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pypdf
    from pypdf.errors import DependencyError

    pdf_path = tmp_path / "locked.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\n%%EOF\n")

    class _FakeReader:
        is_encrypted = True

        def __init__(self, _path: str) -> None:
            pass

        def decrypt(self, _pwd: str) -> int:
            raise DependencyError("cryptography>=3.1 is required for AES algorithm")

    monkeypatch.setattr(pypdf, "PdfReader", _FakeReader)
    with pytest.raises(RuntimeError, match="pypdf\\[crypto\\]"):
        extract_datasheet_excerpts(pdf_path)
