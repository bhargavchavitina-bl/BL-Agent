"""Phase 1 Sandboxed Code Executor Pack with workspace isolation, AST/regex safety gates, and redaction."""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.router import CapabilityRouter
from orchestrator.supervisor.verifier import Verifier

DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 120.0
MAX_OUTPUT_CHARS = 4000

_SENSITIVE_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\\/])\.env(?:\.|$)", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])\.ssh(?:[\\/]|$)", re.IGNORECASE),
    re.compile(r"device_session\.json", re.IGNORECASE),
    re.compile(r"user_profile\.json", re.IGNORECASE),
    re.compile(r"login\s+data", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])cookies(?:\.sqlite)?$", re.IGNORECASE),
)

_APPROVAL_PATTERNS_PS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("package_install", re.compile(r"\b(?:pip\s+install|npm\s+install|winget\s+install|choco\s+install)\b", re.IGNORECASE)),
    ("network_io", re.compile(r"\b(?:Invoke-WebRequest|Invoke-RestMethod|curl(?:\.exe)?|wget(?:\.exe)?)\b", re.IGNORECASE)),
    ("destructive_delete", re.compile(r"\b(?:Remove-Item\b|format\s+[a-z]:|reg\s+delete\b|Stop-Process\b)", re.IGNORECASE)),
    ("sensitive_path", re.compile(r"(?:\.env\b|\.ssh\b|device_session\.json|user_profile\.json|Login\s+Data|Cookies)", re.IGNORECASE)),
)

_APPROVAL_PATTERNS_PY_STR: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("package_install", re.compile(r"\b(?:pip\s+install|npm\s+install|winget|choco)\b", re.IGNORECASE)),
    ("sensitive_path", re.compile(r"(?:\.env\b|\.ssh\b|device_session\.json|user_profile\.json|Login\s+Data|Cookies)", re.IGNORECASE)),
)


def default_workspace_dir() -> Path:
    env_dir = os.environ.get("AGENT_WORKSPACE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "bl-agent" / "workspace"
    return Path.home() / ".local" / "share" / "bl-agent" / "workspace"


def _is_sensitive_path(raw: str) -> bool:
    s = str(raw or "").strip()
    return any(p.search(s) for p in _SENSITIVE_PATH_PATTERNS)


def validate_workspace_path(raw_path: str | Path, workspace: Path) -> tuple[bool, Path | None, str]:
    """Reject traversal ('..'), symlink escapes, sensitive names, and writes outside workspace."""
    raw_str = str(raw_path or "").strip()
    if not raw_str:
        return False, None, "Empty path."
    if _is_sensitive_path(raw_str):
        return False, None, f"Blocked sensitive path access: {raw_str}"
    if ".." in Path(raw_str).parts:
        return False, None, f"Blocked path traversal ('..'): {raw_str}"
    ws_resolved = workspace.resolve()
    candidate = Path(raw_str)
    if not candidate.is_absolute():
        candidate = ws_resolved / candidate
    try:
        resolved = candidate.resolve()
        resolved.relative_to(ws_resolved)
    except ValueError:
        return False, None, f"Path escapes sandbox workspace: {raw_str}"
    if _is_sensitive_path(str(resolved)):
        return False, None, f"Blocked sensitive path access: {resolved.name}"
    return True, resolved, "ok"


def scan_python_code(code: str) -> list[str]:
    """Static AST + regex safety scan returning risk tags requiring user approval."""
    reasons: list[str] = []
    for tag, pat in _APPROVAL_PATTERNS_PY_STR:
        if pat.search(code):
            reasons.append(tag)
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return reasons
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            dotted = ""
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                dotted = f"{fn.value.id}.{fn.attr}"
            elif isinstance(fn, ast.Name):
                dotted = fn.id
            if dotted in {"shutil.rmtree", "os.remove", "os.unlink", "os.rmdir"}:
                reasons.append("destructive_delete")
            elif dotted in {"urllib.request.urlopen", "requests.post", "requests.put", "requests.delete", "httpx.post", "httpx.put"}:
                reasons.append("network_io")
            elif dotted in {"subprocess.run", "subprocess.Popen", "os.system"}:
                arg_text = " ".join(
                    ast.unparse(a) if hasattr(ast, "unparse") else "" for a in node.args
                ).lower()
                if any(tok in arg_text for tok in ("pip", "npm", "winget", "choco", "install")):
                    reasons.append("package_install")
    return sorted(set(reasons))


def scan_powershell_code(code: str) -> list[str]:
    """Static PowerShell pattern scan returning risk tags requiring approval."""
    reasons: list[str] = []
    for tag, pat in _APPROVAL_PATTERNS_PS:
        if pat.search(code):
            reasons.append(tag)
    return sorted(set(reasons))


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    clean = Verifier.sanitize_error(text) if len(text) <= 220 else text
    # Still redact secrets even in long stdout/stderr without clipping down to 220 chars
    if len(text) > 220:
        import re as _re

        clean = text
        for pat, repl in (
            (_re.compile(r"AIza[0-9A-Za-z_-]{16,}"), "[REDACTED]"),
            (_re.compile(r"AQ\.[0-9A-Za-z._-]{16,}"), "[REDACTED]"),
            (_re.compile(r"sk-[0-9A-Za-z_-]{16,}"), "[REDACTED]"),
        ):
            clean = pat.sub(repl, clean)
    if len(clean) > limit:
        return clean[:limit] + "... [truncated]"
    return clean


class CodeSandboxPack:
    """Isolated Python & PowerShell executor scoped to %LOCALAPPDATA%\\bl-agent\\workspace."""

    PACK_NAME = "code_sandbox_pack"

    def __init__(
        self,
        *,
        workspace_dir: Path | str | None = None,
        artifact_bus: ArtifactBus | None = None,
        python_executable: str | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).expanduser() if workspace_dir else default_workspace_dir()
        self.artifact_bus = artifact_bus
        self.python_executable = python_executable or sys.executable

    def register(self, router: CapabilityRouter) -> None:
        router.register("code.run_python", self.PACK_NAME, self.run_python)
        router.register("code.run_powershell", self.PACK_NAME, self.run_powershell)
        router.register("code.detect_wsl", self.PACK_NAME, self.detect_wsl)

    def _snapshot_workspace(self) -> dict[Path, float]:
        if not self.workspace_dir.exists():
            return {}
        snap: dict[Path, float] = {}
        for p in self.workspace_dir.rglob("*"):
            if p.is_file():
                try:
                    snap[p.resolve()] = p.stat().st_mtime
                except OSError:
                    pass
        return snap

    def _collect_new_artifacts(
        self,
        before: dict[Path, float],
        session_id: str,
    ) -> list[dict[str, Any]]:
        after = self._snapshot_workspace()
        out: list[dict[str, Any]] = []
        for path, mtime in after.items():
            if path not in before or mtime > before[path]:
                if self.artifact_bus and session_id:
                    art = self.artifact_bus.register(
                        session_id,
                        "sandbox_output",
                        path.name,
                        str(path),
                        metadata={"size_bytes": path.stat().st_size if path.is_file() else 0},
                    )
                    out.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})
                else:
                    out.append({"id": path.name, "kind": "sandbox_output", "label": path.name, "ref": str(path)})
        return out

    def _check_paths(self, explicit_paths: list[str] | None, *, approved: bool) -> TaskEnvelope | None:
        for raw in explicit_paths or []:
            ok, _resolved, reason = validate_workspace_path(raw, self.workspace_dir)
            if not ok:
                is_sensitive = "sensitive" in reason.lower() or "traversal" in reason.lower()
                return TaskEnvelope(
                    job_id="blocked-path",
                    capability="code.run_python",
                    status="blocked" if (is_sensitive or not approved) else "awaiting_approval",
                    verified=False,
                    error=reason,
                    summary=reason,
                )
        return None

    def _run_subprocess(
        self,
        cmd: list[str],
        *,
        job_id: str,
        capability: str,
        timeout_s: float,
        session_id: str,
    ) -> TaskEnvelope:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        clamped_timeout = max(0.05, min(MAX_TIMEOUT_S, float(timeout_s or DEFAULT_TIMEOUT_S)))
        before = self._snapshot_workspace()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.workspace_dir),
                capture_output=True,
                text=True,
                timeout=clamped_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="failed",
                verified=False,
                evidence={"timeout_s": clamped_timeout, "workspace": str(self.workspace_dir)},
                error=f"Execution timed out after {clamped_timeout:.2f}s.",
                summary=f"Sandbox execution timed out after {clamped_timeout:.2f}s.",
            )
        except Exception as exc:
            safe = Verifier.sanitize_error(exc)
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="failed",
                verified=False,
                error=safe,
                summary=safe,
            )

        artifacts = self._collect_new_artifacts(before, session_id)
        stdout = _truncate(proc.stdout or "")
        stderr = _truncate(proc.stderr or "")
        ok = proc.returncode == 0
        return TaskEnvelope(
            job_id=job_id,
            capability=capability,
            status="success" if ok else "failed",
            verified=ok,
            evidence={
                "returncode": proc.returncode,
                "stdout": stdout,
                "stderr": stderr,
                "workspace": str(self.workspace_dir),
            },
            artifacts=artifacts,
            error=stderr if not ok and stderr else None,
            summary=(stdout[:180] if ok and stdout else f"Exited with code {proc.returncode}."),
        )

    async def run_python(
        self,
        *,
        job_id: str,
        code: str,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        explicit_paths: list[str] | None = None,
        approved: bool = False,
        session_id: str = "",
        **_kwargs: Any,
    ) -> TaskEnvelope:
        path_err = self._check_paths(explicit_paths, approved=approved)
        if path_err is not None:
            path_err.job_id = job_id
            path_err.capability = "code.run_python"
            return path_err

        risks = scan_python_code(code)
        if risks and not approved:
            return TaskEnvelope(
                job_id=job_id,
                capability="code.run_python",
                status="awaiting_approval",
                verified=False,
                evidence={"risk_reasons": risks, "workspace": str(self.workspace_dir)},
                error=f"Approval required for risky Python operation(s): {', '.join(risks)}.",
                summary=f"Awaiting approval before running Python ({', '.join(risks)}).",
            )

        return self._run_subprocess(
            [self.python_executable, "-c", code],
            job_id=job_id,
            capability="code.run_python",
            timeout_s=timeout_s,
            session_id=session_id,
        )

    async def run_powershell(
        self,
        *,
        job_id: str,
        command: str,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        explicit_paths: list[str] | None = None,
        approved: bool = False,
        session_id: str = "",
        **_kwargs: Any,
    ) -> TaskEnvelope:
        path_err = self._check_paths(explicit_paths, approved=approved)
        if path_err is not None:
            path_err.job_id = job_id
            path_err.capability = "code.run_powershell"
            return path_err

        risks = scan_powershell_code(command)
        if risks and not approved:
            return TaskEnvelope(
                job_id=job_id,
                capability="code.run_powershell",
                status="awaiting_approval",
                verified=False,
                evidence={"risk_reasons": risks, "workspace": str(self.workspace_dir)},
                error=f"Approval required for risky PowerShell operation(s): {', '.join(risks)}.",
                summary=f"Awaiting approval before running PowerShell ({', '.join(risks)}).",
            )

        shell_exe = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
        if not shell_exe:
            return TaskEnvelope(
                job_id=job_id,
                capability="code.run_powershell",
                status="blocked",
                verified=False,
                error="PowerShell executable not found on this system.",
                summary="PowerShell is unavailable on this machine.",
            )
        return self._run_subprocess(
            [shell_exe, "-NoProfile", "-NonInteractive", "-Command", command],
            job_id=job_id,
            capability="code.run_powershell",
            timeout_s=timeout_s,
            session_id=session_id,
        )

    async def detect_wsl(self, *, job_id: str, **_kwargs: Any) -> TaskEnvelope:
        wsl_exe = shutil.which("wsl.exe") or shutil.which("wsl")
        return TaskEnvelope(
            job_id=job_id,
            capability="code.detect_wsl",
            status="success",
            verified=True,
            evidence={"wsl_available": bool(wsl_exe), "wsl_path": wsl_exe or ""},
            summary="WSL detected." if wsl_exe else "WSL not detected.",
        )
