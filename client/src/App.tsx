import { useCallback, useEffect, useRef, useState } from "react";
import { RingBufferAudioPlayer } from "./audio/audioPlayer";
import { MicStream } from "./audio/micStream";
import { SilenceGuard, shouldForwardMicChunk } from "./audio/silenceGuard";
import { StopKeywordSpotter } from "./audio/stopKeywordSpotter";
import { VadDetector } from "./audio/vadDetector";
import { CapabilitiesDeck } from "./components/CapabilitiesDeck";
import { ConnectLaptopModal } from "./components/ConnectLaptopModal";
import { GuardrailPanel } from "./components/GuardrailPanel";
import { OpenNotificationToast } from "./components/OpenNotificationToast";
import { PermissionModal } from "./components/PermissionModal";
import { StartupLoader } from "./components/StartupLoader";
import { TaskTimeline } from "./components/TaskTimeline";
import { TelemetryBar } from "./components/TelemetryBar";
import { TranscriptPanel } from "./components/TranscriptPanel";
import { VoiceHudController } from "./components/VoiceHudController";
import { APP_NAME } from "./config/appBrand";
import {
  resolveApiBaseUrl,
  type BootstrapSessionData,
} from "./network/apiBase";
import { OrchestratorWsClient } from "./network/wsClient";
import { agentStore, useAgentStore } from "./state/agentStore";
import type { GuardrailRule } from "./types/events";

// Module-level lock prevents StrictMode double-mounts from minting two competing sessions
let moduleBootstrapPromise: Promise<BootstrapSessionData | null> | null = null;
let moduleBootstrapSession: BootstrapSessionData | null = null;

const WS_URL =
  (import.meta as unknown as { env?: Record<string, string> }).env?.VITE_WS_URL ??
  (window.location.port === "5173"
    ? `ws://${window.location.hostname || "127.0.0.1"}:8765/ws`
    : `${window.location.protocol === "https:" ? "wss" : "ws"}://${window.location.host}/ws/client`);

export function App() {
  const state = useAgentStore();
  const [connectModalOpen, setConnectModalOpen] = useState(false);
  const [startupDone, setStartupDone] = useState(false);
  const [openToastVisible, setOpenToastVisible] = useState(false);
  const [bootstrapSession, setBootstrapSession] = useState<BootstrapSessionData | null>(null);
  const [loadingBootstrap, setLoadingBootstrap] = useState(false);
  const [bootstrapError, setBootstrapError] = useState<string | null>(null);
  const [allowBargeIn, setAllowBargeIn] = useState(false);
  const wsRef = useRef<OrchestratorWsClient | null>(null);
  const micRef = useRef<MicStream | null>(null);
  const spotterRef = useRef<StopKeywordSpotter | null>(null);
  const playerRef = useRef<RingBufferAudioPlayer | null>(null);
  const micActiveRef = useRef(false);
  const allowBargeInRef = useRef(false);
  const lastSpeakingEndedAtMsRef = useRef(0);
  const smoothedRmsRef = useRef(0);
  const silenceGuardRef = useRef(new SilenceGuard());
  const autoPromptedRef = useRef(false);
  const bootstrapRef = useRef<BootstrapSessionData | null>(null);
  const bootstrapInFlightRef = useRef<Promise<BootstrapSessionData | null> | null>(null);

  useEffect(() => {
    const player = new RingBufferAudioPlayer(24000, (speaking) => {
      agentStore.setState({ assistantSpeaking: speaking });
      if (speaking) {
        silenceGuardRef.current.noteUserActivity(Date.now());
        if (agentStore.getState().micWarning) {
          agentStore.setState({ micWarning: null });
        }
      } else {
        lastSpeakingEndedAtMsRef.current = Date.now();
      }
    });
    const ws = new OrchestratorWsClient(WS_URL, player);
    playerRef.current = player;
    wsRef.current = ws;
    ws.connect();

    const vad = new VadDetector({
      onSpeechStart: () => agentStore.setState({ vadSpeaking: true }),
      onSpeechEnd: () => agentStore.setState({ vadSpeaking: false }),
    });

    const spotter = new StopKeywordSpotter(
      (ev) => {
        ws.sendStop(`keyword:${ev.keyword}`);
      },
      {
        onInterimTranscript: (text, isFinal) => {
          // Half-duplex gate: ignore speaker echo transcripts while assistant speaks (+500 ms tail)
          if (
            !shouldForwardMicChunk({
              allowBargeIn: allowBargeInRef.current,
              isAssistantSpeaking: player.isSpeaking,
              lastSpeakingEndedAtMs: lastSpeakingEndedAtMsRef.current,
              nowMs: Date.now(),
              tailGraceMs: 500,
            })
          ) {
            return;
          }
          silenceGuardRef.current.noteUserActivity(Date.now());
          ws.sendTranscript(text, isFinal);
        },
      }
    );
    spotterRef.current = spotter;

    const mic = new MicStream(
      (_pcm16, float32) => {
        spotter.processAudioFrame(float32);
        const decision = vad.processFrame(float32);
        if (micActiveRef.current) {
          // Fast attack / smooth decay envelope for responsive dotted waveform
          const prev = smoothedRmsRef.current;
          const next =
            decision.rms >= prev
              ? prev * 0.25 + decision.rms * 0.75
              : prev * 0.8 + decision.rms * 0.2;
          smoothedRmsRef.current = next;

          const cur = agentStore.getState();
          const guardRes = silenceGuardRef.current.update({
            nowMs: Date.now(),
            rms: decision.rms,
            micActive: cur.micActive,
            micStreaming: cur.micStreaming,
            micMuted: cur.micMuted,
            isAssistantSpeaking: player.isSpeaking,
          });
          // Never spam silence notices into Live Transcript; update quiet inline banner only
          if (guardRes.changed) {
            agentStore.setState({ audioLevel: next, micWarning: guardRes.warningText });
          } else {
            agentStore.setState({ audioLevel: next });
          }
        }
      },
      {
        onPcmChunk: (pcm16Chunk) => {
          // Send ~100ms 16kHz mono Int16 LE PCM batches only while mic is live
          // and allowed by the half-duplex echo gate (unless barge-in is enabled)
          if (!micActiveRef.current || pcm16Chunk.length === 0) {
            return;
          }
          if (
            !shouldForwardMicChunk({
              allowBargeIn: allowBargeInRef.current,
              isAssistantSpeaking: player.isSpeaking,
              lastSpeakingEndedAtMs: lastSpeakingEndedAtMsRef.current,
              nowMs: Date.now(),
              tailGraceMs: 500,
            })
          ) {
            return;
          }
          const sent = ws.sendAudioPcm(pcm16Chunk);
          const cur = agentStore.getState();
          if (cur.micStreaming !== sent) {
            agentStore.setState({ micStreaming: sent });
          }
        },
        onTrackMuteChange: (muted) => {
          if (muted) {
            smoothedRmsRef.current = 0;
            silenceGuardRef.current.reset(Date.now());
          }
          agentStore.setState({
            micMuted: muted,
            ...(muted
              ? {
                  micStreaming: false,
                  audioLevel: 0,
                  micWarning:
                    "Microphone track is muted by your OS or headset. Unmute it to resume voice capture.",
                }
              : { micWarning: null }),
          });
        },
        onTrackEnded: (reason) => {
          micActiveRef.current = false;
          smoothedRmsRef.current = 0;
          silenceGuardRef.current.reset(0);
          spotter.stop();
          ws.sendStopListening();
          agentStore.setState({
            micActive: false,
            micStreaming: false,
            micMuted: false,
            micWarning: null,
            vadSpeaking: false,
            audioLevel: 0,
            mode: "IDLE",
            error: reason,
            lastAction: "Mic disconnected",
          });
          agentStore.appendTranscript({
            speaker: "system",
            text: reason,
            timestampMs: Date.now(),
          });
        },
      }
    );
    micRef.current = mic;

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        ws.sendStop("hotkey_escape");
      }
    };
    window.addEventListener("keydown", onKeyDown);

    return () => {
      window.removeEventListener("keydown", onKeyDown);
      micActiveRef.current = false;
      spotter.stop();
      void mic.stop();
      ws.disconnect();
      void player.dispose();
    };
  }, []);

  const toggleMic = async () => {
    if (!micRef.current || !wsRef.current || !spotterRef.current) return;

    if (micActiveRef.current) {
      micActiveRef.current = false;
      smoothedRmsRef.current = 0;
      silenceGuardRef.current.reset(0);
      spotterRef.current.stop();
      await micRef.current.stop();
      wsRef.current.sendStopListening();
      agentStore.setState({
        micActive: false,
        micStreaming: false,
        micMuted: false,
        micWarning: null,
        vadSpeaking: false,
        audioLevel: 0,
        mode: "IDLE",
      });
      return;
    }

    try {
      // Unlock output AudioContext inside the click gesture so assistant audio replies play cleanly
      void playerRef.current?.resume();
      await micRef.current.start();
      micActiveRef.current = true;
      smoothedRmsRef.current = 0;
      silenceGuardRef.current.reset(Date.now());
      spotterRef.current.start();
      wsRef.current.connect();
      wsRef.current.sendStartListening();
      agentStore.setState({
        micActive: true,
        micStreaming: false,
        micMuted: micRef.current.isTrackMuted,
        micWarning: micRef.current.isTrackMuted
          ? "Microphone track is muted by your OS or headset. Unmute it to resume voice capture."
          : null,
        error: null,
        mode: "LISTENING",
        lastAction: "Listening...",
      });
    } catch (err) {
      micActiveRef.current = false;
      smoothedRmsRef.current = 0;
      silenceGuardRef.current.reset(0);
      const message = err instanceof Error ? err.message : "Microphone access denied";
      agentStore.setState({
        micActive: false,
        micStreaming: false,
        micMuted: false,
        micWarning: null,
        vadSpeaking: false,
        audioLevel: 0,
        mode: "IDLE",
        error: message,
        lastAction: "Mic unavailable",
      });
      agentStore.appendTranscript({
        speaker: "system",
        text: message,
        timestampMs: Date.now(),
      });
    }
  };

  const handleToggleAllowBargeIn = (next: boolean) => {
    allowBargeInRef.current = next;
    setAllowBargeIn(next);
  };

  const handleStop = () => {
    wsRef.current?.sendStop("hud_button");
  };

  // Standalone backup guard against accidental in-place reload/navigation of the active dashboard tab
  useEffect(() => {
    if (!state.connected && !state.micActive) return;
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => {
      window.removeEventListener("beforeunload", onBeforeUnload);
    };
  }, [state.connected, state.micActive]);

  const handleSendCommand = (text: string) => {
    // Unlock persistent output AudioContext inside the Run click gesture too
    void playerRef.current?.resume();
    silenceGuardRef.current.noteUserActivity(Date.now());
    wsRef.current?.sendTextCommand(text);
  };

  const handlePermissionRespond = (
    requestId: string,
    approved: boolean,
    allowForSession = false
  ) => {
    wsRef.current?.sendPermissionResponse(requestId, approved, allowForSession);
  };

  const handleUpdateGuardrails = (rules: GuardrailRule[]) => {
    agentStore.setState({ guardrailRules: rules });
    wsRef.current?.sendGuardrailsUpdate(rules);
  };

  const handleSaveApiKey = (apiKey: string) => {
    wsRef.current?.sendSetApiKey(apiKey);
  };

  const handlePairRemoteLaptop = (pairCode: string) => {
    wsRef.current?.sendPairSession(pairCode);
  };

  const bridgeOnline =
    state.telemetry.osBridge === "connected" ||
    state.telemetry.osBridge === "ready" ||
    state.telemetry.osBridge === "local_connected" ||
    state.localBridgeStatus === "connected";

  const requestBootstrapSession = useCallback(
    async (forceRefresh = false): Promise<BootstrapSessionData | null> => {
      const current = bootstrapRef.current ?? moduleBootstrapSession;
      if (!forceRefresh && current && current.expiresAtMs - Date.now() > 15_000) {
        bootstrapRef.current = current;
        setBootstrapSession(current);
        if (agentStore.getState().pairCode !== current.pairCode) {
          wsRef.current?.sendPairSession(current.pairCode);
        }
        return current;
      }
      if (!forceRefresh && (bootstrapInFlightRef.current || moduleBootstrapPromise)) {
        const pending = bootstrapInFlightRef.current ?? moduleBootstrapPromise;
        const resolved = await pending;
        if (resolved) {
          bootstrapRef.current = resolved;
          setBootstrapSession(resolved);
          if (agentStore.getState().pairCode !== resolved.pairCode) {
            wsRef.current?.sendPairSession(resolved.pairCode);
          }
        }
        return resolved;
      }

      const apiBase = resolveApiBaseUrl(WS_URL);
      const task = (async (): Promise<BootstrapSessionData | null> => {
        setLoadingBootstrap(true);
        setBootstrapError(null);
        try {
          const resp = await fetch(`${apiBase}/api/bootstrap-session`, {
            method: "POST",
            headers: { Accept: "application/json" },
          });
          if (!resp.ok) {
            throw new Error(`Bootstrap request failed (${resp.status})`);
          }
          const raw = (await resp.json()) as {
            bootstrap_id: string;
            pair_code: string;
            expires_in_seconds: number;
            api_base_url: string;
          };
          const mapped: BootstrapSessionData = {
            bootstrapId: raw.bootstrap_id,
            pairCode: raw.pair_code,
            apiBaseUrl: raw.api_base_url || apiBase,
            expiresInSeconds: raw.expires_in_seconds || 600,
            expiresAtMs: Date.now() + (raw.expires_in_seconds || 600) * 1000,
          };
          moduleBootstrapSession = mapped;
          bootstrapRef.current = mapped;
          setBootstrapSession(mapped);
          wsRef.current?.sendPairSession(mapped.pairCode);
          return mapped;
        } catch (err) {
          setBootstrapError(
            err instanceof Error ? err.message : "Unable to reach cloud server for session setup.",
          );
          return null;
        } finally {
          setLoadingBootstrap(false);
          bootstrapInFlightRef.current = null;
          moduleBootstrapPromise = null;
        }
      })();

      bootstrapInFlightRef.current = task;
      moduleBootstrapPromise = task;
      return task;
    },
    [],
  );

  const handleEnsureBootstrap = useCallback(
    () => requestBootstrapSession(false),
    [requestBootstrapSession],
  );

  const handleGenerateFreshBootstrap = useCallback(
    () => requestBootstrapSession(true),
    [requestBootstrapSession],
  );

  useEffect(() => {
    void requestBootstrapSession(false);
  }, [requestBootstrapSession]);

  const handleStartupFinish = useCallback(() => {
    setStartupDone(true);
  }, []);

  useEffect(() => {
    if (!startupDone || autoPromptedRef.current) {
      return;
    }
    autoPromptedRef.current = true;
    setOpenToastVisible(true);
    try {
      const hidden = localStorage.getItem("voiceos_hide_connect_modal") === "true";
      if (!hidden && !bridgeOnline) {
        setConnectModalOpen(true);
      }
    } catch {
      if (!bridgeOnline) {
        setConnectModalOpen(true);
      }
    }
  }, [startupDone, bridgeOnline]);

  return (
    <div
      style={{
        minHeight: "100vh",
        background: "radial-gradient(circle at top, #131c31 0%, #090d16 70%)",
        color: "#f8fafc",
        padding: "18px 20px 32px",
      }}
    >
      {!startupDone && (
        <StartupLoader connected={state.connected} onFinish={handleStartupFinish} />
      )}

      <OpenNotificationToast
        visible={openToastVisible}
        connected={state.connected}
        bridgeOnline={bridgeOnline}
        customNotice={null}
        onDismiss={() => {
          setOpenToastVisible(false);
        }}
      />

      <main
        style={{
          maxWidth: 1220,
          margin: "0 auto",
          display: "flex",
          flexDirection: "column",
          gap: 14,
        }}
      >
        {/* Section 1: Telemetry Bar */}
        <TelemetryBar
          state={state}
          onSaveApiKey={handleSaveApiKey}
          onOpenLocalSetup={() => setConnectModalOpen(true)}
        />

        {!bridgeOnline && (
          <div
            role="status"
            style={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 10,
              padding: "10px 16px",
              borderRadius: 12,
              background: "rgba(37, 99, 235, 0.14)",
              border: "1px solid rgba(59, 130, 246, 0.35)",
              fontSize: 13,
              color: "#bfdbfe",
            }}
          >
            <span>
              Web Mode active — Install {APP_NAME} for full OS &amp; system control
            </span>
            <button
              type="button"
              onClick={() => setConnectModalOpen(true)}
              style={{
                padding: "6px 14px",
                borderRadius: 999,
                border: "none",
                background: "#2563eb",
                color: "#ffffff",
                fontWeight: 700,
                fontSize: 12,
                cursor: "pointer",
              }}
            >
              Connect This Laptop
            </button>
          </div>
        )}

        {state.blockedPopup && (
          <div
            role="alert"
            style={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 10,
              padding: "10px 16px",
              borderRadius: 12,
              background: "rgba(245, 158, 11, 0.16)",
              border: "1px solid rgba(245, 158, 11, 0.4)",
              fontSize: 13,
              color: "#fde68a",
            }}
          >
            <span>
              Browser blocked opening {state.blockedPopup.label} automatically.
            </span>
            <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
              <a
                href={state.blockedPopup.url}
                target="_blank"
                rel="noopener noreferrer"
                onClick={() => agentStore.setState({ blockedPopup: null })}
                style={{
                  padding: "6px 14px",
                  borderRadius: 999,
                  background: "#0284c7",
                  color: "#ffffff",
                  textDecoration: "none",
                  fontWeight: 700,
                  fontSize: 12,
                }}
              >
                Open {state.blockedPopup.label}
              </a>
              <button
                type="button"
                onClick={() => agentStore.setState({ blockedPopup: null })}
                style={{
                  background: "transparent",
                  border: "1px solid rgba(253, 230, 138, 0.35)",
                  color: "#fde68a",
                  borderRadius: 999,
                  padding: "5px 10px",
                  fontSize: 11.5,
                  cursor: "pointer",
                }}
              >
                Dismiss
              </button>
            </div>
          </div>
        )}

        {/* Section 2: Voice HUD Controller */}
        <VoiceHudController
          state={state}
          allowBargeIn={allowBargeIn}
          onToggleAllowBargeIn={handleToggleAllowBargeIn}
          onToggleMic={() => void toggleMic()}
          onStop={handleStop}
          onSendCommand={handleSendCommand}
        />

        {/* Section 3 & 4: Transcript + Execution Timeline + Guardrails */}
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(320px, 1fr))",
            gap: 14,
          }}
        >
          <TranscriptPanel
            transcripts={state.transcripts}
            onConnectDesktop={() => setConnectModalOpen(true)}
          />
          <TaskTimeline
            workflows={state.workflows}
            pendingPermission={state.pendingPermission}
            onPermissionRespond={handlePermissionRespond}
          />
        </div>

        <GuardrailPanel
          rules={state.guardrailRules}
          onUpdateRules={handleUpdateGuardrails}
        />

        {/* Section 5: Capabilities Deck */}
        <CapabilitiesDeck
          connected={state.connected}
          onTriggerCommand={handleSendCommand}
        />
      </main>

      <PermissionModal
        request={state.pendingPermission}
        onRespond={handlePermissionRespond}
      />

      <ConnectLaptopModal
        open={connectModalOpen}
        wsUrl={WS_URL}
        connected={state.connected}
        geminiLive={state.telemetry.geminiLive}
        bridgeOnline={bridgeOnline}
        activePairCode={state.pairCode}
        localBridgeStatus={state.localBridgeStatus}
        localBridgeError={state.localBridgeError}
        capabilities={state.telemetry.capabilities}
        bootstrapSession={bootstrapSession}
        loadingBootstrap={loadingBootstrap}
        bootstrapError={bootstrapError}
        onEnsureBootstrap={handleEnsureBootstrap}
        onGenerateFresh={handleGenerateFreshBootstrap}
        onPairRemoteLaptop={handlePairRemoteLaptop}
        onConnectLocalAgent={() => {
          void wsRef.current?.connectLocalAgent(8765);
        }}
        onClose={() => setConnectModalOpen(false)}
      />
    </div>
  );
}

export default App;
