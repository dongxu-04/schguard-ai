"""Cross-platform read-only detector for JLCEDA Pro / EasyEDA Pro CLI."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

from .models import EdaCliInfo

MIN_SUPPORTED_VERSION = (4, 1, 118)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_version_tuple(text: str) -> tuple[str, tuple[int, int, int]]:
    """Extract semantic version string and numeric tuple from `--help` output."""
    match = _VERSION_RE.search(text)
    if not match:
        return "", (0, 0, 0)
    ver_str = match.group(0)
    ver_tuple = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return ver_str, ver_tuple


def _iter_candidates() -> Iterator[tuple[str, str]]:
    """Yield (edition, executable_path) candidates in priority order.

    Order: environment variables, then PATH, then default install locations. Yielding lazily lets the
    plain resolver stop at the first hit instead of scanning PATH for an edition that is not installed.
    """
    for env_key, edition in (("LCEDA_PRO_CLI", "mainland"), ("EASYEDA_PRO_CLI", "international")):
        val = os.environ.get(env_key, "").strip()
        if val and Path(val).is_file():
            yield edition, val

    for cmd, edition in (("lceda-pro", "mainland"), ("easyeda-pro", "international")):
        resolved = shutil.which(cmd)
        if resolved:
            yield edition, resolved

    system = platform.system()
    if system == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        win_paths = [
            ("mainland", Path(prog_files) / "lceda-pro" / "lceda-pro.exe"),
            ("mainland", Path(local_app) / "Programs" / "lceda-pro" / "lceda-pro.exe"),
            ("mainland", Path(prog_x86) / "lceda-pro" / "lceda-pro.exe"),
            ("international", Path(prog_files) / "easyeda-pro" / "easyeda-pro.exe"),
            ("international", Path(local_app) / "Programs" / "easyeda-pro" / "easyeda-pro.exe"),
        ]
        for edition, path in win_paths:
            if path.is_file():
                yield edition, str(path)
    elif system == "Darwin":
        mac_paths = [
            ("mainland", Path("/Applications/JLCEDA Pro.app/Contents/MacOS/lceda-pro")),
            ("international", Path("/Applications/EasyEDA Pro.app/Contents/MacOS/easyeda-pro")),
        ]
        for edition, path in mac_paths:
            if path.is_file():
                yield edition, str(path)
    else:
        linux_paths = [
            ("mainland", Path("/opt/lceda-pro/lceda-pro")),
            ("international", Path("/opt/easyeda-pro/easyeda-pro")),
        ]
        for edition, path in linux_paths:
            if path.is_file():
                yield edition, str(path)

def _candidate_executables() -> list[tuple[str, str]]:
    """Return ordered list of (edition, executable_path) candidates, deduplicated."""
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for edition, exe in _iter_candidates():
        resolved = str(Path(exe).resolve())
        norm = resolved.lower()
        if norm not in seen:
            seen.add(norm)
            unique.append((edition, resolved))
    return unique


def _probe_json(executable: str, args: list[str], timeout: int = 15) -> dict:
    proc = subprocess.run(
        [executable, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    out = proc.stdout.strip()
    if not out:
        return {}
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
        return {}


def _resolve_candidates(explicit_path: str | None = None) -> list[tuple[str, str]]:
    """Ordered (edition, executable) candidates; an explicit path, when it exists, is the only one."""
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            edition = "mainland" if "lceda" in p.name.lower() else "international"
            return [(edition, str(p.resolve()))]
        return []
    return _candidate_executables()


def resolve_eda_executable(explicit_path: str | None = None) -> str | None:
    """Locate the CLI executable by path lookups only (env var, PATH, default install locations).

    No subprocess is launched, so this is cheap enough to run on every `EdaClient()` construction.
    Returns None when nothing is installed.
    """
    if explicit_path:
        candidates = _resolve_candidates(explicit_path)
        return candidates[0][1] if candidates else None
    for _edition, exe in _iter_candidates():
        return str(Path(exe).resolve())
    return None


def detect_eda_cli(explicit_path: str | None = None, timeout: int = 15) -> EdaCliInfo:
    """Detect local JLCEDA Pro / EasyEDA Pro CLI installation without launching GUI.

    This probes the executable (`--help`, `doctor`, `mode query`) and is meant for `schguard doctor`.
    """
    warnings: list[str] = []
    candidates: list[tuple[str, str]] = []

    if explicit_path:
        candidates = _resolve_candidates(explicit_path)
        if not candidates:
            return EdaCliInfo(
                ok=False,
                warnings=[f"Explicit CLI path not found: {explicit_path}"],
            )
    else:
        candidates = _resolve_candidates()

    if not candidates:
        return EdaCliInfo(
            ok=False,
            warnings=[
                "未检测到嘉立创 EDA 专业版 / EasyEDA Pro 客户端（需 >= 4.1.118）。"
                "请安装后重试，或设置环境变量 LCEDA_PRO_CLI。"
            ],
        )

    edition, exe = candidates[0]
    if len(candidates) > 1:
        warnings.append(f"检测到多个安装版本，默认选用: {exe}")

    try:
        help_proc = subprocess.run(
            [exe, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except Exception as exc:
        return EdaCliInfo(
            ok=False,
            edition=edition,  # type: ignore[arg-type]
            executable=exe,
            warnings=[f"执行 --help 失败: {exc}"],
        )

    ver_str, ver_tuple = parse_version_tuple(help_proc.stdout)
    min_ok = ver_tuple >= MIN_SUPPORTED_VERSION
    if not min_ok:
        warnings.append(
            f"当前客户端版本 {ver_str or '未知'} 低于推荐最低版本 "
            f"{'.'.join(map(str, MIN_SUPPORTED_VERSION))}，部分 Source API 或双等待屏障可能不可用。"
        )

    doctor_data = _probe_json(exe, ["doctor"], timeout=timeout)
    mode_data = _probe_json(exe, ["mode", "query"], timeout=timeout)

    bridge_connected = bool(doctor_data.get("value", {}).get("connected", False))
    mode = str(mode_data.get("value", {}).get("mode", "UNKNOWN"))

    if mode == "OFFLINE":
        warnings.append("客户端当前处于全离线模式，系统库查询（LIB_Device）将不可用。")

    return EdaCliInfo(
        ok=True,
        edition=edition,  # type: ignore[arg-type]
        command="lceda-pro" if edition == "mainland" else "easyeda-pro",
        executable=exe,
        version=ver_str,
        version_tuple=ver_tuple,
        min_version_satisfied=min_ok,
        mode=mode,
        bridge_connected=bridge_connected,
        warnings=warnings,
    )


def check_path_safety(project_path: Path) -> list[str]:
    """Warn on path patterns known to cause issues with lceda-pro CLI on Windows."""
    warnings: list[str] = []
    s = str(project_path.resolve())
    if any(ord(ch) > 127 for ch in s):
        warnings.append(f"工程路径包含非 ASCII 字符，可能导致部分 CLI 版本异常: {s}")
    if " " in s:
        warnings.append(f"工程路径包含空格，建议迁移至纯英文无空格目录以获得最佳稳定性: {s}")
    if len(s) > 200:
        warnings.append(f"工程路径过长（{len(s)} 字符），可能触发 Windows 路径限制。")
    return warnings
