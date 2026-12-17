import { useEffect, useMemo, useState } from "react";
import {
  detectVisitorOS,
  resolveApiBaseUrl,
  type BootstrapSessionData,
  type ReleaseStatusData,
  type VisitorOS,
} from "../network/apiBase";
import type { CapabilitiesState } from "../types/events";

interface ConnectLaptopModalProps {
  open: boolean;
  wsUrl: string;
  bridgeOnline: boolean;
  capabilities?: CapabilitiesState | null;
  bootstrapSession: BootstrapSessionData | null;
  loadingBootstrap: boolean;
  bootstrapError: string | null;
  onEnsureBootstrap: () => Promise<BootstrapSessionData | null>;
  onGenerateFresh: () => Promise<BootstrapSessionData | null>;
  onClose: () => void;
}

const HIDE_MODAL_STORAGE_KEY = "voiceos_hide_connect_modal";

interface InstallerMeta {
  os: VisitorOS;
  name: string;
  buttonLabel: string;
  altLabel: string;
}

const INSTALLERS: Record<VisitorOS, InstallerMeta> = {
  windows: {
    os: "windows",
    name: "Windows",
    buttonLabel: "Download Beam Leap (Windows .exe)",
    altLabel: "Windows (.exe)",
  },
  macos: {
    os: "macos",
    name: "macOS",
    buttonLabel: "Download Beam Leap (macOS .dmg)",
    altLabel: "macOS (.dmg)",
  },
  linux: {
    os: "linux",
    name: "Linux",
    buttonLabel: "Download Beam Leap (Linux .AppImage)",
    altLabel: "Linux (.AppImage)",
  },
};

const ALL_LAYERS: Array<{ id: string; label: string }> = [
  { id: "api", label: "Layer 1: Direct OS & App APIs" },
  { id: "ui_tree", label: "Layer 2: Semantic UI Tree" },
  { id: "browser_dom", label: "Layer 2: Browser DOM" },
  { id: "vision_gui", label: "Layer 3: Multimodal Vision GUI" },
  { id: "script_runner", label: "Layer 4: Approval-Gated Scripts" },
];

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
  capabilities,
  bootstrapSession,
  loadingBootstrap,
  bootstrapError,
  onEnsureBootstrap,
  onGenerateFresh,
  onClose,
}: ConnectLaptopModalProps) {
  const [remainingSeconds, setRemainingSeconds] = useState<number>(600);
  const [releaseStatus, setReleaseStatus] = useState<ReleaseStatusData | null>(null);
  const [checkingRelease, setCheckingRelease] = useState<boolean>(false);
  const [dontShowAgain, setDontShowAgain] = useState<boolean>(() => {
    try {
      return localStorage.getItem(HIDE_MODAL_STORAGE_KEY) === "true";
    } catch {
      return false;
    }
  });

  const detectedOS = useMemo(() => detectVisitorOS(), []);
  const apiBase = bootstrapSession?.apiBaseUrl ?? resolveApiBaseUrl(wsUrl);

  useEffect(() => {
    if (!open) {
      return;
    }
    void onEnsureBootstrap();
  }, [open, onEnsureBootstrap]);

  useEffect(() => {
    if (!open) {
      return;
    }
    let cancelled = false;
    setCheckingRelease(true);
    fetch(`${apiBase}/api/release-status`, { headers: { Accept: "application/json" } })
      .then(async (resp) => {
        if (!resp.ok) {
          throw new Error(`Status ${resp.status}`);
        }
        return (await resp.json()) as ReleaseStatusData;
      })
      .then((data) => {
        if (!cancelled) {
          setReleaseStatus(data);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setReleaseStatus({
            available: false,
            windows: { url: "", available: false },
            macos: { url: "", available: false },
            linux: { url: "", available: false },
          });
        }
      })
      .finally(() => {
        if (!cancelled) {
          setCheckingRelease(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [open, apiBase]);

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

  const primaryMeta = INSTALLERS[detectedOS];
  const primaryRelease = releaseStatus?.[detectedOS];
  const otherReleases = (Object.keys(INSTALLERS) as VisitorOS[])
    .filter((k) => k !== detectedOS)
    .map((k) => ({ meta: INSTALLERS[k], info: releaseStatus?.[k] }))
    .filter((item) => item.info?.available && item.info.url);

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
  const activeLayers = new Set(capabilities?.available_layers ?? []);
  const missingPermissions = capabilities?.missing_permissions ?? [];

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
          maxWidth: 620,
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
              Connect Beam Leap Desktop Companion
            </h2>
            <p style={{ margin: "6px 0 0", fontSize: 13, color: "#94a3b8", lineHeight: 1.45 }}>
              Isolated session{" "}
              <strong style={{ color: "#e2e8f0" }}>
                {bootstrapSession?.pairCode ?? "initializing..."}
              </strong>{" "}
              connects directly to your own machine. No terminal commands or manual codes needed.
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

        {/* Returning Users: Native Protocol Prompt */}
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
              Returning user? Launch Installed App
            </div>
            <div style={{ marginTop: 2, fontSize: 12, color: "#94a3b8" }}>
              Click Open on the browser prompt to connect your system tray companion automatically.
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

        {/* First-Time Visitors: Verified Release Download OR Clean Pending Status */}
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
            First-Time Setup ({primaryMeta.name} detected)
          </div>

          {checkingRelease && releaseStatus === null ? (
            <p style={{ margin: "8px 0 0", fontSize: 12, color: "#94a3b8" }}>
              Checking desktop installer availability...
            </p>
          ) : primaryRelease?.available && primaryRelease.url ? (
            <>
              <p style={{ margin: "4px 0 12px", fontSize: 12, color: "#94a3b8", lineHeight: 1.45 }}>
                Download Beam Leap, grant desktop permission when prompted, and start running
                multi-step automation.
              </p>

              <a
                href={primaryRelease.url}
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
                Download Beam Leap ({primaryMeta.altLabel})
              </a>

              {otherReleases.length > 0 && (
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
                  {otherReleases.map((item) => (
                    <a
                      key={item.meta.os}
                      href={item.info?.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{ color: "#38bdf8", textDecoration: "none", fontWeight: 600 }}
                    >
                      {item.meta.altLabel}
                    </a>
                  ))}
                </div>
              )}
            </>
          ) : (
            <div style={{ marginTop: 10 }}>
              <div
                role="status"
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 8,
                  padding: "7px 12px",
                  borderRadius: 9999,
                  background: "rgba(251, 191, 36, 0.12)",
                  border: "1px solid rgba(251, 191, 36, 0.35)",
                  color: "#fde68a",
                  fontSize: 12,
                  fontWeight: 600,
                }}
              >
                Desktop installer publishing soon — Web Mode is active
              </div>
              <p style={{ margin: "8px 0 0", fontSize: 12, color: "#94a3b8", lineHeight: 1.45 }}>
                You can continue in browser right now to use voice Q&amp;A, drafting, and web actions.
              </p>
            </div>
          )}
        </div>

        {/* Permissions & Layers Checklist */}
        <div
          style={{
            marginTop: 12,
            background: "#111827",
            border: "1px solid #1e293b",
            borderRadius: 12,
            padding: 13,
          }}
        >
          <div style={{ fontSize: 12.5, fontWeight: 700, color: "#e2e8f0", marginBottom: 8 }}>
            Permissions &amp; Execution Layers Checklist
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 6 }}>
            {ALL_LAYERS.map((layer) => {
              const ready = bridgeOnline && activeLayers.has(layer.id);
              return (
                <div
                  key={layer.id}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    fontSize: 11.5,
                    padding: "5px 8px",
                    borderRadius: 6,
                    background: "#0b1120",
                    border: "1px solid #1e293b",
                  }}
                >
                  <span style={{ color: "#cbd5e1" }}>{layer.label}</span>
                  <span style={{ fontWeight: 700, color: ready ? "#4ade80" : "#94a3b8" }}>
                    {ready ? "Ready" : "Pending"}
                  </span>
                </div>
              );
            })}
          </div>
          {missingPermissions.length > 0 && (
            <div style={{ marginTop: 8, fontSize: 11.5, color: "#fcd34d" }}>
              Missing OS permissions: {missingPermissions.join(", ")}
            </div>
          )}
        </div>

        {/* Unsigned Installer & macOS Permission Note */}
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
          <span style={{ color: "#e2e8f0" }}>Accessibility</span> and{" "}
          <span style={{ color: "#e2e8f0" }}>Screen Recording</span> permissions in{" "}
          <span style={{ color: "#e2e8f0" }}>System Settings → Privacy &amp; Security</span>.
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
              background: "#2563eb",
              color: "#ffffff",
              border: "none",
              borderRadius: 8,
              padding: "8px 15px",
              fontSize: 12,
              fontWeight: 700,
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
