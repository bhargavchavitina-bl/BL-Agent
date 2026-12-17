# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir + --windowed spec for BeamLeap Desktop Agent."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

REPO_ROOT = Path(SPECPATH).resolve().parent
ASSETS_DIR = REPO_ROOT / "assets"

if sys.platform == "win32":
    ICON_PATH = str(ASSETS_DIR / "icon.ico") if (ASSETS_DIR / "icon.ico").is_file() else None
elif sys.platform == "darwin":
    ICON_PATH = str(ASSETS_DIR / "icon.icns") if (ASSETS_DIR / "icon.icns").is_file() else None
else:
    ICON_PATH = str(ASSETS_DIR / "icon.png") if (ASSETS_DIR / "icon.png").is_file() else None

orchestrator_submodules = [
    m
    for m in collect_submodules("orchestrator")
    if not m.startswith(("orchestrator.tests", "orchestrator.cloud_server"))
]
adapter_submodules = list(collect_submodules("adapters"))

hidden_imports = [
    *orchestrator_submodules,
    *adapter_submodules,
    "pystray",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "websockets",
    "pydantic",
    "pydantic_settings",
    "dotenv",
    "rapidfuzz",
    "tkinter",
    "tkinter.ttk",
]

if sys.platform == "win32":
    hidden_imports.extend(
        [
            "pystray._win32",
            "winreg",
            "comtypes",
            "pycaw",
            "uiautomation",
            "pywinauto",
            "pygetwindow",
            "pynput",
            "pynput.keyboard._win32",
            "pynput.mouse._win32",
            "win32api",
            "win32con",
            "win32gui",
        ]
    )
elif sys.platform == "darwin":
    hidden_imports.extend(
        [
            "pystray._darwin",
            "AppKit",
            "Foundation",
            "objc",
        ]
    )
else:
    hidden_imports.extend(
        [
            "pystray._appindicator",
            "pystray._gtk",
            "pystray._xorg",
        ]
    )

excludes = [
    "orchestrator.tests",
    "orchestrator.cloud_server",
    "tests",
    "client",
    "fastapi",
    "uvicorn",
    "starlette",
    "google.genai",
    "pytest",
]

a = Analysis(
    [str(REPO_ROOT / "local_bridge.py")],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Strictly exclude sensitive files or non-desktop project folders if pulled in transitively
_FORBIDDEN_SUBSTRS = (".env", ".git", "client/", "client\\", "tests/", "tests\\", ".pem", ".key")
a.datas = [
    entry
    for entry in a.datas
    if not any(tok in entry[0].lower() or tok in entry[1].lower() for tok in _FORBIDDEN_SUBSTRS)
]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BeamLeap-Agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_PATH,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="BeamLeap-Agent",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="BeamLeap-Agent.app",
        icon=ICON_PATH,
        bundle_identifier="com.beamleap.agent",
        info_plist={
            "CFBundleDisplayName": "BeamLeap Desktop Agent",
            "CFBundleName": "BeamLeap-Agent",
            "CFBundleShortVersionString": "1.0.0",
            "LSUIElement": True,
            "NSHighResolutionCapable": True,
            "CFBundleURLTypes": [
                {
                    "CFBundleURLName": "com.beamleap.agent",
                    "CFBundleURLSchemes": ["beamleap"],
                }
            ],
        },
    )
