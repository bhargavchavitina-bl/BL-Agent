import { useEffect, useState } from "react";
import {
  copyTextToClipboard,
  deriveWsBridgeUrl,
  resolveApiBaseUrl,
  type BootstrapSessionData,
} from "../network/apiBase";

interface ConnectLaptopModalProps {
  open: boolean;
  wsUrl: string;
  bridgeOnline: boolean;
  bootstrapSession: BootstrapSessionData | null;
  loadingBootstrap: boolean;
  bootstrapError: string | null;
  onEnsureBootstrap: () => Promise<BootstrapSessionData | null>;
  onGenerateFresh: () => Promise<BootstrapSessionData | null>;
  onClose: () => void;
}

type CommandTab = "cmd" | "powershell" | "unix" | "manual";

const HIDE_MODAL_STORAGE_KEY = "voiceos_hide_connect_modal";

function formatCountdown(remainingSeconds: number): string {
  const clamped = Math.max(0, remainingSeconds);
  const mins = Math.floor(clamped / 60);
  const secs = clamped % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function CommandBlock({
  id,
  title,
  command,
  multiline = false,
  copiedKey,
  onCopy,
}: {
  id: string;
  title: string;
  command: string;
  multiline?: boolean;
  copiedKey: string | null;
  onCopy: (key: string, text: string) => void;
}) {
  const isCopied = copiedKey === id;
  return (
    <div style={{ marginTop: 10 }}>
      <div style={{ fontSize: 12, fontWeight: 600, color: "#cbd5e1", marginBottom: 6 }}>
        {title}
      </div>
      <div
        style={{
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
            wordBreak: multiline ? "normal" : "break-all",
            whiteSpace: multiline ? "pre-wrap" : "normal",
            fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
            lineHeight: 1.5,
          }}
        >
          {command}
        </code>
        <button
          type="button"
          onClick={() => onCopy(id, command)}
          style={{
            background: isCopied ? "#16a34a" : "#1e293b",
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
          {isCopied ? "Copied!" : "Copy"}
        </button>
      </div>
    </div>
  );
}

export function ConnectLaptopModal({
  open,
  wsUrl,
  bridgeOnline,
  bootstrapSession,
  loadingBootstrap,
  bootstrapError,
  onEnsureBootstrap,
  onGenerateFresh,
  onClose,
}: ConnectLaptopModalProps) {
  const [activeTab, setActiveTab] = useState<CommandTab>("cmd");
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [remainingSeconds, setRemainingSeconds] = useState<number>(600);
  const [dontShowAgain, setDontShowAgain] = useState<boolean>(() => {
    try {
      return localStorage.getItem(HIDE_MODAL_STORAGE_KEY) === "true";
    } catch {
      return false;
    }
  });

  useEffect(() => {
    if (!open) {
      return;
    }
    setCopiedKey(null);
    void onEnsureBootstrap();
  }, [open, onEnsureBootstrap]);

  useEffect(() => {
    if (!open || !bootstrapSession) {
      return;
    }
    const updateRemaining = () => {
      const secs = Math.max(0, Math.floor((bootstrapSession.expiresAtMs - Date.now()) / 1000));
      setRemainingSeconds(secs);
    };
    updateRemaining();
    const timer = window.setInterval(updateRemaining, 1000);
    return () => window.clearInterval(timer);
  }, [open, bootstrapSession]);

  if (!open) {
    return null;
  }

  const fallbackApi = resolveApiBaseUrl(wsUrl);
  const apiBase = bootstrapSession?.apiBaseUrl ?? fallbackApi;
  const bootstrapId = bootstrapSession?.bootstrapId ?? "<generating...>";
  const wsBridgeUrl = deriveWsBridgeUrl(apiBase);
  const cmds = bootstrapSession?.commands;

  const cmdOneLine =
    cmds?.windows_cmd_oneline ??
    `powershell -NoProfile -ExecutionPolicy Bypass -Command "irm ${apiBase}/c/${bootstrapId} | iex"`;
  const cmdDirect =
    cmds?.windows_cmd_direct ??
    `if not exist "%LOCALAPPDATA%\\VoiceOS" mkdir "%LOCALAPPDATA%\\VoiceOS" && curl.exe -fsSL ${apiBase}/download/bridge.zip -o "%LOCALAPPDATA%\\VoiceOS\\bridge.zip" && tar -xf "%LOCALAPPDATA%\\VoiceOS\\bridge.zip" -C "%LOCALAPPDATA%\\VoiceOS" && python -m pip install -q -r "%LOCALAPPDATA%\\VoiceOS\\requirements-local.txt" && python "%LOCALAPPDATA%\\VoiceOS\\local_bridge.py" --bootstrap ${bootstrapId} --server ${apiBase}`;
  const cmdReconnect =
    cmds?.windows_cmd_reconnect ?? 'python "%LOCALAPPDATA%\\VoiceOS\\local_bridge.py"';

  const psOneLine = cmds?.windows_powershell ?? `irm ${apiBase}/c/${bootstrapId} | iex`;
  const psReconnect =
    cmds?.windows_powershell_reconnect ?? 'python "$env:LOCALAPPDATA\\VoiceOS\\local_bridge.py"';

  const unixOneLine = cmds?.unix_oneline ?? `curl -fsSL ${apiBase}/c/${bootstrapId}.sh | sh`;
  const unixDirect =
    cmds?.unix_direct ??
    `mkdir -p ~/.voiceos && curl -fsSL ${apiBase}/download/bridge.zip -o ~/.voiceos/bridge.zip && unzip -oq ~/.voiceos/bridge.zip -d ~/.voiceos && python3 -m pip install -q -r ~/.voiceos/requirements-local.txt && python3 ~/.voiceos/local_bridge.py --bootstrap ${bootstrapId} --server ${apiBase}`;
  const unixReconnect = cmds?.unix_reconnect ?? "python3 ~/.voiceos/local_bridge.py";

  const manualCloned =
    cmds?.manual_cloned ?? `python local_bridge.py --bootstrap ${bootstrapId} --server ${apiBase}`;
  const manualEnvFallback = `set CLOUD_WS_URL=${wsBridgeUrl}\nset BRIDGE_TOKEN=<YOUR_ADMIN_BRIDGE_TOKEN>\npython local_bridge.py`;
  const launchUri = `voiceos://pair?bootstrap=${encodeURIComponent(
    bootstrapId,
  )}&server=${encodeURIComponent(apiBase)}`;

  const handleCopy = async (key: string, text: string) => {
    await copyTextToClipboard(text);
    setCopiedKey(key);
    window.setTimeout(() => {
      setCopiedKey((prev) => (prev === key ? null : prev));
    }, 2000);
  };

  const handleToggleDontShow = (checked: boolean) => {
    setDontShowAgain(checked);
    try {
      localStorage.setItem(HIDE_MODAL_STORAGE_KEY, checked ? "true" : "false");
    } catch {
      // ignore storage errors
    }
  };

  const tabItems: Array<{ key: CommandTab; label: string }> = [
    { key: "cmd", label: "Windows CMD" },
    { key: "powershell", label: "Windows PowerShell" },
    { key: "unix", label: "macOS / Linux" },
    { key: "manual", label: "Already Cloned / Manual" },
  ];

  const isExpired = Boolean(bootstrapSession && remainingSeconds <= 0);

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
          maxWidth: 700,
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
              Your browser is automatically paired to{" "}
              <code style={{ color: "#e2e8f0" }}>
                {bootstrapSession?.pairCode ?? "initializing..."}
              </code>
              . Paste one command below on your computer to connect without manual tokens or pairing codes.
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

        {/* Live Bridge Status + Expiry Countdown + Generate Fresh Command */}
        <div
          style={{
            marginTop: 14,
            padding: "10px 12px",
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
              {bridgeOnline ? "Connected" : "Waiting for your laptop..."}
            </span>
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <span style={{ fontSize: 12, color: isExpired ? "#fca5a5" : "#cbd5e1", fontVariantNumeric: "tabular-nums" }}>
              {loadingBootstrap
                ? "Generating session..."
                : bootstrapSession
                  ? isExpired
                    ? "Expired (00:00)"
                    : `Expires in ${formatCountdown(remainingSeconds)}`
                  : "Session pending"}
            </span>
            <button
              type="button"
              disabled={loadingBootstrap}
              onClick={() => void onGenerateFresh()}
              style={{
                background: "#1d4ed8",
                color: "#ffffff",
                border: "1px solid #3b82f6",
                borderRadius: 7,
                padding: "5px 11px",
                fontSize: 12,
                fontWeight: 600,
                cursor: loadingBootstrap ? "wait" : "pointer",
                opacity: loadingBootstrap ? 0.7 : 1,
              }}
            >
              Generate Fresh Command
            </button>
          </div>
        </div>

        {/* Single-use Warning & Prerequisite */}
        <div
          style={{
            marginTop: 10,
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 8,
            fontSize: 12,
            color: "#fcd34d",
            background: "rgba(251, 191, 36, 0.08)",
            border: "1px solid rgba(251, 191, 36, 0.22)",
            borderRadius: 8,
            padding: "7px 10px",
          }}
        >
          <span>This command is unique to your session, expires in 10 minutes, and works once.</span>
          <span style={{ color: "#94a3b8" }}>Requires Python 3.10+</span>
        </div>

        {bootstrapError && (
          <div
            style={{
              marginTop: 10,
              fontSize: 12,
              color: "#fecaca",
              background: "rgba(239, 68, 68, 0.14)",
              border: "1px solid rgba(239, 68, 68, 0.35)",
              borderRadius: 8,
              padding: "8px 10px",
            }}
          >
            {bootstrapError}
          </div>
        )}

        {/* Tabbed Local Connection Commands Section */}
        <div
          style={{
            marginTop: 14,
            background: "#111827",
            border: "1px solid #1e293b",
            borderRadius: 12,
            padding: 14,
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
            Local Connection Commands
          </div>

          <div style={{ display: "flex", gap: 6, marginTop: 10, flexWrap: "wrap" }}>
            {tabItems.map((tab) => {
              const selected = activeTab === tab.key;
              return (
                <button
                  key={tab.key}
                  type="button"
                  onClick={() => setActiveTab(tab.key)}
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
                  {tab.label}
                </button>
              );
            })}
          </div>

          {activeTab === "cmd" && (
            <div>
              <CommandBlock
                id="cmd-oneline"
                title="Option A — One-line auto-connect"
                command={cmdOneLine}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <CommandBlock
                id="cmd-direct"
                title="Option B — Direct CMD (no iex)"
                command={cmdDirect}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <CommandBlock
                id="cmd-reconnect"
                title="Reconnect later (after first setup)"
                command={cmdReconnect}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
            </div>
          )}

          {activeTab === "powershell" && (
            <div>
              <CommandBlock
                id="ps-oneline"
                title="One-line auto-connect"
                command={psOneLine}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <CommandBlock
                id="ps-reconnect"
                title="Reconnect later (after first setup)"
                command={psReconnect}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
            </div>
          )}

          {activeTab === "unix" && (
            <div>
              <CommandBlock
                id="unix-oneline"
                title="One-line auto-connect"
                command={unixOneLine}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <CommandBlock
                id="unix-direct"
                title="Direct download (no curl | sh)"
                command={unixDirect}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <CommandBlock
                id="unix-reconnect"
                title="Reconnect later"
                command={unixReconnect}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <div
                style={{
                  marginTop: 10,
                  fontSize: 11.5,
                  color: "#94a3b8",
                  background: "#0b1120",
                  border: "1px solid #1e293b",
                  borderRadius: 8,
                  padding: "8px 10px",
                  lineHeight: 1.45,
                }}
              >
                Full desktop app/window automation currently targets Windows; macOS/Linux connects
                the bridge relay for supported cross-platform tasks.
              </div>
            </div>
          )}

          {activeTab === "manual" && (
            <div>
              <CommandBlock
                id="manual-cloned"
                title="If you already cloned the repo"
                command={manualCloned}
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <CommandBlock
                id="manual-env"
                title="Admin / Self-Hosted env-var fallback"
                command={manualEnvFallback}
                multiline
                copiedKey={copiedKey}
                onCopy={handleCopy}
              />
              <div
                style={{
                  marginTop: 12,
                  padding: "10px 12px",
                  borderRadius: 8,
                  background: "#0b1120",
                  border: "1px solid #1e293b",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 10,
                  flexWrap: "wrap",
                }}
              >
                <span style={{ fontSize: 12, color: "#94a3b8" }}>
                  Already registered the <code>voiceos://</code> protocol handler?
                </span>
                <a
                  href={launchUri}
                  style={{
                    display: "inline-block",
                    background: "#2563eb",
                    color: "#ffffff",
                    textDecoration: "none",
                    borderRadius: 8,
                    padding: "7px 13px",
                    fontSize: 12,
                    fontWeight: 600,
                  }}
                >
                  Launch Installed Agent
                </a>
              </div>
            </div>
          )}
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
