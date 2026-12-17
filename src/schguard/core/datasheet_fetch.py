"""3-tier on-demand chip datasheet resolver, polite LCSC PDF fetcher, and global cache."""

from __future__ import annotations

import os
import re
import shutil
import time
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from schguard import __version__

from .ir import ComponentIR, SchematicIR

CACHE_ENV_VAR = "SCHGUARD_DATASHEET_CACHE"
LCSC_PRODUCT_DETAIL_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail"
DEFAULT_MAX_PDF_BYTES = 30 * 1024 * 1024  # 30 MB hard cap


def _user_agent() -> str:
    """Name and version this package introduces itself with when it fetches a datasheet.

    The version is the one recorded when the package was installed; when the source is run
    without having been installed, it is the one written in the source.
    """
    try:
        installed = installed_version("schguard-ai")
    except PackageNotFoundError:
        installed = __version__
    return f"SchGuard-AI/{installed} (+https://github.com/dongxuw40-alt/schguard-ai)"


DEFAULT_HTTP_HEADERS: dict[str, str] = {
    "User-Agent": _user_agent(),
    "Accept": "application/pdf,application/json,*/*",
}

_LCSC_ID_RE = re.compile(r"^C\d{3,}$", re.IGNORECASE)
_HTML_EXT_RE = re.compile(r"\.(?:html?|php|aspx?|jsp)$", re.IGNORECASE)
_KEY_IC_DES_RE = re.compile(r"^(?:U|IC|REG|MCU|LDO|OK|OP|ISO|VR|PMU)(?:\d+|_|$)", re.IGNORECASE)
_EXCLUDED_DES_RE = re.compile(
    r"^(?:R|C|L|FB|LED|DS|J|P|CN|CON|H|MH|TP|MK|FID|SW|KEY|F|BT|BAT|Y|X|XTAL|LS|BZ|D|TVS|ESD|ZD|CR)(?:\d+|_|$)",
    re.IGNORECASE,
)
_MECHANICAL_OR_PASSIVE_KEYWORDS: tuple[str, ...] = (
    "排针",
    "排母",
    "连接器",
    "插座",
    "母座",
    "公座",
    "卡槽",
    "卡座",
    "电池座",
    "接线端子",
    "端子",
    "wafer",
    "pin header",
    "female header",
    "socket",
    "holder",
    "terminal block",
    "开关",
    "switch",
    "保险丝",
    "fuse",
    "晶振",
    "crystal",
    "蜂鸣器",
    "buzzer",
    "test point",
    "test-point",
    "test_point",
    "测试点",
    "定位孔",
    "mounting hole",
    "莲花接口",
    "莲花座",
    "rca",
    "音频座",
    "耳机座",
    "插孔",
    "jack",
    "天线座",
    "射频座",
    "sma",
    "bnc",
    "sim卡",
    "tf卡",
    "sd卡座",
)
_ACTIVE_IC_KEYWORDS: tuple[str, ...] = (
    "稳压",
    "ldo",
    "dc-dc",
    "dcdc",
    "升压",
    "降压",
    "充电",
    "charger",
    "运放",
    "运算放大器",
    "op amp",
    "op-amp",
    "mcu",
    "单片机",
    "微控制器",
    "adc",
    "dac",
    "光耦",
    "optocoupler",
    "photomos",
    "固态继电器",
    "驱动",
    "driver",
    "rtc",
    "eeprom",
    "flash",
    "收发器",
    "transceiver",
    "隔离",
    "sensor",
    "传感器",
    "comparator",
    "比较器",
    "基准",
    "voltage reference",
    "波形发生",
    "信号发生",
)


class DatasheetTarget(BaseModel):
    """Deduplicated component target for datasheet resolution/fetching."""

    lcsc_id: str
    mpn: str = ""
    designators: list[str] = Field(default_factory=list)
    direct_url_hint: str = ""
    category: str = ""
    page: str = ""


class DatasheetFetchResult(BaseModel):
    """Auditable outcome of resolving or fetching one component datasheet."""

    lcsc_id: str
    mpn: str = ""
    designators: list[str] = Field(default_factory=list)
    status: Literal[
        "local_hit",
        "cache_hit",
        "downloaded",
        "missing_offline",
        "invalid_id",
        "failed",
    ]
    source: str = ""
    path: str = ""
    pdf_url: str = ""
    size_bytes: int = 0
    error: str = ""


def normalize_lcsc_id(raw: str) -> str:
    """Normalize a raw LCSC part number (e.g. ' c511310 ' -> 'C511310'); empty if invalid."""
    cleaned = str(raw or "").strip().upper()
    if not cleaned or not _LCSC_ID_RE.match(cleaned):
        return ""
    return cleaned


def default_datasheet_cache_dir() -> Path:
    """Return the global SchGuard datasheet cache directory (respects SCHGUARD_DATASHEET_CACHE)."""
    override = os.environ.get(CACHE_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cache" / "schguard" / "datasheets"


def _sanitize_filename_part(text: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(text or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return cleaned[:max_len]


def build_datasheet_filename(lcsc_id: str, mpn: str = "") -> str:
    """Build deterministic cache filename '<LCSC_ID>_<MPN>.pdf' (or '<LCSC_ID>.pdf')."""
    cid = normalize_lcsc_id(lcsc_id)
    safe_mpn = _sanitize_filename_part(mpn)
    if safe_mpn and safe_mpn.upper() != cid:
        return f"{cid}_{safe_mpn}.pdf"
    return f"{cid}.pdf"


def is_direct_pdf_url(url: str) -> bool:
    """Return True only for direct HTTP(S) PDF URLs; reject HTML wrappers (e.g. szlcsc .html)."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    path_low = parsed.path.lower()
    if _HTML_EXT_RE.search(path_low):
        return False
    if "item.szlcsc.com" in host and "/datasheet/" in path_low and not path_low.endswith(".pdf"):
        return False
    if path_low.endswith(".pdf"):
        return True
    if host.endswith("lcsc.com") and "/datasheet/pdf/" in path_low:
        return True
    return False


def is_valid_pdf_file(path: Path) -> bool:
    """Check that a local file exists, is non-trivial, and begins with the `%PDF-` magic header."""
    try:
        if not path.is_file():
            return False
        if path.stat().st_size < 16:
            return False
        with path.open("rb") as fh:
            head = fh.read(5)
        return head == b"%PDF-"
    except OSError:
        return False


def _normalize_token(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", str(text or "").upper())


def match_local_datasheet(
    *,
    lcsc_id: str = "",
    mpn: str = "",
    name: str = "",
    local_paths: Sequence[str | Path] | None = None,
) -> Path | None:
    """Match an already-discovered local datasheet path by normalized LCSC ID, MPN, or base prefix."""
    if not local_paths:
        return None
    keys: list[str] = []
    for raw in (lcsc_id, mpn, name):
        norm = _normalize_token(raw)
        if len(norm) >= 4 and norm not in keys:
            keys.append(norm)
            m_base = re.match(r"([A-Z]{2,6}\d{3,6})", norm)
            if m_base and m_base.group(1) not in keys:
                keys.append(m_base.group(1))
    if not keys:
        return None

    candidates: list[Path] = []
    for item in local_paths:
        p = Path(item)
        if p.is_file() and p.suffix.lower() in {".pdf", ".txt", ".md"}:
            candidates.append(p)
    if not candidates:
        return None

    for key in keys:
        for fp in candidates:
            stem_norm = _normalize_token(fp.stem)
            if not stem_norm:
                continue
            if key in stem_norm or (len(stem_norm) >= 5 and stem_norm in key):
                return fp
    return None


def match_local_datasheet_for_component(
    comp: ComponentIR,
    local_paths: Sequence[str | Path] | None,
) -> Path | None:
    """Convenience wrapper matching a ComponentIR against discovered local datasheets."""
    return match_local_datasheet(
        lcsc_id=comp.lcsc_id,
        mpn=comp.mpn,
        name=comp.name,
        local_paths=local_paths,
    )


def find_cached_datasheet(lcsc_id: str, *, cache_dir: Path | None = None) -> Path | None:
    """Locate a valid cached PDF for `lcsc_id` in the global datasheet cache directory."""
    cid = normalize_lcsc_id(lcsc_id)
    if not cid:
        return None
    cdir = cache_dir if cache_dir is not None else default_datasheet_cache_dir()
    if not cdir.is_dir():
        return None

    prefix = f"{cid}_"
    for fp in sorted(cdir.glob("*.pdf")):
        stem_up = fp.stem.upper()
        if (stem_up == cid or stem_up.startswith(prefix)) and is_valid_pdf_file(fp):
            return fp
    return None


def list_cached_datasheets(cache_dir: Path | None = None) -> list[dict[str, Any]]:
    """List valid PDFs currently stored in the datasheet cache directory."""
    cdir = cache_dir if cache_dir is not None else default_datasheet_cache_dir()
    if not cdir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for fp in sorted(cdir.glob("*.pdf")):
        if not is_valid_pdf_file(fp):
            continue
        stem = fp.stem
        if "_" in stem:
            first, rest = stem.split("_", 1)
            cid = normalize_lcsc_id(first)
            mpn = rest if cid else ""
        else:
            cid = normalize_lcsc_id(stem)
            mpn = ""
        try:
            size = fp.stat().st_size
        except OSError:
            size = 0
        entries.append(
            {
                "lcsc_id": cid,
                "mpn": mpn,
                "filename": fp.name,
                "path": str(fp),
                "size_bytes": size,
            }
        )
    return entries


def is_key_ic_component(comp: ComponentIR) -> bool:
    """Return True for key active ICs (MCUs, regulators, op-amps, chargers, ADCs, optocouplers)."""
    if not normalize_lcsc_id(comp.lcsc_id):
        return False
    if comp.category in {"resistor", "capacitor", "inductor", "led", "connector"}:
        return False
    des = comp.designator.strip().upper()
    desc_all = f"{comp.name} {comp.mpn} {comp.description} {comp.footprint}".lower()

    # Reject mechanical / connector / switch / fuse / crystal / test-point parts even if labeled U*
    has_mech = any(k in desc_all for k in _MECHANICAL_OR_PASSIVE_KEYWORDS)
    has_active = any(k in desc_all for k in _ACTIVE_IC_KEYWORDS)
    if has_mech and not has_active:
        return False

    # Reject 2-pin discrete TVS/ESD diodes even when a library assigns a U* designator
    if len(comp.pins) in {1, 2} and any(
        k in desc_all for k in ("tvs", "esd", "钳位电压", "击穿电压", "反向截止电压", "稳压二极管", "zener")
    ):
        return False

    if comp.category == "ic":
        return True
    if _KEY_IC_DES_RE.match(des):
        return True
    if _EXCLUDED_DES_RE.match(des):
        return False
    if comp.category == "transistor":
        # Skip discrete MOSFETs/BJTs by default in ic_only mode; use --all-parts or explicit LCSC ID
        return False
    return has_active


def collect_datasheet_targets(
    ir: SchematicIR,
    *,
    ic_only: bool = True,
    component_pages: dict[str, str] | None = None,
) -> list[DatasheetTarget]:
    """Extract deduplicated DatasheetTarget entries from a SchematicIR, ordered by designator."""
    page_map = component_pages or {}
    grouped: dict[str, DatasheetTarget] = {}
    for comp in sorted(ir.components, key=lambda c: c.designator):
        cid = normalize_lcsc_id(comp.lcsc_id)
        if not cid:
            continue
        if ic_only and not is_key_ic_component(comp):
            continue
        page = page_map.get(comp.designator, comp.page_name)
        if cid not in grouped:
            grouped[cid] = DatasheetTarget(
                lcsc_id=cid,
                mpn=comp.mpn or comp.name,
                designators=[comp.designator],
                direct_url_hint=comp.datasheet_url or "",
                category=comp.category,
                page=page,
            )
        else:
            tgt = grouped[cid]
            if comp.designator not in tgt.designators:
                tgt.designators.append(comp.designator)
            if not tgt.mpn and (comp.mpn or comp.name):
                tgt.mpn = comp.mpn or comp.name
            if not tgt.direct_url_hint and comp.datasheet_url:
                tgt.direct_url_hint = comp.datasheet_url
    return list(grouped.values())


def resolve_lcsc_pdf_url(
    lcsc_id: str,
    *,
    client: httpx.Client | None = None,
    timeout_s: float = 12.0,
) -> tuple[str | None, str, str]:
    """Query the public LCSC product detail endpoint for a direct datasheet PDF URL.

    Returns `(pdf_url, product_model, error_message)`. Fails closed on HTTP errors or WAF blocks.
    """
    cid = normalize_lcsc_id(lcsc_id)
    if not cid:
        return None, "", f"无效的 LCSC 编号: {lcsc_id}"

    owns_client = client is None
    http_client = client or httpx.Client(
        follow_redirects=True,
        headers=DEFAULT_HTTP_HEADERS,
        timeout=timeout_s,
    )
    try:
        resp = http_client.get(LCSC_PRODUCT_DETAIL_URL, params={"productCode": cid}, timeout=timeout_s)
        if resp.status_code in {403, 405, 429}:
            return None, "", f"LCSC 接口访问受限或限流 (HTTP {resp.status_code})，已按安全策略停止"
        if resp.status_code != 200:
            return None, "", f"LCSC 接口返回 HTTP {resp.status_code}"
        try:
            payload = resp.json()
        except ValueError:
            return None, "", "LCSC 接口未返回有效 JSON"

        if not isinstance(payload, dict) or payload.get("code") != 200:
            msg = payload.get("msg") if isinstance(payload, dict) else "未知错误"
            return None, "", f"LCSC 接口未查到器件 {cid} ({msg})"

        result = payload.get("result")
        if not isinstance(result, dict):
            return None, "", f"LCSC 未返回器件 {cid} 的详情记录"

        model = str(result.get("productModel") or "").strip()
        pdf_url = str(result.get("pdfUrl") or "").strip()
        if not pdf_url:
            return None, model, f"LCSC 器件 {cid} ({model or 'unknown'}) 未提供数据手册 PDF 链接"
        if not is_direct_pdf_url(pdf_url):
            return None, model, f"LCSC 返回的非直接 PDF 链接已被安全拦截: {pdf_url[:120]}"
        return pdf_url, model, ""
    except httpx.HTTPError as exc:
        return None, "", f"LCSC 接口网络异常: {exc}"
    finally:
        if owns_client:
            http_client.close()


def download_pdf_atomic(
    url: str,
    dest_path: Path,
    *,
    client: httpx.Client | None = None,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    timeout_s: float = 25.0,
) -> tuple[int, str]:
    """Stream-download a PDF with `%PDF-` magic header check, size cap, and atomic replace.

    Returns `(size_bytes, error_message)`. On failure, removes any temporary file and returns `(0, err)`.
    """
    if not is_direct_pdf_url(url):
        return 0, f"非直接 PDF 下载链接，已跳过: {url[:120]}"

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.{os.getpid()}.part")

    owns_client = client is None
    http_client = client or httpx.Client(
        follow_redirects=True,
        headers=DEFAULT_HTTP_HEADERS,
        timeout=timeout_s,
    )
    try:
        with http_client.stream("GET", url, timeout=timeout_s) as resp:
            if resp.status_code in {403, 405, 429}:
                return 0, f"PDF 远端拒绝或限流 (HTTP {resp.status_code})，已按安全策略停止"
            if resp.status_code != 200:
                return 0, f"PDF 下载返回 HTTP {resp.status_code}"

            content_len = resp.headers.get("content-length", "").strip()
            if content_len.isdigit() and int(content_len) > max_bytes:
                return 0, f"PDF 体积 {int(content_len)} 字节超过上限 ({max_bytes // (1024 * 1024)} MB)"

            head_buf = bytearray()
            total_bytes = 0
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    if len(head_buf) < 5:
                        head_buf.extend(chunk[: 5 - len(head_buf)])
                        if len(head_buf) >= 5 and bytes(head_buf) != b"%PDF-":
                            return 0, "下载内容缺少 %PDF- 文件头（可能为 HTML 页面或访问受限），已丢弃"
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        return 0, f"PDF 下载流超过体积上限 ({max_bytes // (1024 * 1024)} MB)，已中止"
                    fh.write(chunk)

        if total_bytes < 16 or bytes(head_buf[:5]) != b"%PDF-":
            return 0, "下载内容为空或不完整，未通过 PDF 文件头校验"

        os.replace(tmp_path, dest_path)
        return total_bytes, ""
    except httpx.HTTPError as exc:
        return 0, f"PDF 下载网络异常: {exc}"
    except OSError as exc:
        return 0, f"PDF 本地写入失败: {exc}"
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if owns_client:
            http_client.close()


def _copy_to_out_dir(src_path: Path, out_dir: Path | None) -> Path:
    if out_dir is None:
        return src_path
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / src_path.name
    if dst.resolve() != src_path.resolve():
        shutil.copy2(src_path, dst)
    return dst


def fetch_datasheet_by_lcsc(
    lcsc_id: str,
    *,
    mpn: str = "",
    designators: list[str] | None = None,
    direct_url_hint: str = "",
    local_paths: Sequence[str | Path] | None = None,
    cache_dir: Path | None = None,
    out_dir: Path | None = None,
    force: bool = False,
    offline: bool = False,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    timeout_s: float = 25.0,
    client: httpx.Client | None = None,
) -> DatasheetFetchResult:
    """Resolve one datasheet through the 3-tier pipeline: Local -> Global Cache -> Remote PDF."""
    des_list = list(designators or [])
    cid = normalize_lcsc_id(lcsc_id)
    if not cid:
        return DatasheetFetchResult(
            lcsc_id=str(lcsc_id or ""),
            mpn=mpn,
            designators=des_list,
            status="invalid_id",
            error=f"无效的 LCSC 编号: {lcsc_id!r}（应为 C 后接数字，如 C511310）",
        )

    effective_cache = cache_dir if cache_dir is not None else default_datasheet_cache_dir()

    # Tier 1: Local project PDFs
    if not force and local_paths:
        local_fp = match_local_datasheet(lcsc_id=cid, mpn=mpn, local_paths=local_paths)
        if local_fp is not None:
            final_fp = _copy_to_out_dir(local_fp, out_dir)
            return DatasheetFetchResult(
                lcsc_id=cid,
                mpn=mpn,
                designators=des_list,
                status="local_hit",
                source="local_project",
                path=str(final_fp),
                size_bytes=final_fp.stat().st_size if final_fp.is_file() else 0,
            )

    # Tier 2: Global cache
    if not force:
        cached_fp = find_cached_datasheet(cid, cache_dir=effective_cache)
        if cached_fp is not None:
            inferred_mpn = mpn
            if not inferred_mpn and "_" in cached_fp.stem:
                _, rest = cached_fp.stem.split("_", 1)
                inferred_mpn = rest
            final_fp = _copy_to_out_dir(cached_fp, out_dir)
            return DatasheetFetchResult(
                lcsc_id=cid,
                mpn=inferred_mpn,
                designators=des_list,
                status="cache_hit",
                source="global_cache",
                path=str(final_fp),
                size_bytes=final_fp.stat().st_size if final_fp.is_file() else 0,
            )

    if offline:
        return DatasheetFetchResult(
            lcsc_id=cid,
            mpn=mpn,
            designators=des_list,
            status="missing_offline",
            error="离线模式下未在本地目录或全局缓存找到数据手册",
        )

    # Tier 3: Remote direct PDF hint (Channel A) -> LCSC public product detail API (Channel B)
    errors: list[str] = []
    owns_client = client is None
    http_client = client or httpx.Client(
        follow_redirects=True,
        headers=DEFAULT_HTTP_HEADERS,
        timeout=timeout_s,
    )
    try:
        # Channel A: Direct vendor PDF URL hint (e.g. TI/ST/Microchip PDF from EDA library property)
        if direct_url_hint:
            if is_direct_pdf_url(direct_url_hint):
                dest = effective_cache / build_datasheet_filename(cid, mpn)
                size, err = download_pdf_atomic(
                    direct_url_hint,
                    dest,
                    client=http_client,
                    max_bytes=max_bytes,
                    timeout_s=timeout_s,
                )
                if size > 0:
                    final_fp = _copy_to_out_dir(dest, out_dir)
                    return DatasheetFetchResult(
                        lcsc_id=cid,
                        mpn=mpn,
                        designators=des_list,
                        status="downloaded",
                        source="direct_pdf_hint",
                        path=str(final_fp),
                        pdf_url=direct_url_hint,
                        size_bytes=size,
                    )
                errors.append(f"直链下载失败: {err}")
            else:
                errors.append("EDA 附带链接为网页包装页，已自动切换 LCSC 直链接口")

        # Channel B: LCSC public product detail API -> datasheet.lcsc.com PDF
        pdf_url, resolved_model, resolve_err = resolve_lcsc_pdf_url(
            cid,
            client=http_client,
            timeout_s=min(timeout_s, 15.0),
        )
        effective_mpn = mpn or resolved_model
        if pdf_url:
            dest = effective_cache / build_datasheet_filename(cid, effective_mpn)
            size, dl_err = download_pdf_atomic(
                pdf_url,
                dest,
                client=http_client,
                max_bytes=max_bytes,
                timeout_s=timeout_s,
            )
            if size > 0:
                final_fp = _copy_to_out_dir(dest, out_dir)
                return DatasheetFetchResult(
                    lcsc_id=cid,
                    mpn=effective_mpn,
                    designators=des_list,
                    status="downloaded",
                    source="lcsc_api",
                    path=str(final_fp),
                    pdf_url=pdf_url,
                    size_bytes=size,
                )
            errors.append(f"LCSC PDF 下载失败: {dl_err}")
        elif resolve_err:
            errors.append(resolve_err)

        return DatasheetFetchResult(
            lcsc_id=cid,
            mpn=effective_mpn,
            designators=des_list,
            status="failed",
            pdf_url=pdf_url or "",
            error="; ".join(errors) or "未能获取数据手册 PDF",
        )
    finally:
        if owns_client:
            http_client.close()


def _resolve_local_or_cache_hit(
    cid: str,
    *,
    mpn: str,
    designators: list[str],
    local_paths: Sequence[str | Path] | None,
    effective_cache: Path,
    out_dir: Path | None,
    force: bool,
) -> DatasheetFetchResult | None:
    """Return a Tier 1 (local) or Tier 2 (global cache) hit without touching the network."""
    if force:
        return None
    if local_paths:
        local_fp = match_local_datasheet(lcsc_id=cid, mpn=mpn, local_paths=local_paths)
        if local_fp is not None:
            final_fp = _copy_to_out_dir(local_fp, out_dir)
            return DatasheetFetchResult(
                lcsc_id=cid,
                mpn=mpn,
                designators=designators,
                status="local_hit",
                source="local_project",
                path=str(final_fp),
                size_bytes=final_fp.stat().st_size if final_fp.is_file() else 0,
            )

    cached_fp = find_cached_datasheet(cid, cache_dir=effective_cache)
    if cached_fp is not None:
        inferred_mpn = mpn
        if not inferred_mpn and "_" in cached_fp.stem:
            _, rest = cached_fp.stem.split("_", 1)
            inferred_mpn = rest
        final_fp = _copy_to_out_dir(cached_fp, out_dir)
        return DatasheetFetchResult(
            lcsc_id=cid,
            mpn=inferred_mpn,
            designators=designators,
            status="cache_hit",
            source="global_cache",
            path=str(final_fp),
            size_bytes=final_fp.stat().st_size if final_fp.is_file() else 0,
        )
    return None


def fetch_datasheets_batch(
    targets: list[DatasheetTarget],
    *,
    local_paths: Sequence[str | Path] | None = None,
    cache_dir: Path | None = None,
    out_dir: Path | None = None,
    force: bool = False,
    offline: bool = False,
    delay_s: float = 0.35,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    timeout_s: float = 25.0,
    client: httpx.Client | None = None,
) -> list[DatasheetFetchResult]:
    """Fetch datasheets for a deduplicated list of targets with polite rate-limiting."""
    if not targets:
        return []

    effective_cache = cache_dir if cache_dir is not None else default_datasheet_cache_dir()
    owns_client = client is None
    http_client: httpx.Client | None = client
    results: list[DatasheetFetchResult] = []
    remote_attempts = 0
    seen_ids: set[str] = set()
    try:
        for tgt in targets:
            cid = normalize_lcsc_id(tgt.lcsc_id)
            key = cid or tgt.lcsc_id
            if key in seen_ids:
                continue
            seen_ids.add(key)

            if cid:
                hit = _resolve_local_or_cache_hit(
                    cid,
                    mpn=tgt.mpn,
                    designators=list(tgt.designators or []),
                    local_paths=local_paths,
                    effective_cache=effective_cache,
                    out_dir=out_dir,
                    force=force,
                )
                if hit is not None:
                    results.append(hit)
                    continue

            will_hit_remote = bool(cid and not offline)
            if will_hit_remote and remote_attempts > 0 and delay_s > 0:
                time.sleep(delay_s)

            if will_hit_remote and http_client is None:
                http_client = httpx.Client(
                    follow_redirects=True,
                    headers=DEFAULT_HTTP_HEADERS,
                    timeout=timeout_s,
                )

            res = fetch_datasheet_by_lcsc(
                tgt.lcsc_id,
                mpn=tgt.mpn,
                designators=tgt.designators,
                direct_url_hint=tgt.direct_url_hint,
                local_paths=local_paths,
                cache_dir=effective_cache,
                out_dir=out_dir,
                force=force,
                offline=offline,
                max_bytes=max_bytes,
                timeout_s=timeout_s,
                client=http_client,
            )
            if will_hit_remote:
                remote_attempts += 1
            results.append(res)
    finally:
        if owns_client and http_client is not None:
            http_client.close()
    return results
