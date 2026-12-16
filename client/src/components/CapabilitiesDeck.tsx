interface CapabilitiesDeckProps {
  connected: boolean;
  onTriggerCommand: (cmd: string) => void;
}

const CAPABILITY_GROUPS: Array<{ title: string; commands: string[] }> = [
  {
    title: "Multi-Step Safe Workflows",
    commands: [
      "Open YouTube, search for lo-fi coding music, and mute audio",
      "Open VS Code, open the terminal, and run git status",
      "Open Downloads",
    ],
  },
  {
    title: "Hardware & Fast-Path",
    commands: ["Increase volume", "Mute", "Pause music", "Take screenshot"],
  },
  {
    title: "AI Chat & Multi-Step Email",
    commands: [
      "Explain binary search",
      "Open Gmail, write a leave letter to chavitinavaralxmi@gmail.com, and send it",
    ],
  },
  {
    title: "Permission Gate Demos",
    commands: [
      "Open Google Pay and check balance",
      "Delete files in Downloads/temp",
    ],
  },
];

export function CapabilitiesDeck({
  connected,
  onTriggerCommand,
}: CapabilitiesDeckProps) {
  return (
    <section
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 12,
        padding: 16,
        borderRadius: 14,
        background: "rgba(15, 23, 42, 0.9)",
        border: "1px solid rgba(148, 163, 184, 0.18)",
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700, color: "#e2e8f0" }}>
          Capabilities &amp; 1-Click Voice Triggers
        </h2>
        <span style={{ fontSize: 11, color: "#64748b" }}>Click any phrase to test end-to-end</span>
      </div>

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
          gap: 12,
        }}
      >
        {CAPABILITY_GROUPS.map((group) => (
          <div
            key={group.title}
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 6,
              padding: 10,
              borderRadius: 10,
              background: "rgba(30, 41, 59, 0.55)",
              border: "1px solid rgba(148,163,184,0.12)",
            }}
          >
            <div style={{ fontSize: 12, fontWeight: 700, color: "#93c5fd" }}>{group.title}</div>
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              {group.commands.map((cmd) => (
                <button
                  key={cmd}
                  type="button"
                  disabled={!connected}
                  onClick={() => onTriggerCommand(cmd)}
                  style={{
                    textAlign: "left",
                    padding: "6px 10px",
                    borderRadius: 8,
                    border: "1px solid rgba(148,163,184,0.18)",
                    background: "rgba(15, 23, 42, 0.75)",
                    color: "#e2e8f0",
                    fontSize: 12,
                    cursor: connected ? "pointer" : "not-allowed",
                    opacity: connected ? 1 : 0.5,
                  }}
                >
                  “{cmd}”
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}
