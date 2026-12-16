import { useState } from "react";

interface ConnectLaptopModalProps {
  open: boolean;
  sessionId: string;
  wsUrl: string;
  onClose: () => void;
}

function deriveCloudOrigins(wsUrl: string): { httpBase: string; wsBridge: string } {
  try {
    const parsed = new URL(wsUrl);
    const isLocalHost = parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost";
    if (!isLocalHost) {
      const httpProto = parsed.protocol === "wss:" ? "https:" : "http:";
      return {
        httpBase: `${httpProto}//${parsed.host}`,
        wsBridge: `${parsed.protocol}//${parsed.host}/ws/bridge`,
      };
    }
  } catch {
    // Fallback to Render defaults
  }
  return {
    httpBase: "https://bl-agent.onrender.com",
    wsBridge: "wss://bl-agent.onrender.com/ws/bridge",
  };
}

export function ConnectLaptopModal({
  open,
  sessionId,
  wsUrl,
  onClose,
}: ConnectLaptopModalProps) {
  const [copied, setCopied] = useState(false);

  if (!open) {
    return null;
  }

  const { httpBase, wsBridge } = deriveCloudOrigins(wsUrl);
  const protocolUri = `voiceos://pair?session=${encodeURIComponent(sessionId)}&cloud=${encodeURIComponent(wsBridge)}`;
  const installCmd = `irm ${httpBase}/install.ps1?session=${encodeURIComponent(sessionId)} | iex`;

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(installCmd);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard fallback ignored
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="connect-laptop-title"
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(2, 6, 23, 0.78)",
        backdropFilter: "blur(6px)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 16,
        zIndex: 1000,
      }}
    >
      <div
        style={{
          width: "100%",
          maxWidth: 560,
          borderRadius: 18,
          background: "#0f172a",
          border: "1px solid rgba(59, 130, 246, 0.45)",
          boxShadow: "0 24px 60px rgba(0,0,0,0.65)",
          padding: 22,
          display: "flex",
          flexDirection: "column",
          gap: 14,
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h3 id="connect-laptop-title" style={{ margin: 0, fontSize: 18, color: "#f8fafc" }}>
            Connect This Laptop
          </h3>
          <span
            style={{
              fontSize: 12,
              fontFamily: "monospace",
              padding: "4px 10px",
              borderRadius: 999,
              background: "rgba(37, 99, 235, 0.2)",
              color: "#93c5fd",
            }}
          >
            Session: {sessionId}
          </span>
        </div>

        <p style={{ margin: 0, fontSize: 13, color: "#cbd5e1", lineHeight: 1.5 }}>
          Pair your Windows laptop to unlock full desktop app launching, UI automation, volume/media controls, and file management.
        </p>

        {/* Option A: Launch Installed Agent */}
        <div
          style={{
            padding: 12,
            borderRadius: 12,
            background: "rgba(30, 41, 59, 0.75)",
            border: "1px solid rgba(148, 163, 184, 0.2)",
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
            Option 1: Already Installed?
          </div>
          <a
            href={protocolUri}
            style={{
              display: "inline-block",
              width: "fit-content",
              padding: "8px 16px",
              borderRadius: 10,
              background: "#2563eb",
              color: "#ffffff",
              fontWeight: 700,
              fontSize: 13,
              textDecoration: "none",
            }}
          >
            Launch Installed Agent
          </a>
        </div>

        {/* Option B: One-Line PowerShell Installer */}
        <div
          style={{
            padding: 12,
            borderRadius: 12,
            background: "rgba(30, 41, 59, 0.75)",
            border: "1px solid rgba(148, 163, 184, 0.2)",
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
            Option 2: First-Time Windows Setup (One-Line PowerShell)
          </div>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <code
              style={{
                flex: 1,
                padding: "8px 10px",
                borderRadius: 8,
                background: "#020617",
                color: "#86efac",
                fontSize: 11.5,
                overflowX: "auto",
                whiteSpace: "nowrap",
              }}
            >
              {installCmd}
            </code>
            <button
              type="button"
              onClick={() => void handleCopy()}
              style={{
                padding: "8px 12px",
                borderRadius: 8,
                border: "none",
                background: copied ? "#16a34a" : "#334155",
                color: "#ffffff",
                fontWeight: 600,
                fontSize: 12,
                cursor: "pointer",
              }}
            >
              {copied ? "Copied!" : "Copy"}
            </button>
          </div>
          <div style={{ fontSize: 11, color: "#94a3b8" }}>
            Installs dependencies, registers <code>voiceos://</code> protocol, and auto-connects session <strong>{sessionId}</strong>.
          </div>
        </div>

        <div style={{ display: "flex", justifyContent: "flex-end" }}>
          <button
            type="button"
            onClick={onClose}
            style={{
              padding: "8px 16px",
              borderRadius: 10,
              border: "1px solid rgba(148,163,184,0.28)",
              background: "transparent",
              color: "#e2e8f0",
              fontWeight: 600,
              cursor: "pointer",
            }}
          >
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
