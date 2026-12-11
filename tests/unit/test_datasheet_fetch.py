"""Offline unit tests for 3-tier datasheet resolution, LCSC PDF fetching, caching, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from schguard.cli import app
from schguard.core import (
    ComponentIR,
    PinConnection,
    SchematicIR,
    build_datasheet_filename,
    build_schematic_context,
    collect_datasheet_targets,
    fetch_datasheet_by_lcsc,
    fetch_datasheets_batch,
    find_cached_datasheet,
    is_direct_pdf_url,
    is_valid_pdf_file,
    list_cached_datasheets,
    normalize_lcsc_id,
)

_SAMPLE_PDF = b"%PDF-1.6\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def test_normalize_lcsc_id_and_filename() -> None:
    assert normalize_lcsc_id(" c511310 ") == "C511310"
    assert normalize_lcsc_id("C8734") == "C8734"
    assert normalize_lcsc_id("not_lcsc") == ""
    assert normalize_lcsc_id("C12") == ""
    assert normalize_lcsc_id("") == ""

    assert build_datasheet_filename("c511310", "MCP73871T-2CCI/ML") == "C511310_MCP73871T-2CCI_ML.pdf"
    assert build_datasheet_filename("C8734", "") == "C8734.pdf"
    assert build_datasheet_filename("C8734", "C8734") == "C8734.pdf"


def test_is_direct_pdf_url_guardrails() -> None:
    assert is_direct_pdf_url("https://www.ti.com/cn/lit/ds/symlink/opa171.pdf")
    assert is_direct_pdf_url(
        "https://datasheet.lcsc.com/datasheet/pdf/abcd1234.pdf?productCode=C511310"
    )
    assert is_direct_pdf_url("https://datasheet.lcsc.com/datasheet/pdf/rawtoken")

    assert not is_direct_pdf_url(
        "https://item.szlcsc.com/datasheet/MCP73871T-2CCI%252FML/525757.html"
    )
    assert not is_direct_pdf_url("https://example.com/datasheet.html")
    assert not is_direct_pdf_url("file:///tmp/test.pdf")
    assert not is_direct_pdf_url("")


def test_three_tier_precedence_local_cache_offline(tmp_path: Path) -> None:
    local_dir = tmp_path / "proj"
    cache_dir = tmp_path / "cache"
    out_dir = tmp_path / "out"
    local_dir.mkdir()
    cache_dir.mkdir()

    local_pdf = local_dir / "MCP73871_manual.pdf"
    local_pdf.write_bytes(_SAMPLE_PDF)
    cached_pdf = cache_dir / "C511310_MCP73871.pdf"
    cached_pdf.write_bytes(_SAMPLE_PDF)

    called_urls: list[str] = []

    def _boom_handler(req: httpx.Request) -> httpx.Response:
        called_urls.append(str(req.url))
        raise AssertionError("Remote network should not be called on local/cache/offline hit")

    with httpx.Client(transport=httpx.MockTransport(_boom_handler)) as client:
        # Tier 1: local project hit beats global cache
        r_local = fetch_datasheet_by_lcsc(
            "C511310",
            mpn="MCP73871T-2CCI/ML",
            local_paths=[local_pdf],
            cache_dir=cache_dir,
            client=client,
        )
        assert r_local.status == "local_hit"
        assert r_local.source == "local_project"
        assert Path(r_local.path) == local_pdf

        # Tier 2: global cache hit + copy to out_dir
        r_cache = fetch_datasheet_by_lcsc(
            "C511310",
            mpn="MCP73871T-2CCI/ML",
            local_paths=[],
            cache_dir=cache_dir,
            out_dir=out_dir,
            client=client,
        )
        assert r_cache.status == "cache_hit"
        assert r_cache.source == "global_cache"
        assert Path(r_cache.path) == out_dir / cached_pdf.name
        assert (out_dir / cached_pdf.name).is_file()

        # Offline missing -> never calls remote
        r_off = fetch_datasheet_by_lcsc(
            "C19271988",
            cache_dir=cache_dir,
            offline=True,
            client=client,
        )
        assert r_off.status == "missing_offline"

    assert called_urls == []


def test_channel_a_direct_pdf_hint_skips_lcsc_api(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    seen: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.host == "www.ti.com":
            return httpx.Response(200, content=_SAMPLE_PDF, headers={"content-type": "application/pdf"})
        raise AssertionError(f"Unexpected call to {req.url}")

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        res = fetch_datasheet_by_lcsc(
            "C529553",
            mpn="OPA4171AIPWR",
            direct_url_hint="https://www.ti.com/cn/lit/ds/symlink/opa171.pdf",
            cache_dir=cache_dir,
            client=client,
        )

    assert res.status == "downloaded"
    assert res.source == "direct_pdf_hint"
    assert res.size_bytes == len(_SAMPLE_PDF)
    assert Path(res.path).is_file()
    assert is_valid_pdf_file(Path(res.path))
    assert seen == ["https://www.ti.com/cn/lit/ds/symlink/opa171.pdf"]


def test_channel_a_html_wrapper_falls_back_to_lcsc_api_and_caches(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    seen: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.host == "item.szlcsc.com":
            raise AssertionError("HTML wrapper URL must be rejected without fetching")
        if req.url.host == "wmsc.lcsc.com":
            assert req.url.params.get("productCode") == "C511310"
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "msg": None,
                    "result": {
                        "productCode": "C511310",
                        "productModel": "MCP73871T-2CCI/ML",
                        "pdfUrl": "https://datasheet.lcsc.com/datasheet/pdf/mockhash.pdf?productCode=C511310",
                    },
                },
            )
        if req.url.host == "datasheet.lcsc.com":
            return httpx.Response(200, content=_SAMPLE_PDF, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        res1 = fetch_datasheet_by_lcsc(
            "C511310",
            direct_url_hint="https://item.szlcsc.com/datasheet/MCP73871T-2CCI%252FML/525757.html",
            cache_dir=cache_dir,
            client=client,
        )
        assert res1.status == "downloaded"
        assert res1.source == "lcsc_api"
        assert res1.mpn == "MCP73871T-2CCI/ML"
        assert Path(res1.path).name == "C511310_MCP73871T-2CCI_ML.pdf"
        assert find_cached_datasheet("C511310", cache_dir=cache_dir) == Path(res1.path)

        # Second fetch must hit global cache with zero additional HTTP calls
        calls_before = len(seen)
        res2 = fetch_datasheet_by_lcsc("C511310", cache_dir=cache_dir, client=client)
        assert res2.status == "cache_hit"
        assert res2.mpn == "MCP73871T-2CCI_ML"
        assert len(seen) == calls_before

    listed = list_cached_datasheets(cache_dir)
    assert len(listed) == 1
    assert listed[0]["lcsc_id"] == "C511310"
    assert listed[0]["mpn"] == "MCP73871T-2CCI_ML"


def test_fail_closed_non_pdf_oversize_and_waf(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"

    # 1. HTML body disguised at a .pdf URL -> must reject & clean temp files
    def _html_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "wmsc.lcsc.com":
            return httpx.Response(
                200,
                json={"code": 200, "result": {"pdfUrl": "https://cdn.example.com/fake.pdf"}},
            )
        return httpx.Response(200, content=b"<html><body>Access Denied</body></html>")

    with httpx.Client(transport=httpx.MockTransport(_html_handler)) as client:
        r_html = fetch_datasheet_by_lcsc("C111111", cache_dir=cache_dir, client=client)
        assert r_html.status == "failed"
        assert "%PDF-" in r_html.error
    assert list(cache_dir.glob("*")) == []

    # 2. Oversized stream -> abort & clean temp files
    def _big_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"%PDF-1.7\n" + b"A" * 512)

    with httpx.Client(transport=httpx.MockTransport(_big_handler)) as client:
        r_big = fetch_datasheet_by_lcsc(
            "C222222",
            direct_url_hint="https://cdn.example.com/huge.pdf",
            cache_dir=cache_dir,
            max_bytes=128,
            client=client,
        )
        assert r_big.status == "failed"
        assert "上限" in r_big.error
    assert list(cache_dir.glob("*")) == []

    # 3. WAF HTTP 405 / rate-limit HTTP 429 -> fail closed cleanly
    def _waf_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(405, text="Method Not Allowed")

    with httpx.Client(transport=httpx.MockTransport(_waf_handler)) as client:
        r_waf = fetch_datasheet_by_lcsc("C333333", cache_dir=cache_dir, client=client)
        assert r_waf.status == "failed"
        assert "405" in r_waf.error


def _make_sample_ir() -> SchematicIR:
    return SchematicIR(
        project_name="DemoBoard",
        schematic_name="Main",
        page_name="P1",
        components=[
            ComponentIR(unique_id="1", designator="U1", name="STM32F103C8T6", mpn="STM32F103C8T6", lcsc_id="C8734"),
            ComponentIR(
                unique_id="2",
                designator="LDO1",
                name="ME6211C33M5G-N",
                mpn="ME6211C33M5G-N",
                lcsc_id="C82942",
                description="线性稳压器 LDO 3.3V",
            ),
            ComponentIR(
                unique_id="3",
                designator="U6",
                name="GAQY212GSX",
                mpn="GAQY212GSX",
                lcsc_id="C19271988",
                description="PhotoMOS 固态继电器光耦",
            ),
            ComponentIR(
                unique_id="4",
                designator="U7",
                name="GAQY212GSX",
                mpn="GAQY212GSX",
                lcsc_id="C19271988",
                description="PhotoMOS 固态继电器光耦",
            ),
            ComponentIR(
                unique_id="5",
                designator="U10",
                name="6P_Header",
                mpn="PZ254V-11-06P",
                lcsc_id="C40877",
                description="2.54mm 排针连接器",
            ),
            ComponentIR(unique_id="6", designator="R1", value="10k", lcsc_id="C25804"),
            ComponentIR(unique_id="7", designator="C1", value="100nF", lcsc_id="C14663"),
            ComponentIR(unique_id="8", designator="Q1", name="AO3400A", mpn="AO3400A", lcsc_id="C20917"),
            ComponentIR(unique_id="9", designator="TP1", name="TESTPOINT", description="测试点", lcsc_id="C99999"),
            ComponentIR(
                unique_id="10",
                designator="U7_RCA",
                name="AV-210-WR",
                mpn="AV-210-WR",
                lcsc_id="C53431212",
                description="双层RCA(AV)莲花接口左白右红",
            ),
            ComponentIR(
                unique_id="11",
                designator="U14",
                name="ESD03V32D-LC",
                mpn="ESD03V32D-LC",
                lcsc_id="C19829560",
                description="双向TVS 反向截止电压(Vrwm):3.3V 最大钳位电压:16V",
                pins={
                    "1": PinConnection(number="1", name="K", net="GND"),
                    "2": PinConnection(number="2", name="A", net="SIG1"),
                },
            ),
        ],
        nets={},
    )


def test_collect_datasheet_targets_ic_only_filtering_and_dedup() -> None:
    ir = _make_sample_ir()
    ic_targets = collect_datasheet_targets(ir, ic_only=True)
    by_id = {t.lcsc_id: t for t in ic_targets}
    assert set(by_id.keys()) == {"C8734", "C82942", "C19271988"}
    assert by_id["C19271988"].designators == ["U6", "U7"]

    all_targets = collect_datasheet_targets(ir, ic_only=False)
    all_ids = {t.lcsc_id for t in all_targets}
    assert {
        "C8734",
        "C82942",
        "C19271988",
        "C40877",
        "C25804",
        "C14663",
        "C20917",
        "C99999",
        "C53431212",
        "C19829560",
    } == all_ids


def test_context_pack_three_tier_datasheets_offline_and_opt_in_fetch(tmp_path: Path) -> None:
    proj_dir = tmp_path / "board_proj"
    cache_dir = tmp_path / "global_cache"
    proj_dir.mkdir()
    cache_dir.mkdir()

    # Local project has STM32F103 PDF; global cache has ME6211 (C82942); C19271988 is missing
    (proj_dir / "STM32F103C8T6_datasheet.pdf").write_bytes(_SAMPLE_PDF)
    (cache_dir / "C82942_ME6211C33M5G-N.pdf").write_bytes(_SAMPLE_PDF)
    ir = _make_sample_ir()

    # Default offline: zero network calls, cached_datasheets has C82942, missing has C19271988
    pack_offline = build_schematic_context(
        ir,
        source_path=proj_dir,
        datasheet_cache_dir=cache_dir,
        fetch_datasheets=False,
    )
    assert len(pack_offline.local_datasheets) == 1
    assert set(pack_offline.cached_datasheets.keys()) == {"C82942"}
    assert [m["lcsc_id"] for m in pack_offline.missing_ic_datasheets] == ["C19271988"]
    assert pack_offline.missing_ic_datasheets[0]["designators"] == ["U6", "U7"]

    # Opt-in fetch_datasheets=True with mocked HTTP transport downloads C19271988 into cache
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "wmsc.lcsc.com":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "productCode": "C19271988",
                        "productModel": "GAQY212GSX",
                        "pdfUrl": "https://datasheet.lcsc.com/datasheet/pdf/gaqy212.pdf",
                    },
                },
            )
        if req.url.host == "datasheet.lcsc.com":
            return httpx.Response(200, content=_SAMPLE_PDF)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        pack_fetched = build_schematic_context(
            ir,
            source_path=proj_dir,
            datasheet_cache_dir=cache_dir,
            fetch_datasheets=True,
            http_client=client,
        )
    assert set(pack_fetched.cached_datasheets.keys()) == {"C82942", "C19271988"}
    assert pack_fetched.missing_ic_datasheets == []
    assert Path(pack_fetched.cached_datasheets["C19271988"]).is_file()


def test_cli_datasheet_fetch_and_cache_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cli_cache"
    runner = CliRunner()

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "wmsc.lcsc.com":
            cid = req.url.params.get("productCode", "")
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "productCode": cid,
                        "productModel": "MCP73871T-2CCI/ML",
                        "pdfUrl": f"https://datasheet.lcsc.com/datasheet/pdf/{cid}.pdf",
                    },
                },
            )
        if req.url.host == "datasheet.lcsc.com":
            return httpx.Response(200, content=_SAMPLE_PDF)
        return httpx.Response(404)

    real_batch = fetch_datasheets_batch

    def _mocked_batch(targets, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
            kwargs["client"] = client
            kwargs["delay_s"] = 0.0
            return real_batch(targets, **kwargs)

    monkeypatch.setattr("schguard.cli.fetch_datasheets_batch", _mocked_batch)

    res_fetch = runner.invoke(
        app,
        ["datasheet", "fetch", "C511310", "--cache-dir", str(cache_dir), "--json"],
    )
    assert res_fetch.exit_code == 0, res_fetch.output
    data_fetch = json.loads(res_fetch.output)
    assert data_fetch["downloaded"] == 1
    assert data_fetch["results"][0]["status"] == "downloaded"

    res_cache = runner.invoke(
        app,
        ["datasheet", "cache", "--cache-dir", str(cache_dir), "--json"],
    )
    assert res_cache.exit_code == 0, res_cache.output
    data_cache = json.loads(res_cache.output)
    assert data_cache["count"] == 1
    assert data_cache["items"][0]["lcsc_id"] == "C511310"
