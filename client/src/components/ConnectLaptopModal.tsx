import { useEffect, useMemo, useState } from "react";

interface ConnectLaptopModalProps {
  open: boolean;
  sessionId: string;
  wsUrl: string;
  bridgeOnline: boolean;
  onClose: () => void;
}

type OsTab = "cmd" | "powershell" | "unix";

const HIDE_MODAL_STORAGE_KEY = "voiceos_hide_connect_modal";

function deriveCloudOrigins(wsUrl: string): { httpOrigin: string; bridgeWsUrl: string } {
  const fallbackOrigin =
    typeof window !== "undefined" ? window.location.origin : "https://bl-agent.onrender.com";
  try {
    const parsed = new URL(wsUrl);
    const httpScheme = parsed.protocol === "wss:" ? "https:" : "http:";
    const httpOrigin = `${httpScheme}//${parsed.host}`;
    const bridgeWsUrl = `${parsed.protocol}//${parsed.host}/ws/bridge`;
    return { httpOrigin, bridgeWsUrl };
  } catch {
    const wsScheme = fallbackOrigin.startsWith("https") ? "wss:" : "ws:";
    const host = fallbackOrigin.replace(/^https?:\/\//, "");
    return {
      httpOrigin: fallbackOrigin,
      bridgeWsUrl: `${wsScheme}//${host}/ws/bridge`,
    };
  }
}

export function ConnectLaptopModal({
  open,
  sessionId,
  wsUrl,
  bridgeOnline,
  onClose,
}: ConnectLaptopModalProps) {
  const [activeTab, setActiveTab] = useState<OsTab>("cmd");
  const [copiedTab, setCopiedTab] = useState<string | null>(null);
  const [dontShowAgain, setDontShowAgain] = useState<boolean>(() => {
    try {
      return localStorage.getItem(HIDE_MODAL_STORAGE_KEY) === "true";
    } catch {
      return false;
    }
  });

  useEffect(() => {
    setCopiedTab(null);
  }, [activeTab, open]);

  const { httpOrigin, bridgeWsUrl } = useMemo(() => deriveCloudOrigins(wsUrl), [wsUrl]);
  const effectiveSession = sessionId || "default";
  const zipUrl = `${httpOrigin}/download/bridge.zip`;
  const singleFileUrl = `${httpOrigin}/download/local_bridge.py`;
  const installPs1Url = `${httpOrigin}/install.ps1?session=${encodeURIComponent(effectiveSession)}`;
  const launchUri = `voiceos://pair?session=${encodeURIComponent(
    effectiveSession,
  )}&cloud=${encodeURIComponent(bridgeWsUrl)}`;

  const commands: Record<OsTab, { label: string; cmd: string; note: string }> = {
    cmd: {
      label: "Windows CMD",
      cmd: `mkdir "%USERPROFILE%\\voiceos-bridge" 2>nul & cd /d "%USERPROFILE%\\voiceos-bridge" & curl -sSL "${zipUrl}" -o bridge.zip && tar -xf bridge.zip && pip install -r requirements-local.txt && set CLOUD_WS_URL=${bridgeWsUrl} && set BRIDGE_TOKEN=<YOUR_TOKEN> && python local_bridge.py --session ${effectiveSession}`,
      note: `Zero-clone bundle from /download/bridge.zip (standalone script also at ${singleFileUrl}).`,
    },
    powershell: {
      label: "Windows PowerShell",
      cmd: `$d="$env:USERPROFILE\\voiceos-bridge"; New-Item -ItemType Directory -Force $d | Out-Null; Set-Location $d; Invoke-WebRequest "${zipUrl}" -OutFile bridge.zip; Expand-Archive bridge.zip -DestinationPath . -Force; pip install -r requirements-local.txt; $env:CLOUD_WS_URL="${bridgeWsUrl}"; $env:BRIDGE_TOKEN="<YOUR_TOKEN>"; python local_bridge.py --session ${effectiveSession}`,
      note: `Or register voiceos:// auto-launch via: $env:BRIDGE_TOKEN="<YOUR_TOKEN>"; irm "${installPs1Url}" | iex`,
    },
    unix: {
      label: "macOS / Linux",
      cmd: `mkdir -p ~/voiceos-bridge && cd ~/voiceos-bridge && curl -sSL "${zipUrl}" -o bridge.zip && unzip -o bridge.zip && pip install websockets pydantic python-dotenv && CLOUD_WS_URL="${bridgeWsUrl}" BRIDGE_TOKEN="<YOUR_TOKEN>" python3 local_bridge.py --session ${effectiveSession}`,
      note: "Uses pure-Python packages only (skips Windows-only Win32/UIA dependencies).",
    },
  };

  if (!open) {
    return null;
  }

  const handleCopy = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      document.body.removeChild(textarea);
    }
    setCopiedTab(key);
    window.setTimeout(() => {
      setCopiedTab((prev) => (prev === key ? null : prev));
    }, 2000);
  };

  const handleToggleDontShow = (checked: boolean) => {
    setDontShowAgain(checked);
    try {
      localStorage.setItem(HIDE_MODAL_STORAGE_KEY, checked ? "true" : "false");
    } catch {
      // ignore storage failure
    }
  };

  const currentCommand = commands[activeTab];

  return (
    <div
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 100,
        background: "rgba(2, 6, 23, 0.78)",
        backdropFilter: "blur(6px)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 16,
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="connect-local-system-title"
        style={{
          width: "100%",
          maxWidth: 640,
          background: "#0f172a",
          border: "1px solid #334155",
          borderRadius: 16,
          padding: 22,
          boxShadow: "0 24px 60px rgba(0, 0, 0, 0.65)",
          color: "#f8fafc",
          maxHeight: "90vh",
          overflowY: "auto",
        }}
      >
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "flex-start",
            gap: 12,
          }}
        >
          <div>
            <h2
              id="connect-local-system-title"
              style={{ margin: 0, fontSize: 18, fontWeight: 700, color: "#f8fafc" }}
            >
              Connect Local System
            </h2>
            <p style={{ margin: "6px 0 0", fontSize: 13, color: "#94a3b8", lineHeight: 1.45 }}>
              Run the local bridge on your computer to unlock volume/media keys, app launching, and
              desktop UI automation for browser session{" "}
              <code style={{ color: "#e2e8f0" }}>{effectiveSession}</code>.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            style={{
              background: "transparent",
              border: "1px solid #334155",
              color: "#cbd5e1",
              borderRadius: 8,
              padding: "4px 10px",
              fontSize: 12,
              cursor: "pointer",
            }}
          >
            Close
          </button>
        </div>

        {/* Live Bridge Status Banner */}
        <div
          style={{
            marginTop: 14,
            padding: "9px 12px",
            borderRadius: 10,
            border: `1px solid ${bridgeOnline ? "#14532d" : "#78350f"}`,
            background: bridgeOnline ? "rgba(20, 83, 45, 0.35)" : "rgba(120, 53, 15, 0.25)",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 10,
            flexWrap: "wrap",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, fontWeight: 600 }}>
            <span
              style={{
                width: 9,
                height: 9,
                borderRadius: "9999px",
                background: bridgeOnline ? "#4ade80" : "#fbbf24",
                display: "inline-block",
              }}
            />
            <span style={{ color: bridgeOnline ? "#86efac" : "#fde68a" }}>
              {bridgeOnline ? "Local Bridge Connected" : "Waiting for local bridge..."}
            </span>
          </div>
          <span style={{ fontSize: 11, color: "#94a3b8" }}>
            Requires Python 3.10+ · Relay: <code>{bridgeWsUrl}</code>
          </span>
        </div>

        {/* Option 1: Already Installed */}
        <div
          style={{
            marginTop: 14,
            background: "#111827",
            border: "1px solid #1e293b",
            borderRadius: 12,
            padding: 14,
          }}
        >
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              flexWrap: "wrap",
            }}
          >
            <div>
              <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
                Already installed the protocol handler?
              </div>
              <div style={{ marginTop: 2, fontSize: 12, color: "#94a3b8" }}>
                Launch the local bridge silently via <code>voiceos://</code>.
              </div>
            </div>
            <a
              href={launchUri}
              style={{
                display: "inline-block",
                background: "#2563eb",
                color: "#ffffff",
                textDecoration: "none",
                borderRadius: 8,
                padding: "8px 14px",
                fontSize: 12,
                fontWeight: 600,
              }}
            >
              Launch Installed Agent
            </a>
          </div>
        </div>

        {/* Option 2: Zero-Clone Copy-Pasteable Terminal Commands */}
        <div
          style={{
            marginTop: 14,
            background: "#111827",
            border: "1px solid #1e293b",
            borderRadius: 12,
            padding: 14,
          }}
        >
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
              Run From Any Machine (No git clone required)
            </div>
            <a
              href={singleFileUrl}
              download="local_bridge.py"
              style={{ fontSize: 12, color: "#38bdf8", textDecoration: "none" }}
            >
              Download local_bridge.py
            </a>
          </div>

          {/* OS Tabs */}
          <div style={{ display: "flex", gap: 6, marginTop: 10, flexWrap: "wrap" }}>
            {(["cmd", "powershell", "unix"] as OsTab[]).map((tab) => {
              const selected = activeTab === tab;
              return (
                <button
                  key={tab}
                  type="button"
                  onClick={() => setActiveTab(tab)}
                  style={{
                    background: selected ? "#1d4ed8" : "#0b1120",
                    color: selected ? "#ffffff" : "#cbd5e1",
                    border: `1px solid ${selected ? "#3b82f6" : "#334155"}`,
                    borderRadius: 8,
                    padding: "6px 11px",
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: "pointer",
                  }}
                >
                  {commands[tab].label}
                </button>
              );
            })}
          </div>

          {/* Command Block + Copy */}
          <div
            style={{
              marginTop: 10,
              display: "flex",
              alignItems: "flex-start",
              gap: 8,
              background: "#020617",
              border: "1px solid #1e293b",
              borderRadius: 8,
              padding: "10px 12px",
            }}
          >
            <code
              style={{
                flex: 1,
                fontSize: 11.5,
                color: "#38bdf8",
                wordBreak: "break-all",
                fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
                lineHeight: 1.5,
              }}
            >
              {currentCommand.cmd}
            </code>
            <button
              type="button"
              onClick={() => void handleCopy(activeTab, currentCommand.cmd)}
              style={{
                background: copiedTab === activeTab ? "#16a34a" : "#1e293b",
                color: "#f8fafc",
                border: "none",
                borderRadius: 6,
                padding: "6px 12px",
                fontSize: 12,
                fontWeight: 600,
                cursor: "pointer",
                flexShrink: 0,
              }}
            >
              {copiedTab === activeTab ? "Copied!" : "Copy"}
            </button>
          </div>

          <div style={{ marginTop: 8, fontSize: 11.5, color: "#94a3b8", lineHeight: 1.45 }}>
            {currentCommand.note} Replace <code style={{ color: "#e2e8f0" }}>&lt;YOUR_TOKEN&gt;</code>{" "}
            with your server&apos;s <code style={{ color: "#e2e8f0" }}>BRIDGE_TOKEN</code> if authentication
            is enabled.
          </div>
        </div>

        {/* Compatibility Note */}
        <div
          style={{
            marginTop: 12,
            fontSize: 11.5,
            color: "#94a3b8",
            background: "#0b1120",
            border: "1px solid #1e293b",
            borderRadius: 8,
            padding: "8px 10px",
            lineHeight: 1.45,
          }}
        >
          <strong style={{ color: "#cbd5e1" }}>Platform Note:</strong> Requires Python 3.10+. Full
          desktop control (Win32 volume/media hotkeys, Start Menu indexing, UI Automation) is built
          for Windows; macOS/Linux clients connect to the relay with web/browser fallback while
          skipping Windows-only calls.
        </div>

        {/* Footer */}
        <div
          style={{
            marginTop: 14,
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <label
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              fontSize: 12,
              color: "#cbd5e1",
              cursor: "pointer",
              userSelect: "none",
            }}
          >
            <input
              type="checkbox"
              checked={dontShowAgain}
              onChange={(e) => handleToggleDontShow(e.target.checked)}
              style={{ accentColor: "#38bdf8", cursor: "pointer" }}
            />
            Don&apos;t show automatically on next visit
          </label>

          <button
            type="button"
            onClick={onClose}
            style={{
              background: "#1e293b",
              color: "#f8fafc",
              border: "1px solid #334155",
              borderRadius: 8,
              padding: "7px 14px",
              fontSize: 12,
              fontWeight: 600,
              cursor: "pointer",
            }}
          >
            Continue in Browser
          </button>
        </div>
      </div>
    </div>
  );
}
