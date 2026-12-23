"""Offline tests for Chinese content-summary page titles and offline page renaming."""

from __future__ import annotations

import json
from pathlib import Path

from schguard.synth import (
    MAX_PAGE_TITLE_WIDTH,
    BlockKind,
    BoardSynthesisSpec,
    FunctionalBlockSpec,
    ZoneShelfPacker,
    build_wish_spec_guide,
    display_width,
    page_esch2_path,
    plan_page_titles,
    prepare_blank_project,
    rename_sheet_page,
    sanitize_page_name,
    seed_sheet_pages,
    summarize_page_title,
    validate_page_sheet_sizes,
)
from schguard.synth.blocks import _zone_footprint_for_block


def test_case07_page_titles_are_chinese_content_summaries() -> None:
    spec = BoardSynthesisSpec.model_validate_json(
        Path("examples/case07_stm32f103_minsys_synth/board_spec.json").read_text(encoding="utf-8")
    )
    block_pages = {
        "usbc_in": "P1",
        "ldo_3v3": "P1",
        "reset_btn": "P1",
        "swd_header": "P1",
        "uart_header": "P1",
        "mcu_core": "P2",
    }
    titles = plan_page_titles(spec.blocks, block_pages, ["P1", "P2"])
    assert titles["P1"] == "电源稳压、复位与接口"
    assert titles["P2"] == "STM32F103主控最小系统"
    for title in titles.values():
        assert title not in {"P1", "P2"}
        assert display_width(title) <= MAX_PAGE_TITLE_WIDTH
        assert any("\u4e00" <= ch <= "\u9fff" for ch in title)


def test_case07_offline_zone_plan_packs_into_exactly_two_pages() -> None:
    spec = BoardSynthesisSpec.model_validate_json(
        Path("examples/case07_stm32f103_minsys_synth/board_spec.json").read_text(encoding="utf-8")
    )
    packer = ZoneShelfPacker(sheet_size="A4", initial_page="P1")
    block_pages: dict[str, str] = {}
    for blk in spec.blocks:
        w, h = _zone_footprint_for_block(blk, sheet_size="A4")
        zone = packer.allocate_zone(
            width=w,
            height=h,
            preferred_page=None,
            allow_auto_page=True,
            create_page_fn=lambda req: req,
        )
        block_pages[blk.block_id] = zone.page_name
    assert len(set(block_pages.values())) == 2
    assert block_pages["mcu_core"] == "P2"
    assert {
        "usbc_in",
        "ldo_3v3",
        "reset_btn",
        "swd_header",
        "uart_header",
    } == {bid for bid, pg in block_pages.items() if pg == "P1"}
    titles = plan_page_titles(spec.blocks, block_pages, ["P1", "P2"])
    assert titles["P1"] == "电源稳压、复位与接口"
    assert titles["P2"] == "STM32F103主控最小系统"
    # Coverage: every block's compact category is represented on its page title.
    assert "电源" in titles["P1"] and "复位" in titles["P1"] and "接口" in titles["P1"]
    assert "STM32F103" in titles["P2"]


def test_page_title_compression_never_silently_drops_and_marks_truncation() -> None:
    blocks = [
        FunctionalBlockSpec(block_id="usb", title="USB", kind=BlockKind.USBC_POWER_IN),
        FunctionalBlockSpec(block_id="ldo", title="LDO", kind=BlockKind.LDO_REGULATOR, params={"vout_rail": "3V3"}),
        FunctionalBlockSpec(block_id="btn", title="Reset", kind=BlockKind.BUTTON_BANK, params={"buttons": ["NRST"]}),
        FunctionalBlockSpec(
            block_id="swd", title="SWD", kind=BlockKind.HEADER_IO, params={"signals": ["SWDIO", "SWCLK"]}
        ),
        FunctionalBlockSpec(
            block_id="uart", title="UART", kind=BlockKind.HEADER_IO, params={"signals": ["TX", "RX"]}
        ),
    ]
    title = summarize_page_title(blocks)
    assert title == "电源稳压、复位与接口"
    assert display_width(title) <= MAX_PAGE_TITLE_WIDTH

    many = [
        FunctionalBlockSpec(
            block_id=f"i2c{i}",
            title=f"I2C {i}",
            title_zh=f"外设模块{i}",
            kind=BlockKind.I2C_PERIPHERAL,
        )
        for i in range(12)
    ]
    long_title = summarize_page_title(many)
    assert display_width(long_title) <= MAX_PAGE_TITLE_WIDTH
    assert long_title.endswith("等")


def test_page_title_helpers_override_sanitize_truncate_and_dedupe() -> None:
    blocks = [
        FunctionalBlockSpec(
            block_id="ldo",
            title="LDO",
            kind=BlockKind.LDO_REGULATOR,
            params={"vout_rail": "3V3"},
        ),
        FunctionalBlockSpec(
            block_id="hdr",
            title="Header",
            kind=BlockKind.HEADER_IO,
            title_zh="SWD调试/接口",
            params={"signals": ["3V3", "GND"]},
        ),
    ]
    title = summarize_page_title(blocks)
    assert "3.3V稳压" in title
    assert "SWD调试接口" in title
    assert "/" not in title

    assert sanitize_page_name('电源/输入:*?"<>|\\稳压') == "电源输入稳压"
    assert sanitize_page_name("   ") == "原理图页"
    long = sanitize_page_name("超长页面名称" * 10)
    assert display_width(long) <= MAX_PAGE_TITLE_WIDTH

    # Two pages with the same content get unique deterministic titles.
    dup = plan_page_titles(
        [
            FunctionalBlockSpec(
                block_id="a", title="A", kind=BlockKind.LDO_REGULATOR, params={"vout_rail": "3V3"}
            ),
            FunctionalBlockSpec(
                block_id="b", title="B", kind=BlockKind.LDO_REGULATOR, params={"vout_rail": "3V3"}
            ),
        ],
        {"a": "P1", "b": "P2"},
        ["P1", "P2"],
    )
    assert dup["P1"] != dup["P2"]
    assert dup["P2"].endswith("（2）")


def test_rename_existing_page_and_seed_chinese_pages_offline(tmp_path: Path) -> None:
    index = prepare_blank_project(tmp_path / "cn_board", "中文分页测试")
    proj_dir = index.parent
    title1 = "USB-C供电、3.3V稳压"
    title2 = "STM32F103主控最小系统"
    title3 = "UART串口接口"

    renamed = rename_sheet_page(proj_dir, current_name="P1", new_name=title1)
    assert renamed.name == f"{title1}.esch2"
    assert page_esch2_path(proj_dir, "P1") is None
    assert page_esch2_path(proj_dir, title1) == renamed

    seeded = seed_sheet_pages(proj_dir, sheet_size="A4", page_names=[title2, title3])
    assert set(seeded) == {title2, title3}
    validate_page_sheet_sizes(proj_dir, [title1, title2, title3], "A4")

    index_data = json.loads(index.read_text(encoding="utf-8"))
    sheets_by_title = {str(v["title"]): v for v in index_data["profile"]["sheets"].values()}
    assert {title1, title2, title3} <= set(sheets_by_title)
    assert sheets_by_title[title1]["zIndex"] == 1
    assert sheets_by_title[title2]["zIndex"] == 2
    assert sheets_by_title[title3]["zIndex"] == 3

    for title in (title1, title2, title3):
        path = page_esch2_path(proj_dir, title)
        assert path is not None
        text = path.read_text(encoding="utf-8")
        assert f'"title":"{title}"' in text
        assert f'"value":"{title}"' in text


def test_wish_spec_guide_uses_auto_page_naming_hint() -> None:
    guide = build_wish_spec_guide()
    assert '"page_hint": ""' in guide
    assert "自动生成中文页名" in guide
