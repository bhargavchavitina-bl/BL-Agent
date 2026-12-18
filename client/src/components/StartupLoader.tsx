import { useEffect, useRef, useState } from "react";
import { APP_NAME } from "../config/appBrand";

interface StartupLoaderProps {
  connected: boolean;
  onFinish: () => void;
}

export function StartupLoader({ connected, onFinish }: StartupLoaderProps) {
  const [showWakeHint, setShowWakeHint] = useState(false);
  const [fading, setFading] = useState(false);
  const finishedRef = useRef(false);

  const startFadeOut = () => {
    setFading((prev) => {
      if (prev) {
        return prev;
      }
      return true;
    });
  };

  useEffect(() => {
    const hintTimer = window.setTimeout(() => {
      setShowWakeHint(true);
    }, 3000);

    const fallbackTimer = window.setTimeout(() => {
      startFadeOut();
    }, 4000);

    return () => {
      window.clearTimeout(hintTimer);
      window.clearTimeout(fallbackTimer);
    };
  }, []);

  useEffect(() => {
    if (!connected) {
      return;
    }
    const briefDelay = window.setTimeout(() => {
      startFadeOut();
    }, 350);
    return () => window.clearTimeout(briefDelay);
  }, [connected]);

  useEffect(() => {
    if (!fading || finishedRef.current) {
      return;
    }
    const doneTimer = window.setTimeout(() => {
      if (!finishedRef.current) {
        finishedRef.current = true;
        onFinish();
      }
    }, 320);
    return () => window.clearTimeout(doneTimer);
  }, [fading, onFinish]);

  return (
    <div
      role="status"
      aria-live="polite"
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 120,
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 16,
        background: "radial-gradient(circle at top, #131c2e 0%, #0b0f17 70%)",
        color: "#f8fafc",
        textAlign: "center",
        padding: 24,
        opacity: fading ? 0 : 1,
        pointerEvents: fading ? "none" : "auto",
        transition: "opacity 300ms ease",
      }}
    >
      <div className="vca-boot-ring-wrap">
        <div className="vca-boot-ring" />
        <div className="vca-boot-bars" aria-hidden="true">
          <span className="vca-boot-bar" />
          <span className="vca-boot-bar" />
          <span className="vca-boot-bar" />
          <span className="vca-boot-bar" />
        </div>
      </div>

      <div>
        <h1 style={{ margin: 0, fontSize: 20, fontWeight: 700, letterSpacing: "-0.01em" }}>
          Voice Command Center
        </h1>
        <p style={{ margin: "6px 0 0", fontSize: 13, color: "#94a3b8" }}>
          {connected
            ? "Connected to cloud orchestrator. Initializing workspace..."
            : "Connecting to cloud orchestrator..."}
        </p>
        {showWakeHint && !connected && (
          <p
            style={{
              margin: "10px auto 0",
              maxWidth: 360,
              fontSize: 12,
              color: "#7dd3fc",
              background: "rgba(56, 189, 248, 0.08)",
              border: "1px solid rgba(56, 189, 248, 0.25)",
              borderRadius: 8,
              padding: "6px 10px",
            }}
          >
            Waking {APP_NAME} server (can take ~1 min on cold start)...
          </p>
        )}
      </div>
    </div>
  );
}
