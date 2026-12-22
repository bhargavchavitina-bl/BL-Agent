"""Phase 1 Office & OS Pack: native-app-first launch, Notepad/Word/Excel/PPTX, and OS controls."""

from __future__ import annotations

import logging
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from orchestrator.adapters.document_writer import WriteMode, write_to_notepad, write_to_word
from orchestrator.core.app_tab_registry import AppTabRegistry
from orchestrator.core.target_resolver import resolve_target
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import format_install_hint
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.router import CapabilityRouter

logger = logging.getLogger(__name__)


def _default_output_path(target_file: str | None, stem: str, suffix: str) -> Path:
    if target_file:
        p = Path(target_file).expanduser()
        return p if p.suffix.lower() == suffix else p.with_suffix(suffix)
    return Path.home() / "Documents" / f"{stem}_{int(time.time())}{suffix}"


def _missing_pkg_envelope(job_id: str, capability: str, pkg: str) -> TaskEnvelope:
    hint = format_install_hint(pkg)
    return TaskEnvelope(
        job_id=job_id,
        capability=capability,
        status="blocked",
        verified=False,
        error=f"Optional library '{pkg}' is not installed. Install with: {hint}",
        summary=f"Missing optional library '{pkg}' — install with: {hint}",
    )


class OfficeOSPack:
    """Registers os.* and office.* capabilities with lazy optional imports and ArtifactBus registration."""

    PACK_NAME = "office_os_pack"

    def __init__(
        self,
        *,
        executor: Any = None,
        artifact_bus: ArtifactBus | None = None,
        app_tab_registry: AppTabRegistry | None = None,
    ) -> None:
        self.executor = executor
        self.artifact_bus = artifact_bus
        self.app_tab_registry = app_tab_registry or (
            getattr(executor, "app_tab_registry", None) if executor is not None else AppTabRegistry()
        )

    def register(self, router: CapabilityRouter) -> None:
        router.register("os.launch_app", self.PACK_NAME, self.launch_app)
        router.register("os.system_control", self.PACK_NAME, self.system_control)
        router.register("os.file_op", self.PACK_NAME, self.file_op)
        router.register("office.write_notepad", self.PACK_NAME, self.write_notepad)
        router.register("office.write_word", self.PACK_NAME, self.write_word)
        router.register("office.write_excel", self.PACK_NAME, self.write_excel)
        router.register("office.write_pptx", self.PACK_NAME, self.write_pptx)

    def _register_file_artifact(
        self,
        env: TaskEnvelope,
        session_id: str,
        kind: str,
        file_path: Path,
    ) -> None:
        if not session_id or self.artifact_bus is None:
            return
        art = self.artifact_bus.register(
            session_id,
            kind,
            file_path.name,
            str(file_path),
            metadata={"size_bytes": file_path.stat().st_size if file_path.is_file() else 0},
        )
        env.artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})

    async def launch_app(
        self,
        *,
        job_id: str,
        app_name: str,
        raw_utterance: str = "",
        running_windows: list[tuple[int, str, str]] | None = None,
        open_browser_tabs: list[dict[str, Any]] | None = None,
        emit: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        indexer = getattr(self.executor, "app_indexer", None) if self.executor is not None else None
        extra_hosts = getattr(self.executor, "extra_protected_hosts", None) if self.executor is not None else None
        resolution = resolve_target(
            app_name,
            raw_utterance=raw_utterance or app_name,
            app_tab_registry=self.app_tab_registry,
            app_indexer=indexer,
            running_windows=running_windows,
            open_browser_tabs=open_browser_tabs,
            extra_protected_hosts=extra_hosts,
        )
        launch_cmd = ""
        if resolution.app_entry is not None:
            target = str(resolution.app_entry.launch_target or "")
            if resolution.app_entry.launch_kind == "uwp" or ("!" in target and "\\" not in target):
                launch_cmd = f"explorer.exe shell:AppsFolder\\{target}"
            else:
                launch_cmd = target

        if self.executor is None:
            status = "success" if resolution.resolved_mode in {"native_app", "existing_tab"} else "partial"
            return TaskEnvelope(
                job_id=job_id,
                capability="os.launch_app",
                status=status,
                verified=status == "success",
                evidence={
                    "resolved_mode": resolution.resolved_mode,
                    "native_hwnd": resolution.native_hwnd,
                    "site_domain": resolution.site_domain,
                    "launch_command": launch_cmd,
                    "force_web": resolution.force_web,
                    "force_native": resolution.force_native,
                    "trace": resolution.trace,
                },
                summary=resolution.trace or f"Resolved '{app_name}' -> {resolution.resolved_mode}",
            )

        raw = await self.executor.launch_or_focus_app(
            app_name=app_name,
            emit=emit,
            skip_permission=True,
        )
        env = TaskEnvelope.from_legacy_result("os.launch_app", raw, job_id=job_id)
        env.evidence.setdefault("resolved_mode", resolution.resolved_mode)
        if launch_cmd:
            env.evidence.setdefault("launch_command", launch_cmd)
        return env

    async def system_control(
        self,
        *,
        job_id: str,
        action: str,
        value: Any = None,
        emit: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        act = str(action or "").strip().lower()
        # Battery/system info via lazy WMI (Windows only)
        if act in {"battery", "system_info"}:
            if sys.platform != "win32":
                return TaskEnvelope(
                    job_id=job_id,
                    capability="os.system_control",
                    status="not_implemented",
                    verified=False,
                    error=f"WMI '{act}' query is only supported on Windows (current platform: {sys.platform}).",
                    summary=f"'{act}' is not implemented on {sys.platform}.",
                )
            try:
                import wmi  # type: ignore[import-not-found]

                c = wmi.WMI()
                if act == "battery":
                    bats = c.Win32_Battery()
                    info = [
                        {"charge_percent": getattr(b, "EstimatedChargeRemaining", None), "status": getattr(b, "BatteryStatus", None)}
                        for b in bats
                    ]
                    return TaskEnvelope(
                        job_id=job_id,
                        capability="os.system_control",
                        status="success",
                        verified=True,
                        evidence={"batteries": info},
                        summary=f"Battery status retrieved ({len(info)} battery device(s)).",
                    )
                os_info = c.Win32_OperatingSystem()
                caption = getattr(os_info[0], "Caption", "Windows") if os_info else "Windows"
                return TaskEnvelope(
                    job_id=job_id,
                    capability="os.system_control",
                    status="success",
                    verified=True,
                    evidence={"os": str(caption)},
                    summary=f"OS: {caption}",
                )
            except ImportError:
                return _missing_pkg_envelope(job_id, "os.system_control", "WMI")
            except Exception as exc:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="os.system_control",
                    status="blocked",
                    verified=False,
                    error=str(exc),
                    summary=f"System info query failed: {exc}",
                )

        if act == "brightness_set" and self.executor is None:
            if sys.platform != "win32":
                return TaskEnvelope(
                    job_id=job_id,
                    capability="os.system_control",
                    status="not_implemented",
                    verified=False,
                    error=f"Brightness control is only supported on Windows (current platform: {sys.platform}).",
                    summary=f"Brightness control is not implemented on {sys.platform}.",
                )
            try:
                import screen_brightness_control as sbc  # type: ignore[import-not-found]

                level = max(0, min(100, int(value)))
                sbc.set_brightness(level)
                return TaskEnvelope(
                    job_id=job_id,
                    capability="os.system_control",
                    status="success",
                    verified=True,
                    evidence={"brightness": level},
                    summary=f"Brightness set to {level}%.",
                )
            except ImportError:
                return _missing_pkg_envelope(job_id, "os.system_control", "screen-brightness-control")

        if self.executor is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="os.system_control",
                status="blocked",
                verified=False,
                error="Local OS executor is unavailable.",
                summary=f"Cannot run system_control('{act}') without local OS executor.",
            )
        raw = await self.executor.system_control(action=action, value=value, emit=emit, skip_permission=True)
        return TaskEnvelope.from_legacy_result("os.system_control", raw, job_id=job_id)

    async def file_op(
        self,
        *,
        job_id: str,
        action: str,
        path: str,
        destination: str | None = None,
        approved: bool = False,
        bulk_count: int = 1,
        session_id: str = "",
        **_kwargs: Any,
    ) -> TaskEnvelope:
        act = str(action or "").strip().lower()
        src = Path(path).expanduser()
        # Tier 2 safety gate: bulk moves or deletes ALWAYS pause for approval unless explicitly approved
        if (act in {"delete", "remove"} or (act in {"move", "organize"} and bulk_count > 1)) and not approved:
            return TaskEnvelope(
                job_id=job_id,
                capability="os.file_op",
                status="awaiting_approval",
                verified=False,
                evidence={"action": act, "path": str(src), "bulk_count": bulk_count},
                error="Explicit approval required before deleting or bulk-moving files.",
                summary=f"Awaiting approval to {act} '{src.name}'.",
            )
        if act == "copy" and destination:
            dst = Path(destination).expanduser()
            if not src.exists():
                return TaskEnvelope(
                    job_id=job_id,
                    capability="os.file_op",
                    status="not_found",
                    verified=False,
                    error=f"Source path not found: {src}",
                    summary=f"Source '{src.name}' not found.",
                )
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(dst))
            env = TaskEnvelope(
                job_id=job_id,
                capability="os.file_op",
                status="success",
                verified=dst.exists(),
                evidence={"output_path": str(dst), "action": "copy"},
                summary=f"Copied '{src.name}' to '{dst}'.",
            )
            self._register_file_artifact(env, session_id, "file", dst)
            return env
        if act == "rename" and destination:
            dst = Path(destination).expanduser()
            if not src.exists():
                return TaskEnvelope(
                    job_id=job_id,
                    capability="os.file_op",
                    status="not_found",
                    verified=False,
                    error=f"Source path not found: {src}",
                    summary=f"Source '{src.name}' not found.",
                )
            src.rename(dst)
            env = TaskEnvelope(
                job_id=job_id,
                capability="os.file_op",
                status="success",
                verified=dst.exists(),
                evidence={"output_path": str(dst), "action": "rename"},
                summary=f"Renamed '{src.name}' to '{dst.name}'.",
            )
            self._register_file_artifact(env, session_id, "file", dst)
            return env
        return TaskEnvelope(
            job_id=job_id,
            capability="os.file_op",
            status="blocked",
            verified=False,
            error=f"Unsupported or incomplete file_op: {act}",
            summary=f"Cannot execute file operation '{act}'.",
        )

    async def write_notepad(
        self,
        *,
        job_id: str,
        content: str,
        mode: WriteMode = "append",
        approved: bool = False,
        send_hotkey_fn: Any = None,
        read_text_fn: Any = None,
        focus_editor_fn: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        # Pause for approval before overwriting substantial existing text
        if mode == "replace" and not approved and callable(read_text_fn):
            existing = read_text_fn() or ""
            if len(str(existing).strip()) >= 40:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="office.write_notepad",
                    status="awaiting_approval",
                    verified=False,
                    evidence={"existing_chars": len(str(existing)), "mode": "replace"},
                    error="Explicit approval required before replacing substantial text in Notepad.",
                    summary="Awaiting approval before overwriting existing Notepad content.",
                )
        raw = write_to_notepad(
            content,
            mode=mode,
            send_hotkey_fn=send_hotkey_fn,
            read_text_fn=read_text_fn,
            focus_editor_fn=focus_editor_fn,
        )
        return TaskEnvelope.from_legacy_result("office.write_notepad", raw, job_id=job_id)

    async def write_word(
        self,
        *,
        job_id: str,
        content: str,
        target_file: str | None = None,
        mode: WriteMode = "append",
        format_hints: dict[str, Any] | None = None,
        session_id: str = "",
        open_file_fn: Any = None,
        send_hotkey_fn: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        # Explicitly detect missing python-docx when writing a .docx file to disk
        if target_file:
            try:
                import docx  # noqa: F401
            except ImportError:
                return _missing_pkg_envelope(job_id, "office.write_word", "python-docx")

        raw = write_to_word(
            content,
            target_file=target_file,
            mode=mode,
            format_hints=format_hints,
            send_hotkey_fn=send_hotkey_fn,
            open_file_fn=open_file_fn or (lambda _p: None),
        )
        env = TaskEnvelope.from_legacy_result("office.write_word", raw, job_id=job_id)
        out_p = env.evidence.get("output_path")
        if out_p and Path(str(out_p)).is_file():
            env.verified = Path(str(out_p)).stat().st_size > 0
            self._register_file_artifact(env, session_id, "document_docx", Path(str(out_p)))
        return env

    async def write_excel(
        self,
        *,
        job_id: str,
        sheets: dict[str, list[list[Any]]],
        target_file: str | None = None,
        session_id: str = "",
        **_kwargs: Any,
    ) -> TaskEnvelope:
        try:
            import openpyxl  # type: ignore[import-not-found]
        except ImportError:
            return _missing_pkg_envelope(job_id, "office.write_excel", "openpyxl")

        out_path = _default_output_path(target_file, "workbook", ".xlsx")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        first = True
        for sheet_name, rows in (sheets or {"Sheet1": []}).items():
            ws = wb.active if first else wb.create_sheet(title=str(sheet_name)[:31])
            if first:
                ws.title = str(sheet_name)[:31]
                first = False
            for row in rows:
                ws.append(list(row))
        wb.save(str(out_path))
        ok = out_path.is_file() and out_path.stat().st_size > 0
        env = TaskEnvelope(
            job_id=job_id,
            capability="office.write_excel",
            status="success" if ok else "failed",
            verified=ok,
            evidence={"output_path": str(out_path), "sheets": list((sheets or {"Sheet1": []}).keys())},
            summary=f"Saved Excel workbook '{out_path.name}' ({len(sheets or {})} sheet(s)).",
        )
        if ok:
            self._register_file_artifact(env, session_id, "spreadsheet_xlsx", out_path)
        return env

    async def write_pptx(
        self,
        *,
        job_id: str,
        slides: list[dict[str, Any]],
        target_file: str | None = None,
        session_id: str = "",
        **_kwargs: Any,
    ) -> TaskEnvelope:
        try:
            from pptx import Presentation  # type: ignore[import-not-found]
        except ImportError:
            return _missing_pkg_envelope(job_id, "office.write_pptx", "python-pptx")

        out_path = _default_output_path(target_file, "presentation", ".pptx")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        prs = Presentation()
        for slide_spec in slides or []:
            layout_idx = 0 if not slide_spec.get("bullets") else 1
            layout = prs.slide_layouts[min(layout_idx, len(prs.slide_layouts) - 1)]
            slide = prs.slides.add_slide(layout)
            if slide.shapes.title is not None:
                slide.shapes.title.text = str(slide_spec.get("title") or "")
            bullets = slide_spec.get("bullets") or []
            if bullets and len(slide.placeholders) > 1:
                tf = slide.placeholders[1].text_frame
                tf.clear()
                for idx, bullet in enumerate(bullets):
                    p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
                    p.text = str(bullet)
        prs.save(str(out_path))
        ok = out_path.is_file() and out_path.stat().st_size > 0
        env = TaskEnvelope(
            job_id=job_id,
            capability="office.write_pptx",
            status="success" if ok else "failed",
            verified=ok,
            evidence={"output_path": str(out_path), "slide_count": len(slides or [])},
            summary=f"Saved PowerPoint '{out_path.name}' ({len(slides or [])} slide(s)).",
        )
        if ok:
            self._register_file_artifact(env, session_id, "presentation_pptx", out_path)
        return env
