"""Deterministic Chinese page-title summaries derived from the blocks placed on each sheet."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence

from .preflight import MCU_FAMILY_BY_PART
from .spec import BlockKind, FunctionalBlockSpec

# The A4 title block's `@Page Name` cell is 190 units wide at font size 15 (~12 CJK glyphs).
# Using display columns (ASCII=1, CJK/full-width=2) keeps every generated page name readable
# inside both the EasyEDA page tab and the title block without overflowing the cell.
MAX_PAGE_TITLE_WIDTH = 24
_FORBIDDEN_CHARS = set('\\/:*?"<>|\r\n\t\x00')
_FALLBACK_TITLE = "原理图页"

_RAIL_SHORT = {
    "3V3": "3.3V",
    "3.3V": "3.3V",
    "5V": "5V",
    "VBUS": "5V",
    "12V": "12V",
    "24V": "24V",
}


def display_width(text: str) -> int:
    """Return terminal/title-block display width (full-width chars count as 2)."""
    width = 0
    for ch in text:
        if unicodedata.east_asian_width(ch) in {"W", "F"}:
            width += 2
        else:
            width += 1
    return width


def _truncate_to_width(text: str, max_width: int) -> str:
    if display_width(text) <= max_width:
        return text
    if max_width <= 2:
        return "图"
    out: list[str] = []
    used = 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1
        if used + w > max_width - 2:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip(" 、，,;；") + "等"


def sanitize_page_name(name: str, *, max_width: int = MAX_PAGE_TITLE_WIDTH) -> str:
    """Make a page title safe for EasyEDA sheet titles and cross-platform `.esch2` filenames."""
    cleaned = "".join(
        ch for ch in (name or "").strip() if ch not in _FORBIDDEN_CHARS and ord(ch) >= 32
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = _FALLBACK_TITLE
    cleaned = _truncate_to_width(cleaned, max_width)
    cleaned = cleaned.strip(" .")
    return cleaned or _FALLBACK_TITLE


def _rail_label(rail: str) -> str:
    raw = (rail or "").strip()
    if not raw:
        return ""
    return _RAIL_SHORT.get(raw.upper(), raw)


def _signals_of(block: FunctionalBlockSpec) -> set[str]:
    raw = block.params.get("signals")
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(item).strip().upper() for item in raw if str(item).strip()}


def _block_tag(block: FunctionalBlockSpec) -> str:
    """Return a concise Chinese purpose tag for one functional block."""
    explicit = (block.title_zh or "").strip()
    if explicit:
        return explicit

    kind = block.kind
    params = block.params
    if kind == BlockKind.USBC_POWER_IN:
        return "USB-C供电"
    if kind == BlockKind.LDO_REGULATOR:
        rail = _rail_label(str(params.get("vout_rail") or ""))
        return f"{rail}稳压" if rail else "LDO稳压"
    if kind == BlockKind.BUCK_REGULATOR:
        rail = _rail_label(str(params.get("vout_rail") or ""))
        return f"{rail}降压" if rail else "Buck降压"
    if kind == BlockKind.MCU_CORE:
        family = str(params.get("mcu_family") or "").strip()
        if not family:
            family = MCU_FAMILY_BY_PART.get((block.primary_lcsc or "").strip().upper(), "")
        family = family or "MCU"
        return f"{family}主控最小系统"
    if kind == BlockKind.USB_UART_BRIDGE:
        return "USB转串口"
    if kind == BlockKind.I2C_PERIPHERAL:
        return "I2C外设"
    if kind == BlockKind.GENERIC_IC_MODULE:
        return "通用IC模块"
    if kind == BlockKind.HEADER_IO:
        signals = _signals_of(block)
        hint = f"{block.block_id} {block.title}".upper()
        if any("SWD" in s for s in signals) or {"SWCLK", "SWDIO", "SWIO"} & signals or "SWD" in hint:
            return "SWD调试接口"
        if any("UART" in s for s in signals) or {"TX", "RX"} <= signals or "UART" in hint:
            return "UART串口接口"
        if any("I2C" in s or s.startswith(("SCL", "SDA")) for s in signals) or "I2C" in hint:
            return "I2C接口"
        return "信号排针"
    if kind == BlockKind.LIION_CHARGER:
        return "锂电池充电"
    if kind == BlockKind.MOSFET_DRIVER:
        return "MOSFET驱动"
    if kind == BlockKind.BUTTON_BANK:
        buttons = params.get("buttons")
        nets: set[str] = set()
        if isinstance(buttons, list):
            for b in buttons:
                if isinstance(b, dict) and b.get("signal_net"):
                    nets.add(str(b["signal_net"]).strip().upper())
        if params.get("signal_net"):
            nets.add(str(params["signal_net"]).strip().upper())
        hint = f"{block.block_id} {block.title} {' '.join(nets)}".upper()
        if "NRST" in hint or "RESET" in hint or "复位" in hint:
            return "复位按键"
        return "按键输入"
    if kind == BlockKind.CUSTOM_SUBCIRCUIT:
        return "自定义子电路"
    return block.display_title


def _compact_page_labels(blocks: Sequence[FunctionalBlockSpec]) -> list[str]:
    """Compress multi-block pages into category labels that cover every block on the page."""
    power_kinds = {
        BlockKind.USBC_POWER_IN,
        BlockKind.LDO_REGULATOR,
        BlockKind.BUCK_REGULATOR,
    }
    labels: list[str] = []
    seen: set[str] = set()
    for block in blocks:
        kind = block.kind
        if kind in power_kinds:
            key, label = "power", "电源稳压"
        elif kind == BlockKind.BUTTON_BANK:
            if "复位" in _block_tag(block):
                key, label = "reset", "复位"
            else:
                key, label = "button", "按键"
        elif kind == BlockKind.HEADER_IO:
            key, label = "header", "接口"
        elif kind == BlockKind.MCU_CORE:
            key, label = "mcu", _block_tag(block)
        else:
            tag = _block_tag(block)
            key, label = f"other:{tag}", tag
        if key not in seen:
            seen.add(key)
            labels.append(label)
    return labels


def summarize_page_title(
    blocks: Sequence[FunctionalBlockSpec],
    *,
    max_width: int = MAX_PAGE_TITLE_WIDTH,
) -> str:
    """Summarize the actual blocks on one page as a concise Chinese page title."""
    tags: list[str] = []
    for block in blocks:
        tag = sanitize_page_name(_block_tag(block), max_width=max_width)
        if tag and tag not in tags:
            tags.append(tag)
    if not tags:
        return _FALLBACK_TITLE
    full = "、".join(tags)
    if len(tags) <= 2:
        return sanitize_page_name(full, max_width=max_width)
    if display_width(full) <= max_width:
        return sanitize_page_name(full, max_width=max_width)
    compact = _compact_page_labels(blocks)
    if len(compact) >= 3:
        compact_text = "、".join(compact[:-1]) + "与" + compact[-1]
    else:
        compact_text = "、".join(compact)
    return sanitize_page_name(compact_text or full, max_width=max_width)


def _unique_title(base: str, used: set[str], *, max_width: int = MAX_PAGE_TITLE_WIDTH) -> str:
    if base not in used:
        used.add(base)
        return base
    idx = 2
    while True:
        suffix = f"（{idx}）"
        suffix_w = display_width(suffix)
        candidate = _truncate_to_width(base, max(2, max_width - suffix_w)) + suffix
        candidate = sanitize_page_name(candidate, max_width=max_width)
        if candidate not in used:
            used.add(candidate)
            return candidate
        idx += 1


def plan_page_titles(
    blocks: Sequence[FunctionalBlockSpec],
    block_pages: Mapping[str, str],
    page_order: Sequence[str],
    *,
    max_width: int = MAX_PAGE_TITLE_WIDTH,
) -> dict[str, str]:
    """Map temporary logical page keys (P1/P2/...) to unique Chinese content-summary titles."""
    by_page: dict[str, list[FunctionalBlockSpec]] = {key: [] for key in page_order}
    for blk in blocks:
        key = block_pages.get(blk.block_id)
        if key is not None:
            by_page.setdefault(key, []).append(blk)
    used: set[str] = set()
    result: dict[str, str] = {}
    for key in page_order:
        title = summarize_page_title(by_page.get(key) or [], max_width=max_width)
        result[key] = _unique_title(title, used, max_width=max_width)
    return result


__all__ = [
    "MAX_PAGE_TITLE_WIDTH",
    "display_width",
    "plan_page_titles",
    "sanitize_page_name",
    "summarize_page_title",
]
