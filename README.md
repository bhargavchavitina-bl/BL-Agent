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

#### 2. Local Windows Bridge (`local_bridge.py`)
On your Windows machine, install only the local automation dependencies and connect outbound to your Render WebSocket URL:

```powershell
cd voice-computer-agent
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.\.venv\Scripts\python.exe local_bridge.py --server wss://<your-render-app>.onrender.com/ws/bridge
```
If `BRIDGE_TOKEN` is configured on Render, pass `--token <your-token>` (or set `BRIDGE_TOKEN` in `.env`).

---

## Verification Tests

```powershell
cd voice-computer-agent
.\.venv\Scripts\pytest.exe -c orchestrator/pyproject.toml -v
cd client
npm run build
```
