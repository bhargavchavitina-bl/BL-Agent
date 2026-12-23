# Desktop Agent `v2.0.0` Runbook

## 1. Overview
`v2.0.0` layers the Universal Supervisor (`orchestrator/supervisor/`) and domain packs on top of the existing real-time voice orchestrator and frozen local-to-cloud bridge:
- **Packs:** `browser_pack`, `office_os_pack`, `code_sandbox_pack`, `comms_pack`, `media_pack`, `mcp_pack`, `vision_fallback_pack`
- **Hardening modules (live-wired in `ToolDispatcher` & `Supervisor`):**
  - `planner.py` — compound DAG decomposition, `$ref` artifact binding, approval-boundary pauses, and mid-flight voice steering (`plan.resume`, `plan.patch_step`, `plan.cancel_remaining`).
  - `recovery.py` — safe retry for idempotent reads/probes only, at-most-once execution for mutating/commit actions, `env_caps`-driven fallback cascades, and a per-capability `CircuitBreaker`.
  - `voice_bridge.py` — concise, secret-redacted, truthful spoken reply formatting (`ToolDispatcher.format_spoken_summary(...)`).

## 2. First-Time Setup & Health Check
1. Run the portable zero-secret diagnostic check:
   ```powershell
   python scripts/doctor.py --smoke
   ```
2. Inspect optional packs (read-only, installs nothing):
   ```powershell
   python scripts/setup_optional.py --check
   ```
3. Opt in to install only the packs you want:
   ```powershell
   python scripts/setup_optional.py --pack office --dry-run
   python scripts/setup_optional.py --pack office --yes
   ```
   Supported packs: `office`, `browser`, `email`, `media`, `mcp`, `all`.
   `requirements-local.txt`, `device_session.json`, and `user_profile.json` are never touched by `setup_optional.py`.

## 3. Feature Flags & Instant Rollback
All `v2.0.0` wiring is controlled by environment variables (safe defaults shown):
- `SUPERVISOR_ENABLE_DAG=true` — set `false` to bypass compound DAG planning and send `run_agent_loop` straight to `Supervisor.dispatch`.
- `SUPERVISOR_ENABLE_RECOVERY=true` — set `false` to bypass safe retries and the circuit breaker.
- `VISION_FALLBACK_ENABLED=false` — strictly opt-in visual `computer_use` fallback.
- `DISABLE_TELEMETRY=false` — set `true` to disable local-only `telemetry.jsonl` metrics.

## 4. Second-Laptop Onboarding
- All local paths resolve dynamically via `orchestrator/supervisor/env_caps.py` (`%LOCALAPPDATA%\bl-agent` on Windows, `~/Library/Application Support/bl-agent` on macOS, `$XDG_DATA_HOME/bl-agent` on Linux).
- Zero hardcoded usernames, drive letters, Python paths, or browser-only assumptions.
- Pair a new laptop through the existing web dashboard flow (RFC 8628 device code or local bridge). No shared `BRIDGE_TOKEN` or manual env editing required.
- After pairing, run `python scripts/doctor.py --smoke` and `python scripts/setup_optional.py --check` on the new machine to verify OS capabilities.

## 5. Troubleshooting
- **Browser CDP not detected:** The agent works without manual `edge://inspect` flags by falling back to Playwright managed profiles or UIA inspection. For best in-tab variant/cart automation, install Playwright via `python scripts/setup_optional.py --pack browser --yes`.
- **WhatsApp sends blocked or paused:** `foreground_guard` intentionally blocks typing/hotkeys whenever the foreground window is the HUD/dashboard tab or a protected browser host. Bring WhatsApp Desktop or WhatsApp Web to focus and retry.
- **FFmpeg / Whisper missing:** Pure FFmpeg editing needs `ffmpeg`/`ffprobe` (`python scripts/setup_optional.py --pack media --yes`); offline transcription additionally uses `faster-whisper`.
- **Circuit breaker open (`blocked`):** After 3 consecutive transient failures within 60 seconds, a capability pauses briefly to prevent retry storms. Fix the root issue or wait for the cooldown window.
- **Check frozen files:** Run `python scripts/check_protected_files.py` before shipping any change.
