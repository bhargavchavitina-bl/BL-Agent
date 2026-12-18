import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { APP_NAME, APP_SLUG, DESKTOP_SEEN_KEY } from "../config/appBrand";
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
  connected: boolean;
  geminiLive: string;
  bridgeOnline: boolean;
  activePairCode: string;
  localBridgeStatus: "idle" | "connecting" | "connected" | "denied" | "error";
  localBridgeError: string | null;
  capabilities?: CapabilitiesState | null;
  bootstrapSession: BootstrapSessionData | null;
  loadingBootstrap: boolean;
  bootstrapError: string | null;
  onEnsureBootstrap: () => Promise<BootstrapSessionData | null>;
  onGenerateFresh: () => Promise<BootstrapSessionData | null>;
  onPairRemoteLaptop: (pairCode: string) => void;
  onConnectLocalAgent: () => void;
  onClose: () => void;
}

const HIDE_MODAL_STORAGE_KEY = "voiceos_hide_connect_modal";

interface InstallerMeta {
  os: VisitorOS;
  name: string;
  primaryButtonLabel: string;
  shortLabel: string;
}

const INSTALLERS: Record<VisitorOS, InstallerMeta> = {
  windows: {
    os: "windows",
    name: "Windows",
    primaryButtonLabel: `Download ${APP_NAME} for Windows (.exe)`,
    shortLabel: "Windows",
  },
  macos: {
    os: "macos",
    name: "macOS",
    primaryButtonLabel: `Download ${APP_NAME} for macOS (.dmg)`,
    shortLabel: "macOS",
  },
  linux: {
    os: "linux",
    name: "Linux",
    primaryButtonLabel: `Download ${APP_NAME} for Linux (.AppImage)`,
    shortLabel: "Linux",
  },
};

const ALL_LAYERS: Array<{ id: string; label: string }> = [
  { id: "api", label: "Layer 1: Direct OS & App APIs" },
  { id: "ui_tree", label: "Layer 2: Semantic UI Tree" },
  { id: "browser_dom", label: "Layer 2: Browser DOM" },
  { id: "vision_gui", label: "Layer 3: Multimodal Vision GUI" },
  { id: "script_runner", label: "Layer 4: Approval-Gated Scripts" },
];

const RELEASE_REASON_TEXT: Record<string, string> = {
  no_published_release: "Desktop installer publishing soon — Web Mode is active right now.",
  private_or_not_found: "Desktop release repository is unavailable or private right now.",
  missing_assets: "Latest release does not include this OS installer yet — Web Mode is active.",
  rate_limited: "GitHub API rate limit reached temporarily. Try Check Again shortly.",
  error: "Could not verify desktop installer availability right now — Web Mode is active.",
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
  connected,
  geminiLive,
  bridgeOnline,
  activePairCode,
  localBridgeStatus,
  localBridgeError,
  capabilities,
  bootstrapSession,
  loadingBootstrap,
  bootstrapError,
  onEnsureBootstrap,
  onGenerateFresh,
  onPairRemoteLaptop,
  onConnectLocalAgent,
  onClose,
}: ConnectLaptopModalProps) {
  const detectedOS = useMemo(() => detectVisitorOS(), []);
  const [selectedOS, setSelectedOS] = useState<VisitorOS>(detectedOS);
  const [remainingSeconds, setRemainingSeconds] = useState<number>(600);
  const [releaseStatus, setReleaseStatus] = useState<ReleaseStatusData | null>(null);
  const [checkingRelease, setCheckingRelease] = useState<boolean>(false);
  const [protocolFallbackVisible, setProtocolFallbackVisible] = useState<boolean>(false);
  const [revealFirstTimeSetup, setRevealFirstTimeSetup] = useState<boolean>(false);
  const [copiedCommandId, setCopiedCommandId] = useState<string | null>(null);
  const [deviceCodeInput, setDeviceCodeInput] = useState<string>("");
  const [approvingDevice, setApprovingDevice] = useState<boolean>(false);
  const [deviceApproveFeedback, setDeviceApproveFeedback] = useState<{
    tone: "ok" | "error" | "warn";
    message: string;
  } | null>(null);
  const [remoteAccordionOpen, setRemoteAccordionOpen] = useState<boolean>(false);
  const [remoteCodeInput, setRemoteCodeInput] = useState<string>("");
  const [dontShowAgain, setDontShowAgain] = useState<boolean>(() => {
    try {
      return localStorage.getItem(HIDE_MODAL_STORAGE_KEY) === "true";
    } catch {
      return false;
    }
  });

  const bridgeOnlineRef = useRef(bridgeOnline);
  bridgeOnlineRef.current = bridgeOnline;
  const protocolTimerRef = useRef<number | null>(null);
  const copyTimerRef = useRef<number | null>(null);

  const desktopSeen = useMemo(() => {
    if (bridgeOnline) return true;
    try {
      return localStorage.getItem(DESKTOP_SEEN_KEY) === "true";
    } catch {
      return false;
    }
  }, [bridgeOnline, open]);

  const apiBase = bootstrapSession?.apiBaseUrl ?? resolveApiBaseUrl(wsUrl);
  const resolvedPairCode = (activePairCode || bootstrapSession?.pairCode || "").trim();

  const fetchReleaseStatus = useCallback(
    async (forceRefresh = false) => {
      setCheckingRelease(true);
      try {
        const suffix = forceRefresh ? "?refresh=1" : "";
        const resp = await fetch(`${apiBase}/api/release-status${suffix}`, {
          headers: { Accept: "application/json" },
        });
        if (!resp.ok) {
          throw new Error(`Status ${resp.status}`);
        }
        const data = (await resp.json()) as ReleaseStatusData;
        setReleaseStatus(data);
      } catch {
        setReleaseStatus({
          available: false,
          status: "error",
          reason: "error",
          windows: { url: "", available: false },
          macos: { url: "", available: false },
          linux: { url: "", available: false },
        });
      } finally {
        setCheckingRelease(false);
      }
    },
    [apiBase],
  );

  useEffect(() => {
    if (!open) {
      if (protocolTimerRef.current !== null) {
        window.clearTimeout(protocolTimerRef.current);
        protocolTimerRef.current = null;
      }
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
      setProtocolFallbackVisible(false);
      setRevealFirstTimeSetup(false);
      setCopiedCommandId(null);
      return;
    }
    void onEnsureBootstrap();
    void fetchReleaseStatus(false);
  }, [open, onEnsureBootstrap, fetchReleaseStatus]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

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

  const selectedMeta = INSTALLERS[selectedOS];
  const selectedRelease = releaseStatus?.[selectedOS];
  const bootstrapId = bootstrapSession?.bootstrapId ?? "";
  const launchUri = bootstrapId
    ? `${APP_SLUG}://pair?bootstrap=${encodeURIComponent(bootstrapId)}&server=${encodeURIComponent(
        apiBase,
      )}`
    : `${APP_SLUG}://pair?server=${encodeURIComponent(apiBase)}`;
  const connectCmdUrl = bootstrapId
    ? `${apiBase}/download/connect.cmd?bootstrap_id=${encodeURIComponent(bootstrapId)}`
    : "";

  const startProtocolWatcher = () => {
    setProtocolFallbackVisible(false);
    if (protocolTimerRef.current !== null) {
      window.clearTimeout(protocolTimerRef.current);
    }

    let appOpened = false;
    const onBlur = () => {
      appOpened = true;
    };
    const onVisibility = () => {
      if (document.hidden) {
        appOpened = true;
      }
    };
    window.addEventListener("blur", onBlur);
    document.addEventListener("visibilitychange", onVisibility);

    protocolTimerRef.current = window.setTimeout(() => {
      window.removeEventListener("blur", onBlur);
      document.removeEventListener("visibilitychange", onVisibility);
      if (!appOpened && !bridgeOnlineRef.current) {
        setProtocolFallbackVisible(true);
        setRevealFirstTimeSetup(true);
      }
    }, 2500);
  };

  const handleLaunchClick = () => {
    startProtocolWatcher();
  };

  const handleOneClickConnect = async () => {
    let activeSession = bootstrapSession;
    if (!activeSession || remainingSeconds <= 0) {
      activeSession = await onEnsureBootstrap();
    }
    const activeBid = activeSession?.bootstrapId ?? "";
    const activeBase = activeSession?.apiBaseUrl ?? apiBase;
    if (desktopSeen && activeBid) {
      const targetUri = `${APP_SLUG}://pair?bootstrap=${encodeURIComponent(
        activeBid,
      )}&server=${encodeURIComponent(activeBase)}`;
      startProtocolWatcher();
      window.location.href = targetUri;
      return;
    }
    setRevealFirstTimeSetup(true);
  };

  const handleApproveDeviceSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const cleanedUserCode = deviceCodeInput.trim().toUpperCase();
    if (!cleanedUserCode) return;
    const sessionCode = resolvedPairCode;
    if (!sessionCode) {
      setDeviceApproveFeedback({
        tone: "warn",
        message: "Browser session is still initializing. Wait a moment and retry.",
      });
      return;
    }

    setApprovingDevice(true);
    setDeviceApproveFeedback(null);
    try {
      const resp = await fetch(`${apiBase}/api/device/approve`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: JSON.stringify({
          user_code: cleanedUserCode,
          pair_code: sessionCode,
        }),
      });
      const data = (await resp.json().catch(() => ({}))) as {
        detail?: string;
        status?: string;
        user_code?: string;
      };
      if (!resp.ok) {
        setDeviceApproveFeedback({
          tone: resp.status === 429 ? "warn" : "error",
          message:
            data.detail ??
            (resp.status === 429
              ? "Too many attempts. Wait a minute before retrying."
              : "Invalid, expired, or already used code."),
        });
        return;
      }
      setDeviceCodeInput("");
      setDeviceApproveFeedback({
        tone: "ok",
        message: `Approved ${data.user_code ?? cleanedUserCode}! Waiting for laptop to finish connecting...`,
      });
    } catch {
      setDeviceApproveFeedback({
        tone: "error",
        message: "Could not reach server to approve code.",
      });
    } finally {
      setApprovingDevice(false);
    }
  };

  const handleToggleDontShow = (checked: boolean) => {
    setDontShowAgain(checked);
    try {
      localStorage.setItem(HIDE_MODAL_STORAGE_KEY, checked ? "true" : "false");
    } catch {
      // ignore storage failure
    }
  };

  const handleRemoteSubmit = (e: FormEvent) => {
    e.preventDefault();
    const cleaned = remoteCodeInput.trim().toUpperCase();
    if (!cleaned) return;
    onPairRemoteLaptop(cleaned);
    setRemoteCodeInput("");
  };

  const handleCopyCommand = async (id: string, commandText: string) => {
    if (!commandText) return;
    let copied = false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(commandText);
        copied = true;
      }
    } catch {
      copied = false;
    }
    if (!copied) {
      try {
        const el = document.createElement("textarea");
        el.value = commandText;
        el.setAttribute("readonly", "");
        el.style.position = "fixed";
        el.style.opacity = "0";
        document.body.appendChild(el);
        el.select();
        copied = document.execCommand("copy");
        document.body.removeChild(el);
      } catch {
        copied = false;
      }
    }
    if (copied) {
      setCopiedCommandId(id);
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
      copyTimerRef.current = window.setTimeout(() => {
        setCopiedCommandId(null);
      }, 2000);
    }
  };

  const isExpired = Boolean(bootstrapSession && remainingSeconds <= 0);
  const firstTimeCmdLines = [
    `if not exist "%LOCALAPPDATA%\\${APP_SLUG}" mkdir "%LOCALAPPDATA%\\${APP_SLUG}"`,
    `curl.exe -fsSL ${apiBase}/download/bridge.zip -o "%LOCALAPPDATA%\\${APP_SLUG}\\bridge.zip"`,
    `tar -xf "%LOCALAPPDATA%\\${APP_SLUG}\\bridge.zip" -C "%LOCALAPPDATA%\\${APP_SLUG}"`,
    `python -m pip install -r "%LOCALAPPDATA%\\${APP_SLUG}\\requirements-local.txt"`,
    `python "%LOCALAPPDATA%\\${APP_SLUG}\\local_bridge.py"`,
  ].join("\n");
  const reconnectCmd = `python "%LOCALAPPDATA%\\${APP_SLUG}\\local_bridge.py"`;
  const switchSessionCmd = `python "%LOCALAPPDATA%\\${APP_SLUG}\\local_bridge.py" --pair-reset`;
  const installPythonCmd = "winget install -e --id Python.Python.3.13";
  const activeLayers = new Set(capabilities?.available_layers ?? []);
  const missingPermissions = capabilities?.missing_permissions ?? [];
  const webReady = connected && geminiLive === "connected";
  const reasonCode = releaseStatus?.reason ?? releaseStatus?.status ?? "no_published_release";
  const friendlyReason =
    RELEASE_REASON_TEXT[reasonCode] ?? "Desktop installer publishing soon — Web Mode is active.";

  const firstTimeSetupCard = (isPrimary: boolean) => (
    <div
      key="first-time"
      style={{
        marginTop: 14,
        background: "#111827",
        border: `1px solid ${isPrimary ? "#2563eb" : "#1e293b"}`,
        borderRadius: 12,
        padding: 16,
      }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 8,
          flexWrap: "wrap",
        }}
      >
        <div style={{ fontSize: 13, fontWeight: 700, color: "#e2e8f0" }}>
          First-Time Setup ({selectedMeta.name} {selectedOS === detectedOS ? "detected" : "selected"})
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
          <span style={{ fontSize: 11, color: "#64748b", marginRight: 2 }}>Other OS:</span>
          {(["windows", "macos", "linux"] as VisitorOS[]).map((osKey) => {
            const active = selectedOS === osKey;
            return (
              <button
                key={osKey}
                type="button"
                onClick={() => setSelectedOS(osKey)}
                style={{
                  background: active ? "#1e40af" : "#0b1120",
                  color: active ? "#ffffff" : "#94a3b8",
                  border: `1px solid ${active ? "#3b82f6" : "#334155"}`,
                  borderRadius: 6,
                  padding: "3px 8px",
                  fontSize: 11,
                  fontWeight: 600,
                  cursor: "pointer",
                }}
              >
                {INSTALLERS[osKey].shortLabel}
              </button>
            );
          })}
        </div>
      </div>

      {checkingRelease && releaseStatus === null ? (
        <p style={{ margin: "10px 0 0", fontSize: 12, color: "#94a3b8" }}>
          Checking desktop installer availability...
        </p>
      ) : selectedRelease?.available && selectedRelease.url ? (
        <>
          <p style={{ margin: "6px 0 12px", fontSize: 12, color: "#94a3b8", lineHeight: 1.45 }}>
            Download {APP_NAME} for your computer, allow desktop access when prompted, and execute
            full OS automation.
          </p>
          <a
            href={selectedRelease.url}
            target="_blank"
            rel="noopener noreferrer"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              width: "100%",
              boxSizing: "border-box",
              background: isPrimary
                ? "linear-gradient(135deg, #0284c7, #2563eb)"
                : "#1e293b",
              border: isPrimary ? "none" : "1px solid #475569",
              color: "#ffffff",
              textDecoration: "none",
              borderRadius: 10,
              padding: "11px 16px",
              fontSize: 14,
              fontWeight: 700,
              boxShadow: isPrimary ? "0 8px 20px rgba(37, 99, 235, 0.25)" : "none",
            }}
          >
            {selectedMeta.primaryButtonLabel}
          </a>
          {selectedOS === "windows" && connectCmdUrl && !isExpired && (
            <div style={{ marginTop: 8, textAlign: "center" }}>
              <a
                href={connectCmdUrl}
                download={`${APP_SLUG}-Connect.cmd`}
                style={{ fontSize: 11.5, color: "#38bdf8", textDecoration: "underline" }}
              >
                Or download lightweight {APP_SLUG}-Connect.cmd launcher
              </a>
            </div>
          )}
        </>
      ) : (
        <div style={{ marginTop: 10 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <div
              role="status"
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 8,
                padding: "6px 12px",
                borderRadius: 9999,
                background: "rgba(148, 163, 184, 0.14)",
                border: "1px solid rgba(148, 163, 184, 0.3)",
                color: "#e2e8f0",
                fontSize: 12,
                fontWeight: 600,
              }}
            >
              Desktop installer publishing soon
            </div>
            <button
              type="button"
              disabled={checkingRelease}
              onClick={() => void fetchReleaseStatus(true)}
              style={{
                background: "#1e293b",
                color: "#38bdf8",
                border: "1px solid #334155",
                borderRadius: 9999,
                padding: "5px 11px",
                fontSize: 11.5,
                fontWeight: 600,
                cursor: checkingRelease ? "wait" : "pointer",
              }}
            >
              {checkingRelease ? "Checking..." : "Check Again"}
            </button>
          </div>
          <p style={{ margin: "8px 0 0", fontSize: 12, color: "#cbd5e1", lineHeight: 1.45 }}>
            {friendlyReason}{" "}
            <span style={{ fontSize: 10.5, color: "#64748b" }}>(status: {reasonCode})</span>
          </p>
          {selectedOS === "windows" && connectCmdUrl && !isExpired && (
            <div style={{ marginTop: 10 }}>
              <a
                href={connectCmdUrl}
                download={`${APP_SLUG}-Connect.cmd`}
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
                  padding: "10px 14px",
                  fontSize: 13,
                  fontWeight: 700,
                }}
              >
                Download One-Click Connector ({APP_SLUG}-Connect.cmd)
              </a>
              <p style={{ margin: "6px 0 0", fontSize: 11, color: "#94a3b8" }}>
                Downloads bridge, installs requirements, registers <code style={{ color: "#cbd5e1" }}>{APP_SLUG}://</code>, and connects automatically. Windows/browsers may prompt once for unsigned files.
              </p>
            </div>
          )}
        </div>
      )}
    </div>
  );

  const launchInstalledCard = (isPrimary: boolean) => (
    <div
      key="launch-installed"
      style={{
        marginTop: 14,
        background: "#111827",
        border: `1px solid ${isPrimary ? "#2563eb" : "#1e293b"}`,
        borderRadius: 12,
        padding: 15,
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
            {isPrimary ? "Welcome back — Launch Installed App" : "Already installed?"}
          </div>
          <div style={{ marginTop: 2, fontSize: 12, color: "#94a3b8" }}>
            Click Open on the browser prompt to connect {APP_NAME} automatically.
          </div>
        </div>
        <a
          href={launchUri}
          onClick={handleLaunchClick}
          style={{
            display: "inline-block",
            background: isPrimary ? "#2563eb" : "transparent",
            border: isPrimary ? "none" : "1px solid #475569",
            color: isPrimary ? "#ffffff" : "#e2e8f0",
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

      {protocolFallbackVisible && (
        <div
          role="status"
          style={{
            marginTop: 10,
            fontSize: 12,
            color: "#fde68a",
            background: "rgba(251, 191, 36, 0.1)",
            border: "1px solid rgba(251, 191, 36, 0.3)",
            borderRadius: 8,
            padding: "8px 10px",
          }}
        >
          Didn&apos;t open? {APP_NAME} may not be installed on this laptop yet — download and install
          it {desktopSeen ? "below" : "above"}.
        </div>
      )}
    </div>
  );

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
          maxWidth: 650,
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
              Connect {APP_NAME}
            </h2>
            <p style={{ margin: "6px 0 0", fontSize: 13, color: "#94a3b8", lineHeight: 1.45 }}>
              Active Browser Session Code:{" "}
              <strong style={{ color: "#38bdf8", fontFamily: "monospace", letterSpacing: 0.8 }}>
                {resolvedPairCode || "initializing..."}
              </strong>
              . Connect your laptop to unlock full OS, hardware, and file control.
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
            border: `1px solid ${bridgeOnline ? "#14532d" : "#334155"}`,
            background: bridgeOnline ? "rgba(20, 83, 45, 0.35)" : "rgba(30, 41, 59, 0.55)",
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
                background: bridgeOnline ? "#4ade80" : "#94a3b8",
                display: "inline-block",
              }}
            />
            <span style={{ color: bridgeOnline ? "#86efac" : "#e2e8f0" }}>
              {localBridgeStatus === "connected"
                ? "OS Bridge: Local: Connected"
                : bridgeOnline
                  ? `${APP_NAME} Connected (${resolvedPairCode})`
                  : `${APP_NAME}: Not connected (Web Mode ready)`}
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
                ? "Preparing session..."
                : bootstrapSession
                  ? isExpired
                    ? "Session link expired (00:00)"
                    : `Session link valid for ${formatCountdown(remainingSeconds)}`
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
              color: "#fde68a",
              background: "rgba(120, 53, 15, 0.28)",
              border: "1px solid rgba(251, 191, 36, 0.35)",
              borderRadius: 8,
              padding: "8px 10px",
            }}
          >
            {bootstrapError}
          </div>
        )}

        {/* RFC 8628-Style Enter Device Code Approval Card */}
        <div
          style={{
            marginTop: 12,
            background: "linear-gradient(135deg, rgba(16, 185, 129, 0.14), rgba(14, 165, 233, 0.12))",
            border: "1px solid rgba(16, 185, 129, 0.45)",
            borderRadius: 12,
            padding: 15,
          }}
        >
          <div style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
            <div style={{ fontSize: 14, fontWeight: 700, color: "#6ee7b7" }}>
              Enter Device Code (No Key Needed)
            </div>
            <span style={{ fontSize: 11.5, color: "#cbd5e1" }}>
              Binds directly to session{" "}
              <strong style={{ color: "#f8fafc", fontFamily: "monospace" }}>
                {resolvedPairCode || "..."}
              </strong>
            </span>
          </div>
          <p style={{ margin: "4px 0 10px", fontSize: 12, color: "#cbd5e1", lineHeight: 1.45 }}>
            Run the CMD command below on any Windows laptop and enter the 6-character code printed
            in your terminal. No secrets or environment variables needed.
          </p>

          <form
            onSubmit={(e) => void handleApproveDeviceSubmit(e)}
            style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}
          >
            <input
              type="text"
              value={deviceCodeInput}
              onChange={(e) =>
                setDeviceCodeInput(e.target.value.toUpperCase().replace(/[^A-Z0-9-]/g, ""))
              }
              placeholder="Enter 6-char code (e.g. BCD-234)"
              maxLength={10}
              aria-label="Device code"
              style={{
                flex: 1,
                minWidth: 210,
                padding: "9px 12px",
                borderRadius: 8,
                border: "1px solid #334155",
                background: "#060b16",
                color: "#f8fafc",
                fontSize: 14,
                fontWeight: 700,
                letterSpacing: 1.5,
                fontFamily: "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace",
              }}
            />
            <button
              type="submit"
              disabled={!deviceCodeInput.trim() || approvingDevice || !resolvedPairCode}
              style={{
                background:
                  !deviceCodeInput.trim() || approvingDevice || !resolvedPairCode
                    ? "#334155"
                    : "linear-gradient(135deg, #10b981, #059669)",
                color: "#ffffff",
                border: "none",
                borderRadius: 8,
                padding: "9px 16px",
                fontSize: 13,
                fontWeight: 700,
                cursor:
                  !deviceCodeInput.trim() || approvingDevice || !resolvedPairCode
                    ? "not-allowed"
                    : "pointer",
                whiteSpace: "nowrap",
              }}
            >
              {approvingDevice ? "Approving..." : "Approve & Connect"}
            </button>
          </form>

          <div style={{ marginTop: 7, fontSize: 11, color: "#fbbf24" }}>
            Caution: Only approve a code shown on a laptop you physically control.
          </div>

          {(deviceApproveFeedback || bridgeOnline) && (
            <div
              role="status"
              style={{
                marginTop: 8,
                fontSize: 12,
                padding: "7px 10px",
                borderRadius: 8,
                color: bridgeOnline
                  ? "#86efac"
                  : deviceApproveFeedback?.tone === "ok"
                    ? "#86efac"
                    : deviceApproveFeedback?.tone === "warn"
                      ? "#fde68a"
                      : "#fca5a5",
                background: bridgeOnline
                  ? "rgba(22, 163, 74, 0.16)"
                  : deviceApproveFeedback?.tone === "ok"
                    ? "rgba(22, 163, 74, 0.16)"
                    : deviceApproveFeedback?.tone === "warn"
                      ? "rgba(245, 158, 11, 0.14)"
                      : "rgba(239, 68, 68, 0.14)",
                border: "1px solid rgba(148, 163, 184, 0.22)",
              }}
            >
              {bridgeOnline
                ? `Connected! Laptop is paired to session ${resolvedPairCode}.`
                : deviceApproveFeedback?.message}
            </div>
          )}
        </div>

        {/* Multi-Line Windows CMD Setup Block (%LOCALAPPDATA%\bl-agent, no -q on pip) */}
        <div
          style={{
            marginTop: 12,
            background: "#0b1324",
            border: "1px solid #0ea5e9",
            borderRadius: 12,
            padding: 14,
          }}
        >
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 8,
              flexWrap: "wrap",
            }}
          >
            <div>
              <div style={{ fontSize: 13.5, fontWeight: 700, color: "#38bdf8" }}>
                Windows CMD Setup (No Secret Key Required)
              </div>
              <span style={{ fontSize: 11, color: "#94a3b8" }}>
                Run in Command Prompt (<code style={{ color: "#e2e8f0" }}>cmd</code>), then enter the
                6-character code above
              </span>
            </div>
            <button
              type="button"
              disabled={localBridgeStatus === "connecting" || localBridgeStatus === "connected"}
              onClick={onConnectLocalAgent}
              style={{
                background:
                  localBridgeStatus === "connected" ? "#15803d" : "#1e293b",
                color: "#ffffff",
                border: localBridgeStatus === "connected" ? "none" : "1px solid #475569",
                borderRadius: 8,
                padding: "6px 12px",
                fontSize: 11.5,
                fontWeight: 700,
                cursor:
                  localBridgeStatus === "connecting" || localBridgeStatus === "connected"
                    ? "default"
                    : "pointer",
                whiteSpace: "nowrap",
              }}
            >
              {localBridgeStatus === "connected"
                ? "Local: Connected"
                : localBridgeStatus === "connecting"
                  ? "Connecting..."
                  : "Connect Local Agent (--local)"}
            </button>
          </div>

          {localBridgeError && (
            <div
              role="alert"
              style={{
                marginTop: 10,
                fontSize: 12,
                color: "#fde68a",
                background: "rgba(120, 53, 15, 0.3)",
                border: "1px solid rgba(251, 191, 36, 0.35)",
                borderRadius: 8,
                padding: "8px 10px",
              }}
            >
              {localBridgeError}
            </div>
          )}

          <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 10 }}>
            {[
              {
                id: "first-time",
                title: "First-Time Setup & Pair (multi-line CMD — visible install progress)",
                command: firstTimeCmdLines,
                primaryCopy: true,
              },
              {
                id: "reconnect",
                title: "Reconnect Later",
                command: reconnectCmd,
                primaryCopy: false,
              },
              {
                id: "pair-reset",
                title: "Switch Browser Tab / Account",
                command: switchSessionCmd,
                primaryCopy: false,
              },
              {
                id: "python",
                title: "Install Python (only if missing)",
                command: installPythonCmd,
                primaryCopy: false,
              },
            ].map((item) => {
              const isCopied = copiedCommandId === item.id;
              return (
                <div
                  key={item.id}
                  style={{
                    background: "#060b16",
                    border: "1px solid #1e293b",
                    borderRadius: 8,
                    padding: "8px 10px",
                  }}
                >
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 8,
                      marginBottom: 6,
                    }}
                  >
                    <span style={{ fontSize: 11.5, fontWeight: 700, color: "#cbd5e1" }}>
                      {item.title}
                    </span>
                    <button
                      type="button"
                      onClick={() => void handleCopyCommand(item.id, item.command)}
                      style={{
                        background: isCopied
                          ? "#15803d"
                          : item.primaryCopy
                            ? "#0284c7"
                            : "#1e293b",
                        color: "#ffffff",
                        border: isCopied || item.primaryCopy ? "none" : "1px solid #475569",
                        borderRadius: 6,
                        padding: "4px 10px",
                        fontSize: 11.5,
                        fontWeight: 700,
                        cursor: "pointer",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {isCopied ? "Copied!" : "Copy"}
                    </button>
                  </div>
                  <pre
                    style={{
                      margin: 0,
                      fontSize: 11,
                      lineHeight: 1.5,
                      color: "#e2e8f0",
                      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace",
                      whiteSpace: "pre-wrap",
                      wordBreak: "break-all",
                      userSelect: "all",
                    }}
                  >
                    {item.command}
                  </pre>
                </div>
              );
            })}
          </div>
        </div>

        {/* 1-Click Protocol Auto-Connect */}
        <div
          style={{
            marginTop: 12,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 10,
            flexWrap: "wrap",
            padding: "12px 14px",
            borderRadius: 12,
            background: "rgba(30, 41, 59, 0.55)",
            border: "1px solid #334155",
          }}
        >
          <div>
            <div style={{ fontSize: 13, fontWeight: 700, color: "#f8fafc" }}>
              1-Click Protocol Auto-Connect
            </div>
            <div style={{ fontSize: 11.5, color: "#94a3b8", marginTop: 2 }}>
              {desktopSeen
                ? `Opens your installed ${APP_NAME} automatically via ${APP_SLUG}://pair.`
                : "Try launching an installed companion, or open First-Time Setup below."}
            </div>
          </div>
          <button
            type="button"
            disabled={loadingBootstrap}
            onClick={() => void handleOneClickConnect()}
            style={{
              background: "#1e293b",
              color: "#e2e8f0",
              border: "1px solid #475569",
              borderRadius: 8,
              padding: "8px 14px",
              fontSize: 12.5,
              fontWeight: 700,
              cursor: loadingBootstrap ? "wait" : "pointer",
              whiteSpace: "nowrap",
            }}
          >
            Connect This Laptop
          </button>
        </div>

        {/* Dynamic CTA Priority: First-Time Visitor vs Returning User */}
        {desktopSeen ? (
          <>
            {launchInstalledCard(true)}
            {(revealFirstTimeSetup || protocolFallbackVisible) && firstTimeSetupCard(false)}
          </>
        ) : (
          <>
            {firstTimeSetupCard(true)}
            {launchInstalledCard(false)}
          </>
        )}

        {/* Honest Permissions & Layers Checklist */}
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
            Capabilities &amp; Permissions Checklist
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(230px, 1fr))", gap: 6 }}>
            <div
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
              <span style={{ color: "#e2e8f0" }}>Voice Q&amp;A &amp; Web Actions</span>
              <span style={{ fontWeight: 700, color: webReady ? "#4ade80" : "#fbbf24" }}>
                {webReady ? "Ready" : connected ? geminiLive : "Connecting"}
              </span>
            </div>

            {ALL_LAYERS.map((layer) => {
              const active = bridgeOnline && activeLayers.has(layer.id);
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
                  <span style={{ fontWeight: 700, color: active ? "#4ade80" : "#94a3b8" }}>
                    {active ? "Active" : "Needs Desktop App"}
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

        {/* Optional Collapsed Remote-Device Accordion */}
        <div style={{ marginTop: 10 }}>
          <button
            type="button"
            onClick={() => setRemoteAccordionOpen((v) => !v)}
            style={{
              background: "transparent",
              border: "none",
              color: "#94a3b8",
              fontSize: 12,
              cursor: "pointer",
              padding: "4px 0",
              textDecoration: "underline",
            }}
          >
            {remoteAccordionOpen
              ? "Hide remote laptop pairing"
              : "Connecting to a different laptop?"}
          </button>

          {remoteAccordionOpen && (
            <form
              onSubmit={handleRemoteSubmit}
              style={{
                marginTop: 6,
                display: "flex",
                alignItems: "center",
                gap: 8,
                flexWrap: "wrap",
                background: "#0b1120",
                border: "1px solid #1e293b",
                borderRadius: 8,
                padding: 10,
              }}
            >
              <input
                type="text"
                value={remoteCodeInput}
                onChange={(e) => setRemoteCodeInput(e.target.value.toUpperCase())}
                placeholder="Enter remote laptop code (e.g. A7X-92K)"
                maxLength={10}
                style={{
                  flex: 1,
                  minWidth: 200,
                  padding: "6px 10px",
                  borderRadius: 7,
                  border: "1px solid #334155",
                  background: "#0f172a",
                  color: "#f8fafc",
                  fontSize: 12,
                }}
              />
              <button
                type="submit"
                disabled={!remoteCodeInput.trim() || !connected}
                style={{
                  padding: "6px 12px",
                  borderRadius: 7,
                  border: "none",
                  background: "#2563eb",
                  color: "#ffffff",
                  fontSize: 12,
                  fontWeight: 600,
                  cursor: remoteCodeInput.trim() && connected ? "pointer" : "not-allowed",
                }}
              >
                Connect Remote
              </button>
            </form>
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
