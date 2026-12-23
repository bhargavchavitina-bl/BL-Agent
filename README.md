# Voice Computer-Use Agent (`v2.1`)

A low-latency, full-duplex **Voice Computer-Use Agent** combining a **Cloud Relay** (Gemini Live voice + reasoning + permission orchestration) with **Local Muscle** (OS/UI automation, Playwright browser control, Office/file tools, messaging, media editing, and MCP integrations), zero-token **RFC 8628 device-code pairing**, and an out-of-band **< 50 ms `"stop"`** interrupt bus.

## Architecture (6 Layers + Frozen Transport Boundary)

```text
+-------------------------------------------------------------------------+
| Layer 6: React HUD (Transcript, Timeline, DAG, Approvals, Artifacts)    |
+------------------------------------+------------------------------------+
                                     | WebSocket (FROZEN pairing/relay)
+------------------------------------v------------------------------------+
| Layer 5: Voice & Cloud Relay (Gemini Live + Fast-Path <10ms + Stop Bus) |
+------------------------------------+------------------------------------+
                                     | ToolDispatcher + Supervisor Flags
+------------------------------------v------------------------------------+
| Layer 4: Universal Supervisor (DAGPlanner, Recovery, Verifier, Telemetry|
|          ArtifactBus, AsyncJobQueue, LocalScheduler, voice_bridge)      |
+------------------------------------+------------------------------------+
                                     | CapabilityRouter (Typed Envelopes)
+------------------------------------v------------------------------------+
| Layer 3: Domain Packs (browser, office_os, code_sandbox, comms, media,  |
|          mcp, opt-in vision_fallback)                                   |
+------------------------------------+------------------------------------+
                                     | foreground_guard + 3-Tier Approvals
+------------------------------------v------------------------------------+
| Layer 2: OS & Browser Adapters (UIA / AppleScript / AT-SPI / Playwright)|
+------------------------------------+------------------------------------+
                                     | Dynamic Paths (env_caps.py)
+------------------------------------v------------------------------------+
| Layer 1: Local Host OS (Windows / macOS / Linux — Zero Hardcoded Paths) |
+-------------------------------------------------------------------------+
```

## Capability Matrix (Phases 0–4 + Polish)

| Pack / Component | Key Capabilities | Notes |
| --- | --- | --- |
| `browser_pack` | Tab reuse, clean search extraction, YouTube/Flipkart/Amazon flows, CDP/Playwright fallback | Blocks protected HUD/dashboard tab overwrites |
| `office_os_pack` | App launch/focus, window controls, Notepad/Word/Excel/PowerPoint writers | Optional libs: `python-docx`, `openpyxl`, `python-pptx` |
| `code_sandbox_pack` | Isolated workspace Python/shell execution with approval gating | Timeouts & workspace confinement |
| `comms_pack` | WhatsApp Desktop/Web, Instagram/Facebook/X drafts, Gmail/Outlook email | Tier 2 approval before send; `$ref` attachment handoff |
| `media_pack` | Non-destructive EDL JSON editing, FFmpeg trim/reframe/mix, optional Whisper | Pure FFmpeg works without `faster-whisper` |
| `mcp_pack` | External `stdio` / `http` MCP client bridge (`shell=False`) | Config template in [`docs/templates/`](docs/templates/README.md) |
| `vision_fallback_pack` | Strictly opt-in visual `computer_use` fallback | Off by default (`VISION_FALLBACK_ENABLED=false`) |
| **HUD Panels** | `TaskPlanDAG`, `ApprovalCard`, `ArtifactDrawer`, `SystemStatusDrawer` | Session-scoped read-only + approval API |

## Security & Reliability Model

- **Fail-closed `foreground_guard`:** Inspects the live foreground window before every global keystroke/hotkey/paste and refuses to type into the HUD/dashboard tab or unverified browser origins.
- **3-Tier Approval Matrix:** Read/safe actions execute directly; external sends, deletes, scripts, and checkout commits pause at `awaiting_approval` until explicitly confirmed.
- **Honest `Verifier` Statuses:** Downgrades unverified claims to `partial`/`blocked`; `voice_bridge` never claims *"sent"*, *"playing"*, *"added to cart"*, or *"closed"* unless `verified=True`.
- **Session-Isolated `ArtifactBus`:** Artifacts and `$ref` bindings stay scoped per `session_id` with secret-key blocklists.
- **Prompt-Injection Boundary:** Webpage DOM text, emails, and MCP payloads are treated strictly as untrusted data.
- **Safe Recovery & Circuit Breaker:** Idempotent reads/probes retry safely with backoff; mutating/commit actions run at most once; repeated failures open a per-capability breaker.
- **Privacy-First Local Telemetry:** `telemetry.jsonl` records counts, latency, and error categories only — zero utterances, bodies, URLs, or secrets.

## Quick Start

### Option A: All-in-One Local Mode
```powershell
cd voice-computer-agent
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.\.venv\Scripts\python.exe -m pip install -e ".\orchestrator[dev]"
copy .env.example .env
# Add GEMINI_API_KEY to .env

# Terminal 1: Local Orchestrator
.\.venv\Scripts\python.exe -m orchestrator.main

# Terminal 2: Client HUD
cd client
npm install
npm run dev
```

### Option B: Cloud Relay on Render (Linux) + Local Bridge
Deploy `orchestrator.cloud_server:app` on Render:
- **Build Command:** `pip install -r requirements-render.txt`
- **Start Command:** `uvicorn orchestrator.cloud_server:app --host 0.0.0.0 --port $PORT`
- **Env Vars:** `GEMINI_API_KEY` (and optional `BRIDGE_TOKEN`)

Connect your laptop with `local_bridge.py` (or the standalone Windows `.exe` via `build_bridge_exe.bat`):
```powershell
.\.venv\Scripts\python.exe local_bridge.py --server wss://bl-agent.onrender.com/ws/bridge
```
Enter the displayed 6-character pairing code (saved in `~/.voiceos_bridge.json`) in the web dashboard to link your laptop securely.

### Optional Packs, Diagnostics & Second-Laptop Updates
```powershell
# Portable zero-secret health check + in-memory smoke run
python scripts/doctor.py --smoke

# Inspect or opt in to optional packs (never modifies requirements-local.txt)
python scripts/setup_optional.py --check
python scripts/setup_optional.py --pack office --dry-run
python scripts/setup_optional.py --pack office --yes

# Safely inspect or fast-forward update another laptop (preserves pairing & profile)
python scripts/update_local.py --check
python scripts/update_local.py --apply
```

See [`docs/V2_RUNBOOK.md`](docs/V2_RUNBOOK.md) for feature flags, rollback toggles, and troubleshooting, and [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) for a 3-minute live demo walkthrough.

## Verification Tests

```powershell
$env:PYTHONPATH="."
.\.venv\Scripts\python.exe -m pytest evals/ -v --maxfail=5
.\.venv\Scripts\python.exe -m pytest -c orchestrator/pyproject.toml tests/ -v --maxfail=3
python scripts/check_protected_files.py
```

## Honest Limitations

- Live third-party websites (shopping, banking, messaging, email) may require one-time user login, 2FA, or CAPTCHA handoffs; the agent pauses cleanly instead of trying to bypass them.
- Third-party UI and DOM selectors can change over time; when a selector breaks, the agent reports `partial` / `blocked` honestly rather than hallucinating success.
- Optional packs (`playwright`, `python-docx`/`openpyxl`/`python-pptx`, `FFmpeg`/`ffprobe`, `faster-whisper`, Gmail OAuth libs, and `mcp`) are opt-in and not pre-installed in `requirements-local.txt`.
- Visual `computer_use` fallback is disabled by default and requires explicit opt-in (`VISION_FALLBACK_ENABLED=true`).
