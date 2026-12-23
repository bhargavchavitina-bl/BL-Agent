import { useState } from "react";

export interface HudArtifactItem {
  id: string;
  kind: string;
  label: string;
  metadata?: Record<string, unknown>;
  preview_url: string;
}

interface ArtifactDrawerProps {
  artifacts: HudArtifactItem[];
  sessionId: string;
}

export function ArtifactDrawer({ artifacts, sessionId }: ArtifactDrawerProps) {
  const [open, setOpen] = useState(false);

  if (!artifacts.length) return null;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        style={{
          alignSelf: "flex-start",
          padding: "4px 10px",
          borderRadius: 7,
          border: "1px solid rgba(148,163,184,0.28)",
          background: "rgba(30,41,59,0.75)",
          color: "#cbd5e1",
          fontSize: 11,
          fontWeight: 600,
          cursor: "pointer",
        }}
      >
        {open ? "Hide" : "Show"} Artifacts ({artifacts.length})
      </button>
      {open && (
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          {artifacts.map((art) => {
            const url = `${window.location.origin}${art.preview_url}?session_id=${encodeURIComponent(sessionId)}`;
            const isVideo = art.kind.startsWith("video/");
            const isAudio = art.kind.startsWith("audio/");
            return (
              <div
                key={art.id}
                style={{
                  padding: 8,
                  borderRadius: 8,
                  background: "rgba(15,23,42,0.8)",
                  border: "1px solid rgba(148,163,184,0.18)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 6,
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                  <span style={{ fontSize: 11.5, color: "#f1f5f9", fontWeight: 600 }}>{art.label}</span>
                  <a
                    href={url}
                    target="_blank"
                    rel="noreferrer"
                    style={{ fontSize: 10.5, color: "#7dd3fc", textDecoration: "none" }}
                  >
                    Download
                  </a>
                </div>
                <div style={{ fontSize: 10.5, color: "#94a3b8" }}>
                  {art.kind}
                  {art.metadata?.duration_sec ? ` · ${String(art.metadata.duration_sec)}s` : ""}
                  {art.metadata?.resolution ? ` · ${String(art.metadata.resolution)}` : ""}
                  {art.metadata?.is_proxy ? " · proxy" : ""}
                </div>
                {isVideo && <video controls src={url} style={{ width: "100%", maxHeight: 160, borderRadius: 6 }} />}
                {isAudio && <audio controls src={url} style={{ width: "100%" }} />}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
