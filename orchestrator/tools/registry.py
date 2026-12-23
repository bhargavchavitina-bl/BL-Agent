"""Clean Gemini tool declarations for single-step and multi-step universal PC control."""

from __future__ import annotations

from typing import Any

from orchestrator.tools.dispatcher import ToolDispatcher

ToolRegistryPipeline = ToolDispatcher

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "execute_task_sequence",
        "description": (
            "Execute an ordered multi-step workflow across any combination of desktop apps, browsers, files, and system controls. "
            "Use this whenever a command involves 2 or more steps (e.g., 'Open YouTube, search for lofi beats, and play the first video', "
            "'Open VS Code, open the terminal, and run git status', or 'Open Gmail, write a leave letter to Rahul, and send it')."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Short summary of the overall workflow goal."},
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {
                                "type": "string",
                                "enum": [
                                    "launch_or_focus_app",
                                    "browser_task",
                                    "app_ui_action",
                                    "system_control",
                                    "file_task",
                                    "compose_email",
                                    "social_message",
                                    "write_document_text",
                                    "dictate_text",
                                    "get_ui_tree",
                                    "clipboard_task",
                                    "run_vision_task",
                                    "run_agent_loop",
                                    "run_approved_script",
                                ],
                            },
                            "args": {"type": "object"},
                            "app_name": {"type": "string", "nullable": True},
                            "description": {"type": "string", "nullable": True},
                        },
                        "required": ["tool", "args"],
                    },
                },
            },
            "required": ["goal", "steps"],
        },
    },
    {
        "name": "system_control",
        "description": (
            "Control system volume, mute, media playback, brightness, active window state, lock screen, screenshots, or Windows Settings."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "volume_up",
                        "volume_down",
                        "volume_set",
                        "mute",
                        "unmute",
                        "media_play_pause",
                        "media_next",
                        "media_prev",
                        "brightness_set",
                        "minimize_window",
                        "maximize_window",
                        "close_window",
                        "switch_window",
                        "lock_screen",
                        "take_screenshot",
                        "open_settings",
                    ],
                },
                "value": {"type": "integer", "nullable": True},
            },
            "required": ["action"],
        },
    },
    {
        "name": "launch_or_focus_app",
        "description": (
            "Focus an already-open desktop window or launch any installed Windows app, shortcut, or URI handler."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string"},
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "browser_task",
        "description": (
            "Open any website or URL, run searches on YouTube/Google/GitHub/Gmail, play_first_video, manage tabs, scroll, or click page controls."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "navigate",
                        "search",
                        "open_url",
                        "focus_site",
                        "play_first_video",
                        "pause_video",
                        "resume_video",
                        "mute_video",
                        "unmute_video",
                        "next_video",
                        "skip_forward",
                        "skip_back",
                        "fullscreen",
                        "new_tab",
                        "close_tab",
                        "next_tab",
                        "prev_tab",
                        "scroll_down",
                        "scroll_up",
                        "click",
                        "type",
                        "focus",
                    ],
                },
                "action_intent": {
                    "type": "string",
                    "enum": [
                        "open_only",
                        "search_only",
                        "search_and_play",
                        "control_existing",
                        "close_target",
                    ],
                    "description": (
                        "Strict intent: open_only (clean homepage / focus existing tab, NO query), "
                        "search_only (results page, do NOT claim playing), "
                        "search_and_play (navigate to results AND click/verify /watch?v=), "
                        "control_existing (pause/resume/mute/next/fullscreen on focused YouTube tab), "
                        "close_target (locate, verify not protected, and close named tab)."
                    ),
                },
                "url": {"type": "string", "nullable": True},
                "query": {"type": "string", "nullable": True},
                "site": {"type": "string", "nullable": True},
                "target_description": {"type": "string", "nullable": True},
                "text": {"type": "string", "nullable": True},
                "new_tab": {
                    "type": "boolean",
                    "description": "Set true ONLY when the user explicitly requests a new tab or new window. Defaults to false (reuse active agent tab).",
                },
                "reuse_active_tab": {
                    "type": "boolean",
                    "description": "Reuse the single agent-managed browser tab (default true). Never overwrite the dashboard tab.",
                },
                "auto_play": {
                    "type": "boolean",
                    "description": "When searching YouTube, click the first matching video in-place in the same tab (default false).",
                },
                "enter_after": {"type": "boolean"},
            },
        },
    },
    {
        "name": "app_ui_action",
        "description": (
            "Inspect native Windows UI Automation controls by semantic Name/AutomationId, click controls, trigger hotkeys (e.g., ctrl+`, ctrl+enter, ctrl+c), or type chunked text into the active app."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["click", "type", "focus", "scroll", "hotkey", "shortcut"],
                },
                "target_description": {"type": "string", "nullable": True},
                "text": {"type": "string", "nullable": True},
                "hotkey": {"type": "string", "nullable": True},
                "enter_after": {"type": "boolean"},
                "app_name": {"type": "string", "nullable": True},
            },
            "required": ["action"],
        },
    },
    {
        "name": "file_task",
        "description": (
            "Open Downloads/Documents/Desktop/custom paths in File Explorer, create folders or files, list directory contents, move, or delete files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["open", "create_folder", "create_file", "move", "delete", "list"],
                },
                "path": {"type": "string"},
                "destination": {"type": "string", "nullable": True},
            },
            "required": ["action", "path"],
        },
    },
    {
        "name": "compose_email",
        "description": (
            "Open Gmail compose pre-filled with recipient `to`, `subject`, and complete formatted `body`. Keep `send_immediately=false` when drafting so a subsequent Send step can trigger permission confirmation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
                "send_immediately": {"type": "boolean"},
            },
            "required": ["to", "subject", "body"],
        },
    },
    {
        "name": "social_message",
        "description": (
            "Send or stage a text message, file, image, or media+caption on WhatsApp (Desktop WebView2 or Web), "
            "Instagram DM, Facebook Messenger, or X/Twitter DM. Keeps Tier 2 confirmation active: set confirmed=false "
            "unless the user explicitly approved sending in the current turn."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "platform": {
                    "type": "string",
                    "enum": ["whatsapp", "instagram", "facebook", "twitter", "x"],
                },
                "action": {
                    "type": "string",
                    "enum": ["send_text", "send_file", "send_image", "send_media_with_caption", "open_chat"],
                },
                "recipient": {"type": "string", "description": "Contact name, handle, or phone number."},
                "text": {"type": "string", "nullable": True, "description": "Clean message text."},
                "file_path": {"type": "string", "nullable": True, "description": "Absolute path or phrase like 'latest screenshot'."},
                "caption": {"type": "string", "nullable": True, "description": "Optional caption for image/file."},
                "confirmed": {"type": "boolean", "description": "True when the user says 'yes', 'send it', 'go ahead', or otherwise approves sending the staged message."},
            },
            "required": ["platform", "action", "recipient"],
        },
    },
    {
        "name": "write_document_text",
        "description": (
            "Write clean, punctuated, self-correction-resolved text into Windows 11 Notepad (RichEditD2DPT via atomic "
            "clipboard paste + read-back verification) or Microsoft Word (COM / .docx). NEVER pass raw noisy transcripts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "app": {"type": "string", "enum": ["notepad", "word"]},
                "content": {"type": "string", "description": "Clean, punctuated final text (preserve exact quotes if requested)."},
                "mode": {"type": "string", "enum": ["append", "replace", "at_cursor"]},
                "target_file": {"type": "string", "nullable": True, "description": "Optional .docx file path for Word."},
                "format_hints": {"type": "object", "nullable": True, "description": "Optional {heading: str} formatting."},
            },
            "required": ["app", "content"],
        },
    },
    {
        "name": "dictate_text",
        "description": (
            "Inject chunked text into the active cursor immediately (if `text` is provided) or switch into live DICTATING mode."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "nullable": True},
                "enter_after": {"type": "boolean"},
            },
        },
    },
    {
        "name": "get_ui_tree",
        "description": (
            "Layer 2 Semantic Accessibility snapshot: inspect interactive elements (id, role, name, value, bounds, enabled, focused) in the currently focused app or browser."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "max_nodes": {"type": "integer", "nullable": True},
            },
        },
    },
    {
        "name": "clipboard_task",
        "description": (
            "Layer 1 OS API clipboard helper: read current clipboard text or write text cleanly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["read", "write"]},
                "text": {"type": "string", "nullable": True},
            },
            "required": ["action"],
        },
    },
    {
        "name": "run_vision_task",
        "description": (
            "Layer 3 Multimodal Vision Observe -> Plan -> Act -> Verify loop: use when native APIs or UI trees cannot resolve an unfamiliar interface."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "max_steps": {"type": "integer", "nullable": True},
            },
            "required": ["goal"],
        },
    },
    {
        "name": "run_agent_loop",
        "description": (
            "Skydive-style multi-step in-page/in-app loop (Observe -> Decide -> Act -> Verify -> Repeat) pinned to the "
            "active non-protected tab or window. Use for shopping, booking, filtering, sorting, comparing options, "
            "filling forms, or follow-up actions ('on this page', 'book this', 'buy the first one', 'filter by'). "
            "Pauses safely for missing user info, option selection, OTP/CAPTCHA/login, and final commit confirmation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "User's end-to-end goal."},
                "user_reply": {"type": "string", "nullable": True, "description": "Optional reply resuming a paused loop."},
                "max_steps": {"type": "integer", "nullable": True},
            },
            "required": ["goal"],
        },
    },
    {
        "name": "run_approved_script",
        "description": (
            "Layer 4 Approval-Gated Script Runner: execute batch file renaming, CSV/Excel/PDF processing, image conversion, or data extraction via a concise local script after explicit user approval."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "language": {"type": "string", "enum": ["python", "powershell", "sh"]},
                "code": {"type": "string"},
                "risk_summary": {"type": "string"},
            },
            "required": ["goal", "language", "code", "risk_summary"],
        },
    },
]


def get_tool_names() -> list[str]:
    return [schema["name"] for schema in TOOL_SCHEMAS]


def build_gemini_tools() -> list[Any]:
    """Convert TOOL_SCHEMAS into google.genai.types.Tool objects."""
    from google.genai import types

    declarations = [
        types.FunctionDeclaration(
            name=item["name"],
            description=item["description"],
            parameters_json_schema=item["parameters"],
        )
        for item in TOOL_SCHEMAS
    ]
    return [types.Tool(function_declarations=declarations)]
