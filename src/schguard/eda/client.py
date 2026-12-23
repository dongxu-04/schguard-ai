"""High-level JLCEDA Pro / EasyEDA Pro CLI client with multi-page addressing & dual wait barriers."""

from __future__ import annotations

import base64
import functools
import io
import json
import os
import subprocess
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from schguard.log import get_logger

from .detector import resolve_eda_executable
from .models import (
    ActiveSessionInfo,
    CanvasElement,
    DeviceRecord,
    DrcReport,
    DrcViolation,
    EdaCliError,
    FormatValidationReport,
    OverlapReport,
    PageIdentity,
    PinGeometry,
    ProjectIdentity,
    SessionHandle,
)

logger = get_logger(__name__)


def resolve_project_index(path: Path) -> Path:
    """Resolve either an .eprj3 index file or its containing project directory."""
    resolved = path.resolve()
    if resolved.is_file() and resolved.suffix.lower() == ".eprj3":
        return resolved
    if resolved.is_dir():
        candidates = sorted(resolved.glob("*.eprj3"))
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            same_name = resolved / f"{resolved.name}.eprj3"
            if same_name.is_file():
                return same_name
            return candidates[0]
    raise EdaCliError(f"未在指定路径找到 .eprj3 工程索引文件: {path}", code="PROJECT_NOT_FOUND")


def parse_cli_json_envelope(stdout: str, stderr: str = "", returncode: int = 0) -> dict[str, Any]:
    """Extract the JSON envelope emitted by lceda-pro CLI, ignoring stray log lines."""
    text = stdout.strip()
    if not text:
        raise EdaCliError(
            f"lceda-pro 未输出有效 JSON（returncode={returncode}）: {stderr.strip()[:300]}",
            code="EMPTY_STDOUT",
        )
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if candidate.startswith("{") and candidate.endswith("}"):
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    continue
        raise EdaCliError(
            f"无法解析 lceda-pro 输出 JSON: {text[:400]}",
            code="INVALID_JSON",
        ) from None


def _normalize_device_record(raw: dict[str, Any]) -> DeviceRecord:
    props = raw.get("otherProperty") or raw.get("attributes") or {}
    if not isinstance(props, dict):
        props = {}
    return DeviceRecord(
        uuid=str(raw.get("uuid") or ""),
        library_uuid=str(raw.get("libraryUuid") or ""),
        name=str(raw.get("name") or raw.get("title") or raw.get("displayTitle") or ""),
        lcsc_id=str(props.get("Supplier Part") or props.get("supplierId") or ""),
        manufacturer=str(props.get("Manufacturer") or ""),
        mpn=str(props.get("Manufacturer Part") or raw.get("name") or ""),
        footprint=str(props.get("Supplier Footprint") or props.get("Footprint") or ""),
        jlc_part_class=str(props.get("JLCPCB Part Class") or "Unknown"),
        value=str(props.get("Value") or ""),
        tolerance=str(props.get("Tolerance") or ""),
        power=str(props.get("Power(Watts)") or ""),
        max_voltage=str(
            props.get("Voltage Rated")
            or props.get("Voltage-Supply(Max)")
            or props.get("Overload Voltage (Max)")
            or ""
        ),
        dielectric=str(
            props.get("Temperature Coefficient")
            or props.get("Dielectric")
            or props.get("Material")
            or ""
        ),
        datasheet_url=str(props.get("Datasheet") or ""),
        description=str(raw.get("description") or props.get("Description") or ""),
        raw_properties=props,
    )


_CLI_NOT_FOUND_MESSAGE = (
    "未检测到嘉立创 EDA 专业版 / EasyEDA Pro 客户端（需 >= 4.1.118）。"
    "请安装后重试，或设置环境变量 LCEDA_PRO_CLI 指向 lceda-pro 可执行文件；"
    "不依赖 EDA 的离线体检可用 `schguard check <工程> --offline`。"
)

# Shared project/board/schematic discovery script run inside an editor session by both
# `attach_session` (`preserveActiveTab=true`) and `open_project` (`preserveActiveTab=false`).
_DISCOVER_PROJECT_SCOPE_JS = r"""
const maxPolls = Number(__CLI__.args.maxPolls || 20);
const pollIntervalMs = Number(__CLI__.args.pollIntervalMs || 300);
const requestedBoard = String(__CLI__.args.boardName || '').trim();
const allSchematicsFlag = Boolean(__CLI__.args.allSchematics);
const preserveActiveTab = Boolean(__CLI__.args.preserveActiveTab);
let pinfo = null;
let schs = [];
let allBoards = [];
let curBoard = null;
for (let i = 0; i < maxPolls; i++) {
  try { pinfo = await eda.dmt_Project.getCurrentProjectInfo(); } catch {}
  try { schs = await eda.dmt_Schematic.getAllSchematicsInfo(); } catch {}
  if (pinfo && pinfo.uuid && Array.isArray(schs) && schs.length > 0 && schs.some(s => Array.isArray(s.page) && s.page.length > 0)) {
    break;
  }
  await new Promise(r => setTimeout(r, pollIntervalMs));
}
if (!preserveActiveTab) {
  if (!pinfo || !pinfo.uuid || !Array.isArray(schs) || !schs.length || !schs.some(s => s.page?.length)) {
    throw new Error('PROJECT_TREE_TIMEOUT: schematic pages not ready');
  }
} else if (!pinfo || !pinfo.uuid) {
  throw new Error('NO_OPEN_PROJECT: 当前窗口尚未打开工程，请先打开原理图工程后再执行 --attach');
}
try {
  const b = await eda.dmt_Board.getAllBoardsInfo();
  if (Array.isArray(b)) allBoards = b;
} catch {}
if (!allBoards.length && Array.isArray(pinfo.data)) {
  allBoards = pinfo.data.filter(item => item && item.itemType === 'Board');
}
if (preserveActiveTab) {
  try { curBoard = await eda.dmt_Board.getCurrentBoardInfo(); } catch {}
}

const schToBoard = {};
const allBoardNames = [];
for (const b of allBoards) {
  const bName = String(b?.name || '').trim();
  if (bName && !allBoardNames.includes(bName)) allBoardNames.push(bName);
  const bSchUuid = b?.schematic?.uuid;
  if (bSchUuid && bName) schToBoard[bSchUuid] = bName;
}

const allSchNames = [];
const allPages = [];
for (const s of (schs || [])) {
  const sName = String(s?.name || '').trim();
  if (sName && !allSchNames.includes(sName)) allSchNames.push(sName);
  const bName = String(s?.parentBoardName || schToBoard[s?.uuid] || '').trim();
  for (const p of (s.page || [])) {
    allPages.push({
      schematicUuid: s.uuid,
      schematicName: s.name,
      boardName: bName,
      pageUuid: p.uuid,
      pageName: p.name,
    });
  }
}
if (!allPages.length) {
  throw new Error('NO_SCHEMATIC_PAGE: 当前打开的工程中未找到原理图图页');
}

let originalDocUuid = '';
if (preserveActiveTab) {
  let curDoc = null;
  try { curDoc = await eda.dmt_SelectControl.getCurrentDocumentInfo(); } catch {}
  originalDocUuid = String(curDoc?.uuid || '');
}

let activePage = null;
let targetBoardName = '';

if (requestedBoard) {
  const reqLower = requestedBoard.toLowerCase();
  const matchedBoard =
    allBoards.find(b => String(b?.name || '').trim() === requestedBoard) ||
    allBoards.find(b => String(b?.name || '').trim().toLowerCase() === reqLower) ||
    null;
  let targetSchUuid = '';
  if (matchedBoard && matchedBoard.schematic && matchedBoard.schematic.uuid) {
    targetSchUuid = matchedBoard.schematic.uuid;
    targetBoardName = String(matchedBoard.name || '').trim();
  } else {
    const matchedSch =
      (schs || []).find(s => String(s?.name || '').trim() === requestedBoard) ||
      (schs || []).find(s => String(s?.name || '').trim().toLowerCase() === reqLower) ||
      null;
    if (matchedSch) {
      targetSchUuid = matchedSch.uuid;
      targetBoardName = String(matchedSch.parentBoardName || schToBoard[matchedSch.uuid] || '').trim();
    }
  }
  if (!targetSchUuid) {
    throw new Error(
      `BOARD_NOT_FOUND: 未找到目标板子或原理图 '${requestedBoard}'。可用板子: [${allBoardNames.join(', ')}]，原理图: [${allSchNames.join(', ')}]`
    );
  }
  const boardPages = allPages.filter(p => p.schematicUuid === targetSchUuid);
  if (!boardPages.length) {
    throw new Error(`BOARD_NO_PAGES: 板子 '${requestedBoard}' 的原理图没有图页`);
  }
  activePage = (preserveActiveTab && originalDocUuid ? boardPages.find(p => p.pageUuid === originalDocUuid) : null) || boardPages[0];
} else if (preserveActiveTab && originalDocUuid) {
  const matchedPage = allPages.find(p => p.pageUuid === originalDocUuid) || null;
  if (matchedPage) {
    activePage = matchedPage;
    targetBoardName = matchedPage.boardName || (curBoard?.schematic?.uuid === matchedPage.schematicUuid ? String(curBoard?.name || '') : '');
  }
}

if (!activePage && preserveActiveTab && curBoard && curBoard.schematic && curBoard.schematic.uuid) {
  const boardPages = allPages.filter(p => p.schematicUuid === curBoard.schematic.uuid);
  if (boardPages.length) {
    activePage = boardPages[0];
    targetBoardName = String(curBoard.name || activePage.boardName || '').trim();
  }
}

if (!activePage) {
  activePage = allPages[0];
  targetBoardName = activePage.boardName || '';
}

if (activePage.pageUuid && (!preserveActiveTab || activePage.pageUuid !== originalDocUuid)) {
  const tabId = await eda.dmt_EditorControl.openDocument(activePage.pageUuid);
  if (tabId) {
    if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
      await eda.dmt_EditorControl.activateDocument(tabId);
    }
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
}

const scopedPages = allSchematicsFlag
  ? allPages
  : allPages.filter(p => p.schematicUuid === activePage.schematicUuid);

return {
  projectId: pinfo.uuid,
  projectName: pinfo.friendlyName || (pinfo.name || '').replace(/^\/+/, '') || '',
  boardName: targetBoardName,
  schematicUuid: activePage.schematicUuid,
  schematicName: activePage.schematicName,
  pageUuid: activePage.pageUuid,
  pageName: activePage.pageName,
  originalDocUuid,
  pages: scopedPages,
  allBoards: allBoardNames,
  allSchematics: allSchNames,
};
"""


def _parse_scope_meta(
    meta: dict[str, Any],
    *,
    all_schematics: bool,
) -> tuple[str, str, list[PageIdentity], list[str], list[str]]:
    """Parse board/schematic scope fields returned by `_DISCOVER_PROJECT_SCOPE_JS`."""
    raw_pages = meta.get("pages") or []
    active_sch_uuid = str(meta.get("schematicUuid") or "")
    active_sch_name = str(meta.get("schematicName") or "")

    resolved_all_schematics = [
        str(x).strip() for x in (meta.get("allSchematics") or []) if str(x).strip()
    ]
    if not resolved_all_schematics:
        for p in raw_pages:
            sn = str(p.get("schematicName") or "").strip()
            if sn and sn not in resolved_all_schematics:
                resolved_all_schematics.append(sn)
        if not resolved_all_schematics and active_sch_name:
            resolved_all_schematics.append(active_sch_name)

    resolved_all_boards = [
        str(x).strip() for x in (meta.get("allBoards") or []) if str(x).strip()
    ]

    pages: list[PageIdentity] = []
    for p in raw_pages:
        p_sch_uuid = str(p.get("schematicUuid") or "")
        p_sch_name = str(p.get("schematicName") or active_sch_name)
        if not all_schematics:
            if active_sch_uuid and p_sch_uuid and p_sch_uuid != active_sch_uuid:
                continue
            if not active_sch_uuid and active_sch_name and p_sch_name != active_sch_name:
                continue
        pages.append(
            PageIdentity(
                schematic_uuid=p_sch_uuid,
                schematic_name=p_sch_name,
                page_uuid=str(p.get("pageUuid") or ""),
                page_name=str(p.get("pageName") or meta["pageName"]),
            )
        )
    return active_sch_uuid, active_sch_name, pages, resolved_all_boards, resolved_all_schematics


_EXECUTABLE_ENV_KEYS = (
    "LCEDA_PRO_CLI",
    "EASYEDA_PRO_CLI",
    "PATH",
    "PATHEXT",
    "LOCALAPPDATA",
    "ProgramFiles",
    "ProgramFiles(x86)",
)


def _executable_env_key() -> tuple[str | None, ...]:
    return tuple(os.environ.get(key) for key in _EXECUTABLE_ENV_KEYS)


@functools.lru_cache(maxsize=8)
def _resolve_default_executable_cached(_env_key: tuple[str | None, ...]) -> str | None:
    return resolve_eda_executable()


class _DefaultExecutableResolver:
    """Resolve and cache the executable used by `EdaClient()` when none is given.

    Resolution is a pure path lookup (see `resolve_eda_executable`). Both hits and misses (`None`)
    are cached per environment snapshot (EDA env vars, PATH/PATHEXT, and default install roots),
    so repeated lookups stay in memory while environment changes invalidate automatically.
    """

    def __call__(self) -> str:
        executable = _resolve_default_executable_cached(_executable_env_key())
        if not executable:
            raise EdaCliError(_CLI_NOT_FOUND_MESSAGE, code="CLI_NOT_FOUND")
        return executable

    def cache_clear(self) -> None:
        _resolve_default_executable_cached.cache_clear()


_default_executable = _DefaultExecutableResolver()


class EdaClient:
    """Deterministic Python bridge over `lceda-pro` / `easyeda-pro` CLI."""

    def __init__(self, executable: str | None = None, default_timeout: int = 90) -> None:
        # Deliberately no probing here: it used to run `--help`, `doctor` and `mode query` (about 5 s)
        # on every construction while only the path was kept. `schguard doctor` still does the probes.
        self.executable = executable or _default_executable()
        self.default_timeout = default_timeout

    def _run_cli(
        self,
        args: list[str],
        stdin_text: str | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        effective_timeout = timeout or self.default_timeout
        try:
            proc = subprocess.run(
                [self.executable, *args],
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            # Surface the hang as a typed error instead of leaking subprocess.TimeoutExpired to the CLI.
            raise EdaCliError(
                f"调用嘉立创 EDA CLI 超时（{' '.join(args[:2])} 超过 {effective_timeout} 秒未返回）。",
                code="CLI_TIMEOUT",
                details={"args": args[:4], "timeout_seconds": effective_timeout},
            ) from exc
        except OSError as exc:
            # Covers a missing executable (FileNotFoundError) and one that cannot be launched.
            raise EdaCliError(
                f"无法启动嘉立创 EDA CLI（{self.executable}）: {exc}。"
                "请确认已安装嘉立创 EDA 专业版（>= 4.1.118），或设置环境变量 LCEDA_PRO_CLI 指向 lceda-pro 可执行文件。",
                code="CLI_NOT_FOUND",
                details={"args": args[:4], "executable": self.executable},
            ) from exc
        return parse_cli_json_envelope(proc.stdout, proc.stderr, proc.returncode)

    def invoke_js(
        self,
        session_id: str,
        code: str,
        args: dict[str, Any] | None = None,
        timeout_ms: int = 60000,
    ) -> Any:
        """Execute an async JS body inside the editor session via stdin `--code-file -`."""
        cli_args = [
            "invoke",
            "--session",
            str(session_id),
            "--code-file",
            "-",
            "--timeout",
            str(timeout_ms),
        ]
        if args is not None:
            cli_args.extend(["--args", json.dumps(args, ensure_ascii=False)])

        res = self._run_cli(cli_args, stdin_text=code, timeout=max(30, timeout_ms // 1000 + 20))
        if not res.get("ok"):
            err = res.get("error") or {}
            raise EdaCliError(
                str(err.get("message") or "invoke 执行失败"),
                code=str(err.get("code") or "INVOKE_FAILED"),
                details=err,
            )
        return res.get("value")

    def list_sessions(self, *, alive_only: bool = True) -> list[ActiveSessionInfo]:
        """List editor sessions known to `lceda-pro` (both user GUI windows and CLI sessions)."""
        res = self._run_cli(["session", "list"], timeout=20)
        if not res.get("ok"):
            err = res.get("error") or {}
            raise EdaCliError(
                f"获取会话列表失败: {err.get('message') or res}",
                code=str(err.get("code") or "SESSION_LIST_FAILED"),
                details=err,
            )
        sessions: list[ActiveSessionInfo] = []
        for item in res.get("value") or []:
            if not isinstance(item, dict):
                continue
            raw_origin = str(item.get("origin") or "unknown").strip().lower()
            origin = raw_origin if raw_origin in {"user", "cli"} else "unknown"
            info = ActiveSessionInfo(
                session_id=str(item.get("sessionId") or ""),
                render_id=item.get("renderId"),
                status=str(item.get("status") or "unknown"),
                headless=bool(item.get("headless", False)),
                origin=origin,  # type: ignore[arg-type]
                path=str(item["path"]) if item.get("path") else None,
                title=str(item.get("title") or ""),
            )
            if not info.session_id:
                continue
            if alive_only and not info.is_alive:
                continue
            sessions.append(info)
        return sessions

    @staticmethod
    def _norm_path_key(raw: str | Path) -> str:
        try:
            return str(Path(raw).resolve()).lower()
        except (OSError, ValueError) as exc:
            # A path that cannot be resolved still tells one window from another as written.
            logger.debug("Path %r could not be resolved (%s); using it as written", raw, exc)
            return str(raw).strip().lower()

    def resolve_attach_session(
        self,
        *,
        session_id: str | None = None,
        project_path: Path | None = None,
        prefer_user: bool = True,
    ) -> ActiveSessionInfo:
        """Select a single alive editor window to attach to, failing clearly on ambiguity."""
        alive = self.list_sessions(alive_only=True)
        if not alive:
            raise EdaCliError(
                "未检测到正在运行的嘉立创 EDA 工程窗口。请先在嘉立创 EDA 中打开原理图，或直接传入 .eprj3 路径以自动打开。",
                code="NO_ACTIVE_SESSION",
            )

        if session_id:
            needle = session_id.strip().lower()
            exact = [s for s in alive if s.session_id.lower() == needle]
            if len(exact) == 1:
                return exact[0]
            pref = [s for s in alive if s.session_id.lower().startswith(needle)]
            if len(pref) == 1:
                return pref[0]
            if len(pref) > 1:
                listing = "; ".join(f"{s.session_id[:8]} ({s.short_title})" for s in pref)
                raise EdaCliError(
                    f"会话前缀 `{session_id}` 匹配到多个活跃窗口: {listing}，请提供更长的 sessionId。",
                    code="AMBIGUOUS_SESSION",
                )
            listing = "; ".join(f"{s.session_id[:8]} [{s.origin}] {s.short_title}" for s in alive)
            raise EdaCliError(
                f"未找到活跃会话 `{session_id}`。当前活跃窗口: {listing}",
                code="SESSION_NOT_FOUND",
            )

        if project_path is not None:
            target_keys: set[str] = set()
            target_stems: set[str] = set()
            try:
                idx = resolve_project_index(project_path)
                target_keys.add(self._norm_path_key(idx))
                target_keys.add(self._norm_path_key(idx.parent))
                target_stems.add(idx.stem.lower())
                target_stems.add(idx.parent.name.lower())
            except EdaCliError:
                target_keys.add(self._norm_path_key(project_path))
                target_stems.add(project_path.stem.lower())
                target_stems.add(project_path.name.lower())

            by_path = [
                s
                for s in alive
                if s.path
                and (
                    self._norm_path_key(s.path) in target_keys
                    or self._norm_path_key(Path(s.path).parent) in target_keys
                )
            ]
            if len(by_path) == 1:
                return by_path[0]
            if len(by_path) > 1:
                user_hits = [s for s in by_path if s.origin == "user"]
                if prefer_user and len(user_hits) == 1:
                    return user_hits[0]
                return by_path[0]

            by_title = [s for s in alive if s.short_title.lower() in target_stems]
            if len(by_title) == 1:
                return by_title[0]

            listing = "; ".join(
                f"{s.session_id[:8]} [{s.origin}] {s.short_title} ({s.path or '云端/未提供路径'})"
                for s in alive
            )
            raise EdaCliError(
                f"未在已打开的窗口中匹配到工程 `{project_path}`。当前活跃窗口: {listing}。"
                "可使用 `schguard sessions` 查看后通过 `--session <ID>` 指定。",
                code="SESSION_PATH_MISMATCH",
            )

        pool = alive
        if prefer_user:
            user_pool = [s for s in alive if s.origin == "user"]
            if user_pool:
                pool = user_pool

        if len(pool) == 1:
            return pool[0]

        listing = "\n".join(
            f"  - {s.session_id[:8]}  [{s.origin}]  {s.short_title}  ({s.path or '云端/桌面窗口'})"
            for s in pool
        )
        raise EdaCliError(
            f"检测到 {len(pool)} 个活跃的嘉立创 EDA 窗口，请用 `--session <ID>` 指定目标窗口：\n{listing}",
            code="MULTIPLE_ACTIVE_SESSIONS",
        )

    def attach_session(
        self,
        *,
        session_id: str | None = None,
        project_path: Path | None = None,
        board_name: str | None = None,
        all_schematics: bool = False,
        ready_timeout_s: float = 15.0,
    ) -> SessionHandle:
        """Attach to an already-open JLCEDA Pro GUI/CLI window without closing it on exit.

        By default scopes `handle.pages` strictly to the active board's schematic pages (or the
        explicitly requested `--board`), isolating other boards and legacy schematics in the same
        project. Set `all_schematics=True` to include every schematic in the project.
        """
        target = self.resolve_attach_session(session_id=session_id, project_path=project_path)
        meta = self.invoke_js(
            target.session_id,
            _DISCOVER_PROJECT_SCOPE_JS,
            args={
                "maxPolls": max(5, int(ready_timeout_s * 3)),
                "pollIntervalMs": 300,
                "boardName": board_name or "",
                "allSchematics": all_schematics,
                "preserveActiveTab": True,
            },
            timeout_ms=int(ready_timeout_s * 1000) + 30000,
        )
        active_sch_uuid, active_sch_name, pages, resolved_all_boards, resolved_all_schematics = _parse_scope_meta(
            meta, all_schematics=all_schematics
        )

        idx_path: Path | None = None
        proj_dir: Path | None = None
        candidate_path: Path | None = Path(target.path) if target.path else project_path
        if candidate_path is not None:
            try:
                idx_path = resolve_project_index(candidate_path)
                proj_dir = idx_path.parent
            except EdaCliError:
                idx_path = None
                proj_dir = None

        friendly_name = str(meta.get("projectName") or "").strip() or target.short_title
        return SessionHandle(
            session_id=target.session_id,
            project_index=idx_path,
            project_dir=proj_dir,
            source_path=candidate_path,
            project_name=friendly_name,
            headless=target.headless,
            owned_by_cli=False,
            origin=target.origin,
            window_title=target.title,
            original_doc_uuid=str(meta.get("originalDocUuid") or ""),
            identity=ProjectIdentity(
                project_id=meta["projectId"],
                schematic_uuid=active_sch_uuid,
                schematic_name=active_sch_name,
                page_uuid=meta["pageUuid"],
                page_name=meta["pageName"],
                board_name=str(meta.get("boardName") or ""),
            ),
            pages=pages,
            all_boards=resolved_all_boards,
            all_schematics=resolved_all_schematics,
        )

    def restore_document(self, handle: SessionHandle, doc_uuid: str) -> None:
        """Restore a previously active schematic page or PCB tab inside an open window."""
        if not doc_uuid:
            return
        self.invoke_js(
            handle.session_id,
            """
const tabId = await eda.dmt_EditorControl.openDocument(__CLI__.args.docUuid);
if (tabId) {
  if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
    await eda.dmt_EditorControl.activateDocument(tabId);
  }
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
}
return { ok: true };
""",
            args={"docUuid": doc_uuid},
            timeout_ms=45000,
        )

    @contextmanager
    def attached_session(
        self,
        *,
        session_id: str | None = None,
        project_path: Path | None = None,
        board_name: str | None = None,
        all_schematics: bool = False,
        ready_timeout_s: float = 15.0,
    ) -> Iterator[SessionHandle]:
        """Attach to an already-open GUI/CLI window without EVER closing or destroying it."""
        handle = self.attach_session(
            session_id=session_id,
            project_path=project_path,
            board_name=board_name,
            all_schematics=all_schematics,
            ready_timeout_s=ready_timeout_s,
        )
        try:
            yield handle
        finally:
            if handle.original_doc_uuid and handle.original_doc_uuid != handle.identity.page_uuid:
                try:
                    self.restore_document(handle, handle.original_doc_uuid)
                except EdaCliError as exc:
                    logger.warning(
                        "Document %s could not be put back in front in window %s: %s",
                        handle.original_doc_uuid,
                        handle.session_id,
                        exc,
                    )

    def open_project(
        self,
        project_path: Path,
        headless: bool = True,
        ready_timeout_s: float = 25.0,
        board_name: str | None = None,
        all_schematics: bool = False,
    ) -> SessionHandle:
        """Open a local .eprj3 folder project, resolve target board schematic pages, and activate page 0."""
        idx_path = resolve_project_index(project_path)
        res = self._run_cli(
            ["open", "--path", str(idx_path), "--headless", "true" if headless else "false"],
            timeout=90,
        )
        if not res.get("ok") or not isinstance(res.get("value"), dict):
            err = res.get("error") or {}
            raise EdaCliError(
                f"打开工程失败: {err.get('message') or res}",
                code=str(err.get("code") or "OPEN_FAILED"),
                details=err,
            )

        session_id = str(res["value"]["sessionId"])
        time.sleep(1.2)

        try:
            meta = self.invoke_js(
                session_id,
                _DISCOVER_PROJECT_SCOPE_JS,
                args={
                    "maxPolls": max(10, int(ready_timeout_s * 2)),
                    "pollIntervalMs": 500,
                    "boardName": board_name or "",
                    "allSchematics": all_schematics,
                    "preserveActiveTab": False,
                },
                timeout_ms=int(ready_timeout_s * 1000) + 30000,
            )
            active_sch_uuid, active_sch_name, pages, resolved_all_boards, resolved_all_schematics = _parse_scope_meta(
                meta, all_schematics=all_schematics
            )
            return SessionHandle(
                session_id=session_id,
                project_index=idx_path,
                project_dir=idx_path.parent,
                source_path=idx_path,
                project_name=str(meta.get("projectName") or idx_path.parent.name),
                headless=headless,
                owned_by_cli=True,
                origin="cli",
                identity=ProjectIdentity(
                    project_id=meta["projectId"],
                    schematic_uuid=active_sch_uuid,
                    schematic_name=active_sch_name,
                    page_uuid=meta["pageUuid"],
                    page_name=meta["pageName"],
                    board_name=str(meta.get("boardName") or ""),
                ),
                pages=pages,
                all_boards=resolved_all_boards,
                all_schematics=resolved_all_schematics,
            )
        except Exception as exc:
            # Any failure while opening leaves a session behind, so it is closed whatever went wrong;
            # the error itself is raised again for the caller to report.
            logger.debug("Opening project %s failed (%s); closing session %s", project_path, exc, session_id)
            self.close_session(session_id, destroy=True)
            raise

    def close_session(self, session_id: str, destroy: bool = True) -> None:
        """Always destroy CLI-created sessions cleanly so windows do not accumulate."""
        args = ["session", "close", "--session", str(session_id)]
        if destroy:
            args.extend(["--destroy", "true"])
        try:
            self._run_cli(args, timeout=30)
        except EdaCliError as exc:
            logger.warning("Session %s could not be closed and may still be open: %s", session_id, exc)

    @contextmanager
    def session(
        self,
        project_path: Path,
        headless: bool = True,
        *,
        board_name: str | None = None,
        all_schematics: bool = False,
    ) -> Iterator[SessionHandle]:
        """Context manager ensuring session cleanup even on exception."""
        handle = self.open_project(
            project_path,
            headless=headless,
            board_name=board_name,
            all_schematics=all_schematics,
        )
        try:
            yield handle
        finally:
            self.close_session(handle.session_id, destroy=True)

    # ------------------------------------------------------------------
    # Read / Inspect APIs
    # ------------------------------------------------------------------

    def get_netlist(self, handle: SessionHandle) -> dict[str, Any]:
        """Fetch JLCEDA JSON netlist for the active schematic."""
        text = self.invoke_js(
            handle.session_id,
            "return await eda.sch_Netlist.getNetlist('JLCEDA');",
            timeout_ms=30000,
        )
        if not text:
            return {}
        return json.loads(text) if isinstance(text, str) else text

    @staticmethod
    def _parse_drc_violations(raw_drc: Any) -> DrcReport:
        violations: list[DrcViolation] = []
        for item in raw_drc or []:
            if isinstance(item, dict):
                violations.append(
                    DrcViolation(
                        type=str(item.get("type") or "warn"),
                        rule=str(item.get("rule") or ""),
                        message=str(item.get("message") or ""),
                        primitives=item.get("primitives") or [],
                    )
                )
            else:
                violations.append(DrcViolation(type="warn", message=str(item)))
        return DrcReport(violations=violations)

    @staticmethod
    def _clean_page_annotations(raw_texts: Any) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in raw_texts or []:
            text = str(item.get("content") if isinstance(item, dict) else item or "")
            text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
            if not text:
                continue
            if len(text) == 1 and not text.isalnum():
                continue
            if text not in seen:
                seen.add(text)
                cleaned.append(text)
        return cleaned

    def collect_baseline(
        self,
        handle: SessionHandle,
        *,
        all_pages_overlaps: bool = True,
    ) -> tuple[dict[str, Any], DrcReport, OverlapReport]:
        """Collect netlist, verbose DRC, and overlap report (board-scoped) in minimal CLI calls."""
        multi_pages = [{"pageUuid": p.page_uuid, "pageName": p.page_name} for p in handle.pages]
        raw = self.invoke_js(
            handle.session_id,
            """
const openAndActivate = async (docUuid) => {
  const tabId = await eda.dmt_EditorControl.openDocument(docUuid);
  if (tabId) {
    if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
      await eda.dmt_EditorControl.activateDocument(tabId);
    }
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
  return tabId;
};
let initDoc = null;
try { initDoc = await eda.dmt_SelectControl.getCurrentDocumentInfo(); } catch {}
const activePageUuid = String(__CLI__.args.activePageUuid || '');
if (activePageUuid && Number(initDoc?.documentType) !== 1) {
  await openAndActivate(activePageUuid);
}
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
const netlist = await eda.sch_Netlist.getNetlist('JLCEDA');
const drc = await eda.sch_Drc.check(true, false, true);
const pages = __CLI__.args.pages || [];
const allPagesOverlaps = Boolean(__CLI__.args.allPagesOverlaps);
const activePageName = String(__CLI__.args.activePageName || '');
let overlaps = { pageUuid: '', checkedCount: 0, overlaps: [], uncheckedComponents: [] };
if (!allPagesOverlaps || pages.length <= 1) {
  const r = await eda.sch_Document.checkComponentOverlaps();
  if (r) {
    overlaps.pageUuid = String(r.pageUuid || '');
    overlaps.checkedCount = Number(r.checkedCount || 0);
    for (const o of (r.overlaps || [])) {
      overlaps.overlaps.push(activePageName ? { ...o, pageName: activePageName } : o);
    }
    for (const u of (r.uncheckedComponents || [])) overlaps.uncheckedComponents.push(u);
  }
} else {
  let prevUuid = '';
  try { prevUuid = (await eda.dmt_SelectControl.getCurrentDocumentInfo())?.uuid || ''; } catch {}
  let curUuid = prevUuid;
  for (const p of pages) {
    if (p.pageUuid && p.pageUuid !== curUuid) {
      await openAndActivate(p.pageUuid);
      curUuid = p.pageUuid;
    }
    await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
    const r = await eda.sch_Document.checkComponentOverlaps();
    if (r) {
      overlaps.checkedCount += Number(r.checkedCount || 0);
      for (const o of (r.overlaps || [])) overlaps.overlaps.push({ ...o, pageName: p.pageName });
      for (const u of (r.uncheckedComponents || [])) overlaps.uncheckedComponents.push(u);
    }
  }
  const restoreUuid = prevUuid || pages[0]?.pageUuid || '';
  if (restoreUuid && restoreUuid !== curUuid) {
    await openAndActivate(restoreUuid);
  }
  overlaps.pageUuid = restoreUuid;
}
return { netlist, drc, overlaps };
""",
            args={
                "pages": multi_pages,
                "allPagesOverlaps": all_pages_overlaps,
                "activePageName": handle.identity.page_name,
                "activePageUuid": handle.identity.page_uuid,
            },
            timeout_ms=90000,
        )
        nl_raw = raw.get("netlist")
        netlist = json.loads(nl_raw) if isinstance(nl_raw, str) and nl_raw else (nl_raw or {})
        drc_report = self._parse_drc_violations(raw.get("drc"))
        ov = raw.get("overlaps") or {}
        overlaps = OverlapReport(
            page_uuid=str(ov.get("pageUuid") or ""),
            checked_count=int(ov.get("checkedCount") or 0),
            overlaps=ov.get("overlaps") or [],
            unchecked_components=ov.get("uncheckedComponents") or [],
        )
        return netlist, drc_report, overlaps

    def collect_context_bundle(
        self,
        handle: SessionHandle,
        *,
        switch_pages: bool = True,
    ) -> tuple[dict[str, Any], DrcReport, OverlapReport, dict[str, Any]]:
        """Collect netlist, DRC, overlaps, page annotations, and component pages in a single pass."""
        pages_payload = (
            [{"pageUuid": p.page_uuid, "pageName": p.page_name} for p in handle.pages]
            if (switch_pages and len(handle.pages) > 1)
            else [{"pageUuid": handle.identity.page_uuid, "pageName": handle.identity.page_name}]
        )
        raw = self.invoke_js(
            handle.session_id,
            """
const openAndActivate = async (docUuid) => {
  const tabId = await eda.dmt_EditorControl.openDocument(docUuid);
  if (tabId) {
    if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
      await eda.dmt_EditorControl.activateDocument(tabId);
    }
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
  return tabId;
};
let initDoc = null;
try { initDoc = await eda.dmt_SelectControl.getCurrentDocumentInfo(); } catch {}
const activePageUuid = String(__CLI__.args.activePageUuid || '');
if (activePageUuid && Number(initDoc?.documentType) !== 1) {
  await openAndActivate(activePageUuid);
}
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
const netlist = await eda.sch_Netlist.getNetlist('JLCEDA');
const drc = await eda.sch_Drc.check(true, false, true);
const pages = __CLI__.args.pages || [];
const switchPages = Boolean(__CLI__.args.switchPages);
let prevUuid = '';
try { prevUuid = (await eda.dmt_SelectControl.getCurrentDocumentInfo())?.uuid || ''; } catch {}
let curUuid = prevUuid;
const overlaps = { pageUuid: prevUuid, checkedCount: 0, overlaps: [], uncheckedComponents: [] };
const pageData = [];

for (const p of pages) {
  if (switchPages && p.pageUuid && p.pageUuid !== curUuid) {
    await openAndActivate(p.pageUuid);
    curUuid = p.pageUuid;
  }
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
  const r = await eda.sch_Document.checkComponentOverlaps();
  if (r) {
    overlaps.checkedCount += Number(r.checkedCount || 0);
    for (const o of (r.overlaps || [])) overlaps.overlaps.push({ ...o, pageName: p.pageName });
    for (const u of (r.uncheckedComponents || [])) overlaps.uncheckedComponents.push(u);
  }
  let texts = [];
  try {
    const rawTexts = await eda.sch_PrimitiveText.getAll();
    texts = (rawTexts || []).map(t => ({
      content: t.getState_Content ? t.getState_Content() : (t.content || ''),
    }));
  } catch {}
  let designators = [];
  try {
    const rawComps = await eda.sch_PrimitiveComponent.getAll();
    designators = (rawComps || [])
      .map(c => c.getState_Designator ? c.getState_Designator() : (c.designator || ''))
      .filter(d => d && String(d).trim().length > 0);
  } catch {}
  pageData.push({ pageName: p.pageName, pageUuid: p.pageUuid, texts, designators });
}

if (switchPages && prevUuid && prevUuid !== curUuid) {
  await openAndActivate(prevUuid);
}
return { netlist, drc, overlaps, pageData };
""",
            args={
                "pages": pages_payload,
                "switchPages": switch_pages,
                "activePageUuid": handle.identity.page_uuid,
            },
            timeout_ms=90000,
        )
        nl_raw = raw.get("netlist")
        netlist = json.loads(nl_raw) if isinstance(nl_raw, str) and nl_raw else (nl_raw or {})
        drc_report = self._parse_drc_violations(raw.get("drc"))
        ov = raw.get("overlaps") or {}
        overlaps = OverlapReport(
            page_uuid=str(ov.get("pageUuid") or ""),
            checked_count=int(ov.get("checkedCount") or 0),
            overlaps=ov.get("overlaps") or [],
            unchecked_components=ov.get("uncheckedComponents") or [],
        )
        page_annotations: dict[str, list[str]] = {}
        component_pages: dict[str, str] = {}
        for pg in raw.get("pageData") or []:
            pname = str(pg.get("pageName") or "").strip() or handle.identity.page_name
            texts = self._clean_page_annotations(pg.get("texts"))
            if texts:
                page_annotations[pname] = texts
            for des in pg.get("designators") or []:
                d_str = str(des).strip()
                if d_str and d_str not in component_pages:
                    component_pages[d_str] = pname
        return (
            netlist,
            drc_report,
            overlaps,
            {
                "page_annotations": page_annotations,
                "component_pages": component_pages,
            },
        )

    def get_component(
        self,
        handle: SessionHandle,
        *,
        primitive_id: str | None = None,
        designator: str | None = None,
        page_name: str | None = None,
    ) -> dict[str, Any]:
        """Read full Source API properties of a schematic component."""
        if bool(primitive_id) == bool(designator):
            raise ValueError("Specify exactly one of primitive_id or designator")
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        payload: dict[str, Any] = {
            "projectId": handle.identity.project_id,
            "schematicName": sch_name,
            "pageName": pg_name,
        }
        if primitive_id:
            payload["primitiveId"] = primitive_id
        else:
            payload["designator"] = designator

        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveComponent.get(__CLI__.args);",
            args=payload,
            timeout_ms=30000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"读取器件失败: {res}", code="COMPONENT_GET_FAILED", details=res)
        return res["value"]

    def get_pin_geometry(
        self,
        handle: SessionHandle,
        primitive_id: str,
        *,
        page_name: str | None = None,
    ) -> list[PinGeometry]:
        """Read absolute pin coordinates & orientation for a component."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePin.getGeometry(__CLI__.args);",
            args={
                "projectId": handle.identity.project_id,
                "schematicName": sch_name,
                "pageName": pg_name,
                "primitiveId": primitive_id,
            },
            timeout_ms=30000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"读取引脚几何失败: {res}", code="PIN_GEOM_FAILED", details=res)
        pins: list[PinGeometry] = []
        for item in res.get("value") or []:
            raw_bb = item.get("bodyBBox")
            body_bbox: tuple[float, float, float, float] | None = None
            if isinstance(raw_bb, dict):
                try:
                    x0 = float(raw_bb["minX"])
                    y0 = float(raw_bb["minY"])
                    x1 = float(raw_bb["maxX"])
                    y1 = float(raw_bb["maxY"])
                    body_bbox = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
                except (KeyError, TypeError, ValueError):
                    body_bbox = None
            pins.append(
                PinGeometry(
                    pin_number=str(item.get("pinNumber") or item.get("number") or ""),
                    pin_name=str(item.get("pinName") or item.get("name") or ""),
                    x=float(item["x"]),
                    y=float(item["y"]),
                    side=str(item.get("side") or ""),
                    length=float(item.get("length") or 0.0),
                    direction=str(item.get("direction") or ""),
                    body_bbox=body_bbox,
                )
            )
        return pins

    def get_elements_in_region(
        self,
        handle: SessionHandle,
        *,
        min_x: float = -2000.0,
        min_y: float = -2000.0,
        max_x: float = 5000.0,
        max_y: float = 5000.0,
        types: list[str] | None = None,
        page_name: str | None = None,
    ) -> list[CanvasElement]:
        """Read all schematic primitives (components, wires, net flags, labels, texts, shapes) on a page."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        payload: dict[str, Any] = {
            "projectId": handle.identity.project_id,
            "schematicName": sch_name,
            "pageName": pg_name,
            "region": {"minX": min_x, "minY": min_y, "maxX": max_x, "maxY": max_y},
        }
        if types:
            payload["types"] = types
        try:
            res = self.invoke_js(
                handle.session_id,
                "return await eda.sch_Document.getElementsInRegion(__CLI__.args);",
                args=payload,
                timeout_ms=30000,
            )
        except EdaCliError:
            return []
        if not isinstance(res, dict) or not res.get("ok"):
            return []
        out: list[CanvasElement] = []
        for item in res.get("value") or []:
            if not isinstance(item, dict):
                continue
            raw_line = item.get("line")
            parsed_line: list[list[float]] = []
            if isinstance(raw_line, list):
                for pt in raw_line:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        try:
                            parsed_line.append([float(pt[0]), float(pt[1])])
                        except (TypeError, ValueError):
                            continue
            out.append(
                CanvasElement(
                    primitive_id=str(item.get("primitiveId") or ""),
                    type=str(item.get("type") or ""),
                    designator=str(item.get("designator") or ""),
                    net=str(item.get("net") or ""),
                    text=str(item.get("text") or ""),
                    x=float(item["x"]) if item.get("x") is not None else None,
                    y=float(item["y"]) if item.get("y") is not None else None,
                    width=float(item["width"]) if item.get("width") is not None else None,
                    height=float(item["height"]) if item.get("height") is not None else None,
                    rotation=float(item.get("rotation") or 0.0),
                    line=parsed_line,
                    raw=item,
                )
            )
        return out

    # ------------------------------------------------------------------
    # Library APIs
    # ------------------------------------------------------------------

    def get_device_by_lcsc(self, handle: SessionHandle, lcsc_id: str) -> DeviceRecord:
        """Fetch full LCSC device properties (including JLCPCB Basic/Extended Part class)."""
        raw = self.invoke_js(
            handle.session_id,
            "return await eda.lib_Device.getByLcscIds(__CLI__.args.lcscId);",
            args={"lcscId": lcsc_id},
            timeout_ms=30000,
        )
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict) or not raw.get("uuid"):
            raise EdaCliError(f"未查到立创器件 {lcsc_id}", code="DEVICE_NOT_FOUND", details=raw)
        return _normalize_device_record(raw)

    def get_datasheet_urls_by_lcsc(
        self,
        handle: SessionHandle,
        lcsc_ids: list[str],
    ) -> dict[str, str]:
        """Batch-fetch `Datasheet` property URL hints for multiple LCSC IDs in a single JS call."""
        deduped = list(dict.fromkeys(str(i).strip().upper() for i in lcsc_ids if str(i).strip()))
        if not deduped:
            return {}
        try:
            raw = self.invoke_js(
                handle.session_id,
                """
const out = {};
for (const id of (__CLI__.args.lcscIds || [])) {
  try {
    const r = await eda.lib_Device.getByLcscIds(id);
    const rec = Array.isArray(r) ? r[0] : r;
    const props = (rec && (rec.otherProperty || rec.attributes)) || {};
    const ds = props.Datasheet || props.datasheet || '';
    if (ds) out[id] = String(ds).trim();
  } catch {}
}
return out;
""",
                args={"lcscIds": deduped},
                timeout_ms=45000,
            )
            if isinstance(raw, dict):
                return {str(k).strip().upper(): str(v).strip() for k, v in raw.items() if v}
        except EdaCliError:
            pass
        return {}

    def batch_search_devices(
        self,
        handle: SessionHandle,
        queries: list[dict[str, Any]],
        retries: int = 1,
    ) -> dict[str, list[DeviceRecord]]:
        """Search LCSC system library with automatic fallback to `lib_Device.search` in HALF_OFFLINE mode."""
        if not queries:
            return {}
        effective_queries = list(queries)
        padded = False
        if len(effective_queries) == 1:
            effective_queries.append({"wd": "10k 0603 basic", "limit": 1})
            padded = True

        target_wds = {q["wd"] for q in queries}
        for attempt in range(retries + 1):
            try:
                raw_groups = self.invoke_js(
                    handle.session_id,
                    """
const sysLibUuid = await eda.lib_LibrariesList.getSystemLibraryUuid();
const groups = await eda.lib_Device.batchSearchDevices({ queries: __CLI__.args.queries });
return { sysLibUuid, groups };
""",
                    args={"queries": effective_queries},
                    timeout_ms=45000,
                )
                sys_lib = raw_groups.get("sysLibUuid", "")
                out: dict[str, list[DeviceRecord]] = {}
                for grp in raw_groups.get("groups") or []:
                    wd = grp.get("wd", "")
                    if padded and wd not in target_wds:
                        continue
                    devs = []
                    for d in grp.get("devices") or []:
                        d_copy = dict(d)
                        d_copy.setdefault("libraryUuid", sys_lib)
                        devs.append(_normalize_device_record(d_copy))
                    out[wd] = devs
                return out
            except EdaCliError:
                if attempt < retries:
                    time.sleep(0.5)

        fallback_raw = self.invoke_js(
            handle.session_id,
            """
const sysLibUuid = await eda.lib_LibrariesList.getSystemLibraryUuid();
const out = {};
for (const q of __CLI__.args.queries) {
  const lim = Number(q.limit || 5);
  const items = await eda.lib_Device.search(q.wd, sysLibUuid, undefined, undefined, lim, 1);
  out[q.wd] = Array.isArray(items) ? items : [];
}
return { sysLibUuid, out };
""",
            args={"queries": queries},
            timeout_ms=60000,
        )
        sys_lib = fallback_raw.get("sysLibUuid", "")
        result: dict[str, list[DeviceRecord]] = {}
        for wd, items in (fallback_raw.get("out") or {}).items():
            recs: list[DeviceRecord] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_copy = dict(item)
                item_copy.setdefault("libraryUuid", sys_lib)
                recs.append(_normalize_device_record(item_copy))
            result[wd] = recs
        return result

    # ------------------------------------------------------------------
    # Source Write & Dual Barrier APIs (Multi-page aware)
    # ------------------------------------------------------------------

    def add_component(
        self,
        handle: SessionHandle,
        *,
        library_uuid: str,
        name: str,
        x: float,
        y: float,
        designator: str,
        rotation: int = 0,
        mirror: bool = False,
        page_name: str | None = None,
    ) -> dict[str, Any]:
        """Place a component via SCH_SourcePrimitiveComponent.add on the target schematic page."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveComponent.add(__CLI__.args);",
            args={
                "projectId": handle.identity.project_id,
                "schematicName": sch_name,
                "pageName": pg_name,
                "libraryUuid": library_uuid,
                "name": name,
                "x": x,
                "y": y,
                "designator": designator,
                "rotation": rotation,
                "mirror": mirror,
            },
            timeout_ms=45000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"放置器件失败: {res}", code="COMPONENT_ADD_FAILED", details=res)
        return res["value"]

    def replace_component(
        self,
        handle: SessionHandle,
        *,
        primitive_id: str,
        library_uuid: str,
        name: str,
        page_name: str | None = None,
    ) -> dict[str, Any]:
        """In-place replace component while preserving Unique ID, designator, and wiring."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveComponent.replace(__CLI__.args);",
            args={
                "projectId": handle.identity.project_id,
                "schematicName": sch_name,
                "pageName": pg_name,
                "primitiveId": primitive_id,
                "libraryUuid": library_uuid,
                "name": name,
            },
            timeout_ms=45000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"原地替换器件失败: {res}", code="COMPONENT_REPLACE_FAILED", details=res)
        return res["value"]

    def update_component(
        self,
        handle: SessionHandle,
        *,
        primitive_id: str,
        x: float | None = None,
        y: float | None = None,
        rotation: int | None = None,
        mirror: bool | None = None,
        designator: str | None = None,
        page_name: str | None = None,
    ) -> dict[str, Any]:
        """In-place update component geometry or designator via SCH_SourcePrimitiveComponent.update."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        payload: dict[str, Any] = {
            "projectId": handle.identity.project_id,
            "schematicName": sch_name,
            "pageName": pg_name,
            "primitiveId": primitive_id,
        }
        if x is not None:
            payload["x"] = float(x)
        if y is not None:
            payload["y"] = float(y)
        if rotation is not None:
            payload["rotation"] = int(rotation)
        if mirror is not None:
            payload["mirror"] = bool(mirror)
        if designator is not None:
            payload["designator"] = str(designator)
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveComponent.update(__CLI__.args);",
            args=payload,
            timeout_ms=30000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"更新器件位置/属性失败: {res}", code="COMPONENT_UPDATE_FAILED", details=res)
        return res["value"]

    def apply_component_display_labels(
        self,
        handle: SessionHandle,
        entries_by_page: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Normalize visible value/name labels on synthesized components (multi-page aware).

        Each entry must provide ``primitiveId``, ``designator``, ``valueCodes`` (Unicode code
        points of the desired label text), ``compact`` (place below the designator when the
        attribute has never been shown) and optional ``fallbackX`` / ``fallbackY`` coordinates.
        Text travels as Unicode code points because the CLI argument transport replaces raw
        non-ASCII characters with ``?``.
        """
        pages_payload: list[dict[str, Any]] = []
        for page_name, entries in entries_by_page.items():
            items: list[dict[str, Any]] = []
            for entry in entries or []:
                pid = str(entry.get("primitiveId") or "").strip()
                if not pid:
                    continue
                codes = entry.get("valueCodes") or []
                items.append(
                    {
                        "primitiveId": pid,
                        "designator": str(entry.get("designator") or "").strip(),
                        "valueCodes": [int(c) for c in codes],
                        "compact": bool(entry.get("compact", False)),
                        "fallbackX": entry.get("fallbackX"),
                        "fallbackY": entry.get("fallbackY"),
                        "forcePosition": bool(entry.get("forcePosition", False)),
                    }
                )
            if not items:
                continue
            _sch_name, _pg_name, target_uuid = handle.resolve_page(page_name)
            pages_payload.append(
                {
                    "pageName": page_name,
                    "pageUuid": target_uuid,
                    "items": items,
                }
            )
        if not pages_payload:
            return []

        raw = self.invoke_js(
            handle.session_id,
            r"""
const args = __CLI__.args;
const pages = args.pages || [];
const fromCodes = (codes) => String.fromCharCode(...(codes || []));
const openAndActivate = async (docUuid) => {
  const tabId = await eda.dmt_EditorControl.openDocument(docUuid);
  if (tabId) {
    if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
      await eda.dmt_EditorControl.activateDocument(tabId);
    }
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
  return tabId;
};
const findPageUuidByName = async (pageName) => {
  if (!pageName) return '';
  try {
    const schs = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
    for (const s of schs) {
      for (const p of (s.page || [])) {
        if (p && p.name === pageName && p.uuid) return String(p.uuid);
      }
    }
  } catch {}
  return '';
};
const stateOf = (obj, method, prop) => {
  try {
    if (obj && typeof obj[method] === 'function') return obj[method]();
  } catch {}
  return obj ? obj[prop] : undefined;
};
const attrKey = (a) => String(stateOf(a, 'getState_Key', 'key') || '');
const attrId = (a) => String(stateOf(a, 'getState_PrimitiveId', 'primitiveId') || stateOf(a, 'getId', 'id') || '');
const attrVisible = (a) => stateOf(a, 'getState_ValueVisible', 'valueVisible') === true;
const attrCoord = (a, method, prop) => {
  const v = stateOf(a, method, prop);
  return (typeof v === 'number' && Number.isFinite(v)) ? v : null;
};
const readAttrs = async (pid, designator) => {
  let attrs = [];
  if (pid) {
    try { attrs = (await eda.sch_PrimitiveAttribute.getAll(pid)) || []; } catch { attrs = []; }
  }
  if ((!attrs || attrs.length === 0) && designator) {
    try {
      const comps = (await eda.sch_PrimitiveComponent.getAll()) || [];
      for (const c of comps) {
        const d = String(stateOf(c, 'getState_Designator', 'designator') || '').trim();
        if (d === designator) {
          const realId = String(
            stateOf(c, 'getState_PrimitiveId', 'primitiveId') || stateOf(c, 'getId', 'id') || ''
          ).trim();
          if (realId) {
            pid = realId;
            attrs = (await eda.sch_PrimitiveAttribute.getAll(realId)) || [];
          }
          break;
        }
      }
    } catch {}
  }
  return { pid, attrs };
};

let prevUuid = '';
try { prevUuid = (await eda.dmt_SelectControl.getCurrentDocumentInfo())?.uuid || ''; } catch {}
let curUuid = prevUuid;
const results = [];
for (const pg of pages) {
  let targetUuid = String(pg.pageUuid || '');
  if (!targetUuid) targetUuid = await findPageUuidByName(pg.pageName);
  if (targetUuid && targetUuid !== curUuid) {
    await openAndActivate(targetUuid);
    curUuid = targetUuid;
  }
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
  for (const item of (pg.items || [])) {
    let pid = String(item.primitiveId || '');
    const displayText = fromCodes(item.valueCodes);
    let attrs = [];
    try {
      const got = await readAttrs(pid, item.designator);
      pid = got.pid || pid;
      attrs = got.attrs || [];
    } catch (e) {
      results.push({ primitiveId: pid, designator: item.designator || '', ok: false, error: String(e && e.message || e) });
      continue;
    }
    const nameAttr = attrs.find(a => attrKey(a) === 'Name');
    const valueAttr = attrs.find(a => attrKey(a) === 'Value');
    const desAttr = attrs.find(a => attrKey(a) === 'Designator');
    const target = nameAttr || valueAttr;
    const other = nameAttr ? valueAttr : nameAttr;
    if (!target) {
      results.push({ primitiveId: pid, designator: item.designator || '', ok: false, error: 'NO_NAME_OR_VALUE_ATTR' });
      continue;
    }
    const wasVisible = attrVisible(target);
    const oldX = attrCoord(target, 'getState_X', 'x');
    const oldY = attrCoord(target, 'getState_Y', 'y');
    const props = { value: displayText, valueVisible: true };
    if (
      item.forcePosition &&
      typeof item.fallbackX === 'number' &&
      typeof item.fallbackY === 'number'
    ) {
      props.x = item.fallbackX;
      props.y = item.fallbackY;
    } else if (!(wasVisible && oldX !== null && oldY !== null)) {
      let px = null;
      let py = null;
      if (item.compact && desAttr) {
        const dx = attrCoord(desAttr, 'getState_X', 'x');
        const dy = attrCoord(desAttr, 'getState_Y', 'y');
        if (dx !== null && dy !== null) {
          px = dx;
          py = dy - 10;
        }
      }
      if ((px === null || py === null) && typeof item.fallbackX === 'number' && typeof item.fallbackY === 'number') {
        px = item.fallbackX;
        py = item.fallbackY;
      }
      if (px !== null && py !== null) {
        props.x = px;
        props.y = py;
      }
    }
    try {
      const targetId = attrId(target) || target;
      const modified = await eda.sch_PrimitiveAttribute.modify(targetId, props);
      if (other && attrVisible(other)) {
        const otherId = attrId(other) || other;
        await eda.sch_PrimitiveAttribute.modify(otherId, { valueVisible: false });
      }
      results.push({
        primitiveId: pid,
        designator: item.designator || '',
        targetKey: attrKey(target),
        value: displayText,
        ok: Boolean(modified),
        pageName: pg.pageName || '',
      });
    } catch (e) {
      results.push({
        primitiveId: pid,
        designator: item.designator || '',
        targetKey: attrKey(target),
        ok: false,
        error: String(e && e.message || e),
      });
    }
  }
}
await eda.sch_Document.save();
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
if (prevUuid && prevUuid !== curUuid) {
  try { await openAndActivate(prevUuid); } catch {}
}
return { results };
""",
            args={"pages": pages_payload},
            timeout_ms=90000,
        )
        if not isinstance(raw, dict):
            raise EdaCliError(f"设置器件值标签返回格式异常: {raw!r}", code="COMPONENT_LABEL_FAILED", details=raw)
        return list(raw.get("results") or [])

    def remove_component(
        self,
        handle: SessionHandle,
        *,
        primitive_id: str,
        page_name: str | None = None,
    ) -> bool:
        """Remove a schematic component via SCH_SourcePrimitiveComponent.remove."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveComponent.remove(__CLI__.args);",
            args={
                "projectId": handle.identity.project_id,
                "schematicName": sch_name,
                "pageName": pg_name,
                "primitiveId": primitive_id,
            },
            timeout_ms=30000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"删除器件失败: {res}", code="COMPONENT_REMOVE_FAILED", details=res)
        return True

    def create_schematic_page(
        self,
        handle: SessionHandle,
        *,
        page_name: str | None = None,
    ) -> PageIdentity:
        """Create a new schematic page inside the active schematic, optionally renaming it."""
        sch_uuid = handle.identity.schematic_uuid
        if not sch_uuid:
            raise EdaCliError("当前会话缺少 schematic_uuid，无法新建原理图图页。", code="PAGE_CREATE_FAILED")
        res = self.invoke_js(
            handle.session_id,
            """
const args = __CLI__.args;
const newUuid = await eda.dmt_Schematic.createSchematicPage(args.schematicUuid);
if (!newUuid) {
  throw new Error('CREATE_PAGE_RETURNED_EMPTY');
}
const openAndActivate = async (docUuid) => {
  const tabId = await eda.dmt_EditorControl.openDocument(docUuid);
  if (tabId) {
    if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
      await eda.dmt_EditorControl.activateDocument(tabId);
    }
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
  return tabId;
};
await openAndActivate(newUuid);
if (args.pageName) {
  try {
    await eda.dmt_Schematic.modifySchematicPageName(newUuid, args.pageName);
  } catch {}
}
await eda.sch_Document.save();
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
let resolvedName = '';
try {
  const schs = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
  for (const s of schs) {
    for (const p of (s.page || [])) {
      if (p && p.uuid === newUuid && p.name) {
        resolvedName = String(p.name);
        break;
      }
    }
    if (resolvedName) break;
  }
} catch {}
if (!resolvedName) {
  const allPages = (await eda.dmt_Schematic.getAllSchematicPagesInfo()) || [];
  const hit = allPages.find(p => p && p.uuid === newUuid) || null;
  resolvedName = String(hit?.name || '');
}
return {
  pageUuid: String(newUuid),
  pageName: resolvedName || args.pageName || 'P2',
};
""",
            args={"schematicUuid": sch_uuid, "pageName": (page_name or "").strip()},
            timeout_ms=60000,
        )
        actual_uuid = str((res or {}).get("pageUuid") or "")
        actual_name = str((res or {}).get("pageName") or page_name or "P2")
        if not actual_uuid:
            raise EdaCliError(f"创建原理图图页失败: {res}", code="PAGE_CREATE_FAILED", details=res)
        page_id = PageIdentity(
            schematic_uuid=sch_uuid,
            schematic_name=handle.identity.schematic_name,
            page_uuid=actual_uuid,
            page_name=actual_name,
        )
        if not any(p.page_uuid == actual_uuid for p in handle.pages):
            handle.pages.append(page_id)
        return page_id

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
        border_color: str = "#4A6FA5",
        title_color: str = "#2B4C7E",
    ) -> dict[str, Any]:
        """Draw a dashed functional zone frame plus Chinese title/subtitle text on the target page.

        Non-ASCII text is passed to the editor as Unicode code-point arrays and reconstructed in JS
        (the CLI argument transport replaces raw non-ASCII characters with ``?``). A CJK-capable
        font name is set so Chinese labels serialize/display correctly.
        """
        _sch_name, _pg_name, target_uuid = handle.resolve_page(page_name)
        left = float(min(x0, x1))
        right = float(max(x0, x1))
        bottom = float(min(y0, y1))
        top = float(max(y0, y1))
        width = max(20.0, right - left)
        height = max(20.0, top - bottom)
        title_s = title.strip()
        subtitle_s = subtitle.strip()
        res = self.invoke_js(
            handle.session_id,
            """
const args = __CLI__.args;
const fromCodes = (codes) => String.fromCharCode(...(codes || []));
const titleText = fromCodes(args.titleCodes);
const subtitleText = fromCodes(args.subtitleCodes);
let prevUuid = '';
try { prevUuid = (await eda.dmt_SelectControl.getCurrentDocumentInfo())?.uuid || ''; } catch {}
const openAndActivate = async (docUuid) => {
  const tabId = await eda.dmt_EditorControl.openDocument(docUuid);
  if (tabId) {
    if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
      await eda.dmt_EditorControl.activateDocument(tabId);
    }
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
  return tabId;
};
const needSwitch = Boolean(args.targetUuid && args.targetUuid !== prevUuid);
if (needSwitch) {
  await openAndActivate(args.targetUuid);
}
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
const rect = await eda.sch_PrimitiveRectangle.create(
  args.left,
  args.top,
  args.width,
  args.height,
  4,
  0,
  args.borderColor,
  'none',
  1,
  1,
  'None',
);
let titlePrim = null;
let subtitlePrim = null;
if (titleText) {
  titlePrim = await eda.sch_PrimitiveText.create(
    args.left + 14,
    args.top - 10,
    titleText,
    0,
    args.titleColor,
    'Microsoft YaHei',
    16,
    true,
    false,
    false,
    1,
  );
}
if (subtitleText) {
  subtitlePrim = await eda.sch_PrimitiveText.create(
    args.left + 14,
    args.top - 32,
    subtitleText,
    0,
    args.titleColor,
    'Microsoft YaHei',
    11,
    false,
    false,
    false,
    1,
  );
}
await eda.sch_Document.save();
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
if (needSwitch && prevUuid) {
  await openAndActivate(prevUuid);
}
return {
  rectOk: Boolean(rect),
  textOk: titleText ? Boolean(titlePrim) : false,
  subtitleOk: subtitleText ? Boolean(subtitlePrim) : true,
};
""",
            args={
                "targetUuid": target_uuid,
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "titleCodes": [ord(ch) for ch in title_s],
                "subtitleCodes": [ord(ch) for ch in subtitle_s],
                "borderColor": border_color,
                "titleColor": title_color,
            },
            timeout_ms=60000,
        )
        if not isinstance(res, dict):
            return {"rectOk": False, "textOk": False, "subtitleOk": False}
        return res

    def batch_source_draw(
        self,
        handle: SessionHandle,
        ops: list[dict[str, Any]],
        *,
        page_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Execute a batch of Source API wire / net_flag / net_label operations in a single CLI invoke."""
        if not ops:
            return []
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        res = self.invoke_js(
            handle.session_id,
            """
const args = __CLI__.args;
const base = {
  projectId: args.projectId,
  schematicName: args.schematicName,
  pageName: args.pageName,
};
const results = [];
for (let i = 0; i < (args.ops || []).length; i++) {
  const op = args.ops[i];
  let r = null;
  if (op.op === 'wire') {
    const payload = { ...base, line: op.points };
    if (op.net) payload.net = op.net;
    r = await eda.sch_SourcePrimitiveWire.add(payload);
  } else if (op.op === 'net_flag') {
    r = await eda.sch_SourcePrimitiveComponent.addNetFlag({
      ...base,
      type: op.flag_type,
      net: op.net,
      x: op.x,
      y: op.y,
      rotation: op.rotation || 0,
      mirror: Boolean(op.mirror),
    });
  } else if (op.op === 'net_label') {
    r = await eda.sch_SourcePrimitiveAttribute.addNetLabel({
      ...base,
      x: op.x,
      y: op.y,
      net: op.net,
      rotation: op.rotation || 0,
    });
  } else {
    throw new Error('UNKNOWN_BATCH_OP: ' + String(op.op));
  }
  if (!r || !r.ok) {
    throw new Error(`BATCH_OP_FAILED[${i} ${op.op} ${op.net || ''}]: ` + JSON.stringify(r));
  }
  results.push(r.value || { ok: true });
}
return results;
""",
            args={
                "projectId": handle.identity.project_id,
                "schematicName": sch_name,
                "pageName": pg_name,
                "ops": ops,
            },
            timeout_ms=60000,
        )
        return list(res) if isinstance(res, list) else []

    def add_wire(
        self,
        handle: SessionHandle,
        *,
        points: list[list[float]],
        net: str | None = None,
        page_name: str | None = None,
    ) -> dict[str, Any]:
        """Draw orthogonal schematic wire via SCH_SourcePrimitiveWire.add."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        payload: dict[str, Any] = {
            "projectId": handle.identity.project_id,
            "schematicName": sch_name,
            "pageName": pg_name,
            "line": points,
        }
        if net:
            payload["net"] = net
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveWire.add(__CLI__.args);",
            args=payload,
            timeout_ms=30000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"创建导线失败: {res}", code="WIRE_ADD_FAILED", details=res)
        return res["value"]

    def add_canvas_wires(
        self,
        handle: SessionHandle,
        *,
        segments: list[list[list[float]]],
        net: str | None = None,
        page_name: str | None = None,
    ) -> int:
        """Draw multi-branch / T-junction wires via `sch_PrimitiveWire.create` so JLCEDA auto-places Junction dots.

        Automatically switches to the target page when needed, saves to disk, and restores the prior tab.
        """
        if not segments:
            return 0
        _sch_name, _pg_name, target_uuid = handle.resolve_page(page_name)
        flat_segments: list[list[float]] = []
        for poly in segments:
            flat: list[float] = []
            for pt in poly:
                flat.extend([float(pt[0]), float(pt[1])])
            if len(flat) >= 4:
                flat_segments.append(flat)
        if not flat_segments:
            return 0
        res = self.invoke_js(
            handle.session_id,
            """
const args = __CLI__.args;
let prevUuid = '';
try { prevUuid = (await eda.dmt_SelectControl.getCurrentDocumentInfo())?.uuid || ''; } catch {}
const openAndActivate = async (docUuid) => {
  const tabId = await eda.dmt_EditorControl.openDocument(docUuid);
  if (tabId) {
    if (typeof eda.dmt_EditorControl.activateDocument === 'function') {
      await eda.dmt_EditorControl.activateDocument(tabId);
    }
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
  return tabId;
};
const needSwitch = Boolean(args.targetUuid && args.targetUuid !== prevUuid);
if (needSwitch) {
  await openAndActivate(args.targetUuid);
}
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
let created = 0;
for (const line of (args.segments || [])) {
  const w = args.net
    ? await eda.sch_PrimitiveWire.create(line, args.net)
    : await eda.sch_PrimitiveWire.create(line);
  if (w) created += 1;
}
await eda.sch_Document.save();
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
if (needSwitch && prevUuid) {
  await openAndActivate(prevUuid);
}
return { created };
""",
            args={"targetUuid": target_uuid, "segments": flat_segments, "net": net or ""},
            timeout_ms=60000,
        )
        return int((res or {}).get("created") or 0)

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
    ) -> dict[str, Any]:
        """Place a native schematic Power/Ground NetFlag symbol (`Power`, `Ground`, `AnalogGround`, `ProtectGround`)."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveComponent.addNetFlag(__CLI__.args);",
            args={
                "projectId": handle.identity.project_id,
                "schematicName": sch_name,
                "pageName": pg_name,
                "type": flag_type,
                "net": net,
                "x": x,
                "y": y,
                "rotation": rotation,
                "mirror": mirror,
            },
            timeout_ms=30000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"放置电源/地符号失败 ({flag_type}:{net}): {res}", code="NETFLAG_ADD_FAILED", details=res)
        return res["value"] if isinstance(res.get("value"), dict) else {"primitiveId": str(res.get("value") or "")}

    def add_net_label(
        self,
        handle: SessionHandle,
        *,
        x: float,
        y: float,
        net: str,
        rotation: int = 0,
        page_name: str | None = None,
    ) -> dict[str, Any]:
        """Attach a schematic net label at exact wire endpoint coordinates."""
        sch_name, pg_name, _ = handle.resolve_page(page_name)
        res = self.invoke_js(
            handle.session_id,
            "return await eda.sch_SourcePrimitiveAttribute.addNetLabel(__CLI__.args);",
            args={
                "projectId": handle.identity.project_id,
                "schematicName": sch_name,
                "pageName": pg_name,
                "x": x,
                "y": y,
                "net": net,
                "rotation": rotation,
            },
            timeout_ms=30000,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            raise EdaCliError(f"创建网络标签失败: {res}", code="NETLABEL_ADD_FAILED", details=res)
        return res["value"]

    def save_and_sync(self, handle: SessionHandle, timeout_ms: int = 45000) -> dict[str, Any]:
        """Flush any unsaved edits in an attached GUI window to disk and await dual barriers."""
        try:
            self.invoke_js(
                handle.session_id,
                "try { await eda.sch_Document.save(); } catch {} return { saved: true };",
                timeout_ms=30000,
            )
        except EdaCliError as exc:
            # The barriers below are what decide whether the window is in sync; the save request alone is not.
            logger.debug("Save request for session %s failed: %s", handle.session_id, exc)
        return self.wait_dual_barriers(handle, timeout_ms=timeout_ms)

    def wait_dual_barriers(self, handle: SessionHandle, timeout_ms: int = 45000) -> dict[str, Any]:
        """Await both canvas consistency (for DRC/Netlist) and disk persistence (for eprj3)."""
        res = self.invoke_js(
            handle.session_id,
            """
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: __CLI__.args.timeoutMs });
const persist = await eda.sch_SourceDocument.waitForPersistReady({
  projectId: __CLI__.args.projectId,
  timeoutMs: __CLI__.args.timeoutMs,
});
if (!consistent || !consistent.ok) {
  throw new Error('CANVAS_BARRIER_FAILED: ' + JSON.stringify(consistent));
}
if (!persist || !persist.ok) {
  throw new Error('PERSIST_BARRIER_FAILED: ' + JSON.stringify(persist));
}
return { consistent, persist };
""",
            args={"projectId": handle.identity.project_id, "timeoutMs": timeout_ms},
            timeout_ms=timeout_ms * 2 + 10000,
        )
        return res

    def format_validate(self, file_path: Path, lenient: bool = False) -> FormatValidationReport:
        """Run official `lceda-pro format validate --file <path>` static verifier."""
        args = ["format", "validate", "--file", str(file_path.resolve())]
        if lenient:
            args.extend(["--lenient", "true"])
        res = self._run_cli(args, timeout=30)
        val = res.get("value") or {}
        problems = val.get("problems") or []
        summary = val.get("summary") or {}
        err_count = int(summary.get("errors") or sum(1 for p in problems if str(p.get("severity", "")).upper() == "ERROR"))
        warn_count = int(summary.get("warnings") or sum(1 for p in problems if str(p.get("severity", "")).upper() == "WARNING"))
        return FormatValidationReport(
            ok=bool(res.get("ok") and val.get("ok", False)),
            file_path=str(file_path.resolve()),
            record_count=int((val.get("input") or {}).get("records") or 0),
            error_count=err_count,
            warn_count=warn_count,
            problems=problems,
        )

    def export_png(
        self,
        handle: SessionHandle,
        out_path: Path,
        width: int = 1600,
        *,
        page_name: str | None = None,
    ) -> Path | None:
        """Export schematic page as a genuine PNG image via `eda.sch_ManufactureData.getPngFile`.

        JLCEDA Pro v4.1.128 returns a raw PNG for single-page schematics and a ZIP archive
        containing one PNG per page (`SCH_<sch>_<idx>-<page>_<date>.png`) for multi-page
        schematics. This method transparently unpacks the matching page PNG when a ZIP is returned.
        """
        try:
            raw = self.invoke_js(
                handle.session_id,
                """
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });
const file = await eda.sch_ManufactureData.getPngFile('schematic.png', { width: Number(__CLI__.args.width || 1600) });
if (!file) return { ok: false, reason: 'EMPTY_FILE' };
const buf = await file.arrayBuffer();
const bytes = new Uint8Array(buf);
let binary = '';
const chunkSize = 0x8000;
for (let i = 0; i < bytes.length; i += chunkSize) {
  binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
}
return { ok: true, name: file.name || 'schematic.png', mime: file.type || 'image/png', b64: btoa(binary) };
""",
                args={"width": width},
                timeout_ms=60000,
            )
            if not isinstance(raw, dict) or not raw.get("ok") or not raw.get("b64"):
                return None
            payload = base64.b64decode(raw["b64"])
            if payload[:4] == b"PK\x03\x04":
                target_pg = (page_name or handle.identity.page_name or "").strip().lower()
                with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                    png_members = [n for n in zf.namelist() if n.lower().endswith(".png")]
                    if not png_members:
                        return None
                    chosen = png_members[0]
                    if target_pg:
                        for member in png_members:
                            ml = member.lower()
                            if f"-{target_pg}_" in ml or f"-{target_pg}." in ml or f"_{target_pg}_" in ml:
                                chosen = member
                                break
                    payload = zf.read(chosen)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(payload)
            return out_path
        except (EdaCliError, OSError, ValueError, TypeError, zipfile.BadZipFile) as exc:
            logger.warning("Page %s could not be exported to %s: %s", page_name or handle.identity.page_name, out_path, exc)
            return None
