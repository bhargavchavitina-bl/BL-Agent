"""High-accuracy document writer for Windows 11 Notepad (RichEditD2DPT) and Microsoft Word (.docx / COM).

Avoids character-by-character typing and ValuePattern.SetValue truncation bugs by using atomic
CF_UNICODETEXT clipboard paste with read-back verification (and COM / python-docx for Word).
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Literal

from orchestrator.adapters.clipboard_utils import (
    normalize_newlines_lf,
    paste_text_atomic_via_clipboard,
    text_digest,
)

logger = logging.getLogger(__name__)

WriteMode = Literal["append", "replace", "at_cursor"]


def verify_written_text(intended: str, actual: str) -> tuple[bool, str]:
    """Compare normalized LF length and SHA-256 digest (leading/trailing sample check on append)."""
    exp = normalize_newlines_lf(intended)
    got = normalize_newlines_lf(actual)
    if not exp:
        return True, "empty"
    if text_digest(exp) == text_digest(got):
        return True, "exact_match"
    if len(got) >= len(exp) and got.endswith(exp):
        return True, "append_suffix_match"
    if len(got) < len(exp):
        return False, f"truncated ({len(got)}/{len(exp)} chars)"
    return False, f"mismatch ({len(got)} vs {len(exp)} chars)"


def _focus_notepad_editor() -> Any:
    """Locate & focus Windows 11 Notepad RichEditD2DPT control (fallback classic Edit)."""
    if sys.platform != "win32":
        return None
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            np_win = auto.WindowControl(ClassName="Notepad", searchDepth=2)
            if not np_win.Exists(1.0, 0.1):
                return None
            np_win.SetActive()
            for cls_name in ("RichEditD2DPT", "Edit"):
                ctrl = np_win.Control(ClassName=cls_name, searchDepth=6)
                if ctrl.Exists(0.5, 0.05):
                    try:
                        ctrl.SetFocus()
                    except Exception:
                        pass
                    return ctrl
            return np_win
    except Exception as exc:
        logger.debug("_focus_notepad_editor failed: %s", exc)
        return None


def _read_notepad_text(ctrl: Any) -> str | None:
    """Read actual Notepad text via TextPattern or ValuePattern (never guessing success)."""
    if ctrl is None:
        return None
    try:
        tp = ctrl.GetTextPattern()
        if tp is not None:
            doc_range = tp.DocumentRange
            if doc_range is not None:
                return str(doc_range.GetText(-1) or "")
    except Exception:
        pass
    try:
        vp = ctrl.GetValuePattern()
        if vp is not None:
            return str(vp.Value or "")
    except Exception:
        pass
    return None


def write_to_notepad(
    content: str,
    *,
    mode: WriteMode = "append",
    send_hotkey_fn: Any = None,
    read_text_fn: Any = None,
    focus_editor_fn: Any = None,
) -> dict[str, Any]:
    """Write clean multi-line Unicode text into Windows 11 Notepad atomically + verify read-back."""
    editor = focus_editor_fn() if callable(focus_editor_fn) else _focus_notepad_editor()
    if send_hotkey_fn is None:
        return {
            "ok": False,
            "status": "failed",
            "browser_or_app": "Notepad",
            "tab_decision": "none",
            "detail": "Keyboard/clipboard sender unavailable for Notepad insertion.",
        }

    existing_text = (
        read_text_fn()
        if callable(read_text_fn)
        else _read_notepad_text(editor)
    )
    payload = normalize_newlines_lf(content)
    if mode == "replace":
        send_hotkey_fn(["ctrl", "a"])
        time.sleep(0.05)
    elif mode == "append":
        send_hotkey_fn(["ctrl", "end"])
        time.sleep(0.05)
        if existing_text and not existing_text.endswith("\n") and not payload.startswith("\n"):
            payload = "\n" + payload

    for attempt in range(2):
        ok_paste = paste_text_atomic_via_clipboard(payload, send_hotkey_fn)
        if not ok_paste:
            continue
        time.sleep(0.15)
        after_text = (
            read_text_fn()
            if callable(read_text_fn)
            else _read_notepad_text(editor)
        )
        if after_text is None:
            return {
                "ok": False,
                "status": "unverified",
                "browser_or_app": "Notepad",
                "tab_decision": "none",
                "verified_state": "unverified",
                "detail": "Pasted text into Notepad, but couldn't read back the editor to verify accuracy.",
                "chars": len(payload),
            }
        expected_check = payload if mode == "append" else content
        matched, reason = verify_written_text(expected_check, after_text)
        if matched:
            return {
                "ok": True,
                "status": "success",
                "browser_or_app": "Notepad",
                "tab_decision": "none",
                "verified_title": "Notepad",
                "verified_state": reason,
                "detail": f"Wrote and verified {len(normalize_newlines_lf(content))} chars in Notepad ({reason}).",
                "chars": len(normalize_newlines_lf(content)),
                "digest": text_digest(content),
            }
        if attempt == 0:
            # Retry once cleanly if truncated/mismatched
            if mode == "replace":
                send_hotkey_fn(["ctrl", "a"])
            elif mode == "append":
                send_hotkey_fn(["ctrl", "end"])
            continue
        return {
            "ok": False,
            "status": "partial",
            "browser_or_app": "Notepad",
            "tab_decision": "none",
            "verified_state": "truncated_or_mismatch",
            "detail": f"Notepad write verification failed: {reason}.",
            "chars": len(normalize_newlines_lf(after_text)),
        }

    return {
        "ok": False,
        "status": "failed",
        "browser_or_app": "Notepad",
        "tab_decision": "none",
        "detail": "Failed to write Unicode text to clipboard for Notepad.",
    }


def write_to_word(
    content: str,
    *,
    target_file: str | None = None,
    mode: WriteMode = "append",
    format_hints: dict[str, Any] | None = None,
    send_hotkey_fn: Any = None,
    open_file_fn: Any = None,
) -> dict[str, Any]:
    """Write structured text into Microsoft Word via COM object model, python-docx, or clipboard fallback."""
    hints = format_hints or {}
    heading = str(hints.get("heading") or "").strip()
    lines = normalize_newlines_lf(content).split("\n")

    # Path 1 — Live Word COM object model (open Word window, zero keyboard timing bugs!)
    if not target_file:
        try:
            import win32com.client  # type: ignore[import-not-found]

            try:
                word_app = win32com.client.GetActiveObject("Word.Application")
            except Exception:
                word_app = win32com.client.Dispatch("Word.Application")
            word_app.Visible = True
            if word_app.Documents.Count == 0:
                doc = word_app.Documents.Add()
            else:
                doc = word_app.ActiveDocument
            if mode == "replace":
                doc.Content.Text = ""
            sel = word_app.Selection
            if mode == "append":
                sel.EndKey(6)  # wdStory = 6
            if heading:
                sel.TypeText(heading + "\r")
            for idx, line in enumerate(lines):
                sel.TypeText(line + ("\r" if idx < len(lines) - 1 else ""))
            return {
                "ok": True,
                "status": "success",
                "browser_or_app": "Microsoft Word",
                "tab_decision": "none",
                "verified_title": str(getattr(doc, "Name", "Word Document")),
                "verified_state": "com_written",
                "method": "word_com",
                "detail": f"Inserted {len(normalize_newlines_lf(content))} chars into Microsoft Word via COM.",
            }
        except Exception as exc:
            logger.debug("Word COM unavailable (%s); trying python-docx or clipboard fallback", exc)

    # Path 2 — python-docx on disk (.docx) -> open in Word
    if target_file or not send_hotkey_fn:
        out_path = Path(
            target_file
            if target_file
            else (Path.home() / "Documents" / f"document_{int(time.time())}.docx")
        ).expanduser()
        if out_path.suffix.lower() != ".docx":
            out_path = out_path.with_suffix(".docx")
        try:
            import docx  # type: ignore[import-not-found]

            out_path.parent.mkdir(parents=True, exist_ok=True)
            if out_path.is_file() and mode == "append":
                doc_obj = docx.Document(str(out_path))
            else:
                doc_obj = docx.Document()
            if heading:
                doc_obj.add_heading(heading, level=1)
            for line in lines:
                stripped = line.strip()
                if stripped.startswith(("- ", "* ")):
                    doc_obj.add_paragraph(stripped[2:], style="List Bullet")
                elif stripped.startswith("# "):
                    doc_obj.add_heading(stripped[2:], level=1)
                elif stripped.startswith("## "):
                    doc_obj.add_heading(stripped[3:], level=2)
                else:
                    doc_obj.add_paragraph(line)
            doc_obj.save(str(out_path))
            if callable(open_file_fn):
                open_file_fn(out_path)
            elif sys.platform == "win32":
                os.startfile(str(out_path))  # type: ignore[attr-defined]
            return {
                "ok": True,
                "status": "success",
                "browser_or_app": "Microsoft Word",
                "tab_decision": "launched",
                "verified_title": out_path.name,
                "verified_state": "docx_saved",
                "method": "python_docx",
                "path": str(out_path),
                "detail": f"Saved Word document '{out_path.name}' and opened it.",
            }
        except Exception as exc:
            logger.debug("python-docx unavailable (%s); falling back to clipboard paste", exc)

    # Path 3 — Atomic Unicode clipboard paste fallback (explicitly marked unverified)
    if send_hotkey_fn is not None:
        text_out = f"{heading}\n{content}".strip() if heading else content
        if mode == "replace":
            send_hotkey_fn(["ctrl", "a"])
        elif mode == "append":
            send_hotkey_fn(["ctrl", "end"])
        ok_paste = paste_text_atomic_via_clipboard(text_out, send_hotkey_fn)
        if ok_paste:
            return {
                "ok": False,
                "status": "unverified",
                "browser_or_app": "Microsoft Word",
                "tab_decision": "none",
                "verified_state": "unverified",
                "method": "clipboard_fallback",
                "detail": "Pasted text into Word via clipboard, but COM/python-docx read-back wasn't available to verify.",
            }

    return {
        "ok": False,
        "status": "failed",
        "browser_or_app": "Microsoft Word",
        "tab_decision": "none",
        "detail": "Could not write to Microsoft Word (COM, python-docx, and clipboard fallback all unavailable).",
    }
