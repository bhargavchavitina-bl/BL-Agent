# Voice Computer-Use Agent

A low-latency, full-duplex **Voice Computer-Use Agent** featuring sub-10 ms local fast-path routing, multi-step workflow execution (`execute_task_sequence`), universal accessibility-tree/DOM/UIA control, a 3-tier Human-in-the-Loop **Permission Gate**, and an out-of-band **< 50 ms `"stop"`** interrupt bus.

## Deployment Modes

### Option A: All-in-One Local Windows Mode
Run both the orchestrator and Windows executors directly on your machine:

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

---

### Option B: Cloud Server on Render (Linux) + Local Windows Bridge
Deploy the Gemini Live + Permission Gate cloud brain to **Render** (Linux) and connect your Windows PC via `local_bridge.py`:

#### 1. Render Cloud Service Configuration
- **Environment:** Python 3.11+ (Linux)
- **Build Command:**
  ```bash
  pip install -r requirements-render.txt
  ```
- **Start Command:**
  ```bash
  uvicorn orchestrator.cloud_server:app --host 0.0.0.0 --port $PORT
  ```
- **Environment Variables on Render:**
  - `GEMINI_API_KEY` — Your Google Gemini API key
  - `BRIDGE_TOKEN` *(optional)* — Shared secret token required on `/ws/bridge`

*(Optional)* If you pre-build `client/` (`cd client && npm install && npm run build`), `orchestrator.cloud_server:app` automatically serves the Voice Command Center UI from `/` alongside `/ws` and `/ws/bridge`.

#### 2. Local Windows Bridge (`local_bridge.py` or `VoiceOS-Bridge.exe`)
On your Windows machine, either build the standalone `.exe` once with `build_bridge_exe.bat` (outputs `dist\VoiceOS-Bridge.exe` with `wss://bl-agent.onrender.com/ws/bridge` baked in) or run Python directly:

```powershell
cd voice-computer-agent
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.\.venv\Scripts\python.exe local_bridge.py --server wss://bl-agent.onrender.com/ws/bridge
```
On first launch, the bridge generates and saves a persistent 6-character pairing code (e.g. `A7X-92K`) in `~/.voiceos_bridge.json` and prints:
`Your Laptop Pairing Code: A7X-92K (Enter this code in the web dashboard)`.
Enter that code in the **Pair Laptop** box in the top bar of the web UI to control your own laptop securely.

---

## Verification Tests

```powershell
cd voice-computer-agent
.\.venv\Scripts\pytest.exe -c orchestrator/pyproject.toml -v
cd client
npm run build
```
