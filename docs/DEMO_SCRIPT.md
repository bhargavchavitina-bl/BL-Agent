# 3-Minute Live Demo Script (`v2.1`)

## Pre-Demo Checklist (~30 seconds)
1. Run `python scripts/doctor.py --smoke` and confirm `Smoke checks: ok=True`.
2. Confirm the HUD shows `WS: Connected`, `Gemini Live: connected`, and your paired desktop app online.
3. Keep WhatsApp Desktop (or a clean test chat) open in the background — **do not** focus it manually; let `foreground_guard` demonstrate protection.
4. *(Optional for Beat 6)* Place a short sample clip (`sample.mp4`) in your agent workspace directory (`get_workspace_dir()`).

---

## Beat 1 — Baseline Health Check (~20s)
- **Say:** *"Check my system status."*
- **Show:** Open `SystemStatusDrawer` — point out OS, browser detection, pack readiness, and zero exposed secrets.

## Beat 2 — Clean YouTube Open & Verified In-Tab Play (~25s)
- **Say:** *"Open YouTube."*
  - **Expected:** Opens/focuses clean `https://www.youtube.com/` homepage (no stray `?search_query=`).
- **Say:** *"Play lofi beats on YouTube."*
  - **Expected:** Reuses the same YouTube tab, avoids spawning duplicates, and only claims playing once verified.

## Beat 3 — Flipkart Search & Honest Approval Boundary (~35s)
- **Say:** *"Search for iPhone 17 on Flipkart and add it to cart."*
- **Show:** `TaskPlanDAG` displays one cohesive `run_agent_loop` flow (direct Flipkart search, **never** `google.com/search?q=site:flipkart.com`).
- **Expected:** Pauses cleanly at `ApprovalCard` before any irreversible checkout/order commit — or reports `partial`/`blocked` honestly if login/variant confirmation is needed.

## Beat 4 — Protected HUD & WhatsApp Approval Flow (~30s)
- **Say:** *"Send a WhatsApp message to Arjun saying I'll join in 5 minutes."*
- **Show:** `foreground_guard` refuses to type into the HUD tab; the draft pauses at `ApprovalCard` showing recipient and message preview (`awaiting_approval`).
- **Say:** *"Yes, send it."* (or click **Approve** on `ApprovalCard` to demonstrate single-use replay-safe approval).

## Beat 5 — Workspace Python / Document Artifact (~30s)
- **Say:** *"Create a quick CSV report of Q1 sample numbers and save it to my workspace."*
- **Show:** Open `ArtifactDrawer` — confirm the generated artifact is session-scoped and readable without exposing secrets or files outside the workspace.

## Beat 6 — Optional Media Trim + Compound `$ref` Handoff (~40s)
- *(Requires optional `FFmpeg` pack via `python scripts/setup_optional.py --pack media --yes`)*
- **Say:** *"Trim sample.mp4 to the first 10 seconds, reframe it to vertical, and draft a WhatsApp message attaching the edited clip."*
- **Show:** Background job progress in the timeline, inline video preview in `ArtifactDrawer`, and compound `$ref` handoff stopping safely at `ApprovalCard` before sending.

---

## Recovery Note (Live Site Login / 2FA / CAPTCHA)
If any live site shows a login screen, 2FA prompt, or CAPTCHA during the demo:
- Let the agent pause at `awaiting_user` — **do not** force retries.
- Complete the prompt directly in the browser window, then say *"Continue"* to resume cleanly.
- If a flaky step stalls, press **`Esc`** or say **"Stop"** to trigger the < 50 ms out-of-band interrupt.
