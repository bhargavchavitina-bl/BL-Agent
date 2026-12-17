import { useEffect, useMemo, useState } from "react";
import {
  detectVisitorOS,
  resolveApiBaseUrl,
  resolveReleaseBaseUrl,
  type BootstrapSessionData,
  type VisitorOS,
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

const HIDE_MODAL_STORAGE_KEY = "voiceos_hide_connect_modal";

interface InstallerSpec {
  os: VisitorOS;
  name: string;
  buttonLabel: string;
  altLabel: string;
  filename: string;
}

const INSTALLERS: Record<VisitorOS, InstallerSpec> = {
  windows: {
    os: "windows",
    name: "Windows",
    buttonLabel: "Download for Windows (.exe)",
    altLabel: "Windows (.exe)",
    filename: "BeamLeap-Setup-Windows.exe",
  },
  macos: {
    os: "macos",
    name: "macOS",
    buttonLabel: "Download for macOS (.dmg)",
    altLabel: "macOS (.dmg)",
    filename: "BeamLeap-macOS-arm64.dmg",
  },
  linux: {
    os: "linux",
    name: "Linux",
    buttonLabel: "Download for Linux (.AppImage)",
    altLabel: "Linux (.AppImage)",
    filename: "BeamLeap-Linux-x86_64.AppImage",
  },
};

function formatCountdown(remainingSeconds: number): string {
  const clamped = Math.max(0, remainingSeconds);
  const mins = Math.floor(clamped / 60);
  const secs = clamped % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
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
  const [remainingSeconds, setRemainingSeconds] = useState<number>(600);
  const [dontShowAgain, setDontShowAgain] = useState<boolean>(() => {
    try {
      return localStorage.getItem(HIDE_MODAL_STORAGE_KEY) === "true";
    } catch {
      return false;
    }
  });

  const detectedOS = useMemo(() => detectVisitorOS(), []);
  const releaseBase = useMemo(() => resolveReleaseBaseUrl(), []);

  useEffect(() => {
    if (!open) {
      return;
    }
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

  const primaryInstaller = INSTALLERS[detectedOS];
  const secondaryInstallers = (Object.keys(INSTALLERS) as VisitorOS[])
    .filter((k) => k !== detectedOS)
    .map((k) => INSTALLERS[k]);

  const apiBase = bootstrapSession?.apiBaseUrl ?? resolveApiBaseUrl(wsUrl);
  const bootstrapId = bootstrapSession?.bootstrapId ?? "";
  const launchUri = bootstrapId
    ? `beamleap://pair?bootstrap=${encodeURIComponent(bootstrapId)}&server=${encodeURIComponent(
        apiBase,
      )}`
    : `beamleap://pair?server=${encodeURIComponent(apiBase)}`;

  const handleToggleDontShow = (checked: boolean) => {
    setDontShowAgain(checked);
    try {
      localStorage.setItem(HIDE_MODAL_STORAGE_KEY, checked ? "true" : "false");
    } catch {
      // ignore storage failure
    }
  };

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
          maxWidth: 600,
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
              Connect BeamLeap Desktop App
            </h2>
            <p style={{ margin: "6px 0 0", fontSize: 13, color: "#94a3b8", lineHeight: 1.45 }}>
              Your browser session is paired automatically to{" "}
              <strong style={{ color: "#e2e8f0" }}>
                {bootstrapSession?.pairCode ?? "initializing..."}
              </strong>
              . Install the lightweight system tray companion or launch it if already installed.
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

        {/* Live Bridge Status + Expiry Countdown */}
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
            <span
              style={{
                fontSize: 12,
                color: isExpired ? "#fca5a5" : "#cbd5e1",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {loadingBootstrap
                ? "Preparing link..."
                : bootstrapSession
                  ? isExpired
                    ? "Link expired (00:00)"
                    : `Link valid for ${formatCountdown(remainingSeconds)}`
                  : "Session pending"}
            </span>
            <button
              type="button"
              disabled={loadingBootstrap}
              onClick={() => void onGenerateFresh()}
              style={{
                background: "#1e293b",
                color: "#e2e8f0",
                border: "1px solid #475569",
                borderRadius: 7,
                padding: "5px 10px",
                fontSize: 12,
                fontWeight: 600,
                cursor: loadingBootstrap ? "wait" : "pointer",
                opacity: loadingBootstrap ? 0.7 : 1,
              }}
            >
              Refresh Link
            </button>
          </div>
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

        {/* Primary Returning-User Launch Action */}
        <div
          style={{
            marginTop: 14,
            background: "#111827",
            border: "1px solid #1e293b",
            borderRadius: 12,
            padding: 15,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <div>
            <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
              Already installed BeamLeap?
            </div>
            <div style={{ marginTop: 2, fontSize: 12, color: "#94a3b8" }}>
              One click wakes the system tray app and pairs your session automatically.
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
              padding: "9px 16px",
              fontSize: 13,
              fontWeight: 700,
              whiteSpace: "nowrap",
            }}
          >
            Launch Installed App
          </a>
        </div>

        {/* OS-Aware Compiled Desktop Installer Download */}
        <div
          style={{
            marginTop: 14,
            background: "#111827",
            border: "1px solid #1e293b",
            borderRadius: 12,
            padding: 16,
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
            First-Time Setup — Desktop Installer ({primaryInstaller.name} detected)
          </div>
          <p style={{ margin: "4px 0 12px", fontSize: 12, color: "#94a3b8", lineHeight: 1.45 }}>
            No developer tools or manual pairing codes required. Download, run once, and allow
            desktop control when prompted.
          </p>

          <a
            href={`${releaseBase}/${primaryInstaller.filename}`}
            target="_blank"
            rel="noopener noreferrer"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              width: "100%",
              boxSizing: "border-box",
              background: "linear-gradient(135deg, #0284c7, #2563eb)",
              color: "#ffffff",
              textDecoration: "none",
              borderRadius: 10,
              padding: "11px 16px",
              fontSize: 14,
              fontWeight: 700,
              boxShadow: "0 8px 20px rgba(37, 99, 235, 0.25)",
            }}
          >
            {primaryInstaller.buttonLabel}
          </a>

          <div
            style={{
              marginTop: 10,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              gap: 14,
              flexWrap: "wrap",
              fontSize: 12,
              color: "#94a3b8",
            }}
          >
            <span>Other platforms:</span>
            {secondaryInstallers.map((inst) => (
              <a
                key={inst.os}
                href={`${releaseBase}/${inst.filename}`}
                target="_blank"
                rel="noopener noreferrer"
                style={{ color: "#38bdf8", textDecoration: "none", fontWeight: 600 }}
              >
                {inst.altLabel}
              </a>
            ))}
          </div>
        </div>

        {/* Unsigned Installer & macOS Accessibility Guidance */}
        <div
          style={{
            marginTop: 12,
            fontSize: 11.5,
            color: "#94a3b8",
            background: "#0b1120",
            border: "1px solid #1e293b",
            borderRadius: 8,
            padding: "9px 11px",
            lineHeight: 1.45,
          }}
        >
          <strong style={{ color: "#cbd5e1" }}>Setup Note:</strong> Unsigned community builds may
          trigger a Windows SmartScreen notice (choose{" "}
          <span style={{ color: "#e2e8f0" }}>More info → Run anyway</span>). On macOS, grant{" "}
          <span style={{ color: "#e2e8f0" }}>Accessibility</span> permission in{" "}
          <span style={{ color: "#e2e8f0" }}>System Settings → Privacy &amp; Security</span> for
          full keyboard and window automation.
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
            Continue in Browser (Web Mode)
          </button>
        </div>
      </div>
    </div>
  );
}
