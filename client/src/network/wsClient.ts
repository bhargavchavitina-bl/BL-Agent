import { RingBufferAudioPlayer } from "../audio/audioPlayer";
import { shouldUseSpeechSynthesis } from "../audio/silenceGuard";
import { APP_NAME, DESKTOP_SEEN_KEY } from "../config/appBrand";
import { agentStore } from "../state/agentStore";
import type { CapabilitiesState, GuardrailRule, ServerEnvelope } from "../types/events";

export function encodePcm16Base64(pcm16: Int16Array): string {
  const bytes = new Uint8Array(pcm16.buffer, pcm16.byteOffset, pcm16.byteLength);
  let binary = "";
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

export function formatSiteLabelFromUrl(rawUrl: string): string {
  try {
    const host = new URL(rawUrl).hostname.replace(/^www\./, "").toLowerCase();
    if (host.includes("youtube")) return "YouTube";
    if (host.includes("mail.google")) return "Gmail";
    if (host.includes("google")) return "Google";
    if (host.includes("github")) return "GitHub";
    return host || "Site";
  } catch {
    return "Site";
  }
}

export class OrchestratorWsClient {
  private ws: WebSocket | null = null;
  private localWs: WebSocket | null = null;
  private localAgentInfo: {
    indexedApps: number;
    platform: string;
    capabilities?: CapabilitiesState | null;
  } | null = null;
  private url: string;
  private audioPlayer: RingBufferAudioPlayer;
  private seq = 0;
  private reconnectTimer: number | null = null;
  private coldStartTimer: number | null = null;
  private hasOpenedOnce = false;
  private shouldReconnect = true;
  private lastStopSentAtMs: number | null = null;
  private lastTtsAudioAtMs = 0;

  constructor(url: string, audioPlayer: RingBufferAudioPlayer) {
    this.url = url;
    this.audioPlayer = audioPlayer;
  }

  private clearColdStartTimer(): void {
    if (this.coldStartTimer !== null) {
      window.clearTimeout(this.coldStartTimer);
      this.coldStartTimer = null;
    }
  }

  connect(): void {
    this.shouldReconnect = true;
    if (
      this.ws &&
      (this.ws.readyState === WebSocket.OPEN ||
        this.ws.readyState === WebSocket.CONNECTING)
    ) {
      return;
    }

    this.clearColdStartTimer();
    this.coldStartTimer = window.setTimeout(() => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
        const msg = `Waking ${APP_NAME} server (can take ~1 min on cold start)...`;
        agentStore.setState({
          serverWakingMessage: msg,
          lastAction: msg,
        });
      }
    }, 3000);

    const ws = new WebSocket(this.url);
    this.ws = ws;

    ws.onopen = () => {
      this.hasOpenedOnce = true;
      this.clearColdStartTimer();
      agentStore.setState({ connected: true, error: null, serverWakingMessage: null });
      const storedCode = agentStore.getState().pairCode.trim();
      if (storedCode) {
        this.sendPairSession(storedCode);
      }
      if (this.localWs && this.localWs.readyState === WebSocket.OPEN && this.localAgentInfo) {
        this.sendJson({
          type: "LOCAL_BRIDGE_STATUS",
          connected: true,
          indexed_apps: this.localAgentInfo.indexedApps,
          platform: this.localAgentInfo.platform,
          capabilities: this.localAgentInfo.capabilities ?? null,
        });
      }
      if (agentStore.getState().micActive) {
        this.sendStartListening();
      }
    };

    ws.onclose = () => {
      this.clearColdStartTimer();
      const prevState = agentStore.getState();
      const waking = `Waking ${APP_NAME} server (can take ~1 min on cold start)...`;
      agentStore.setState({
        connected: false,
        serverWakingMessage: !this.hasOpenedOnce ? waking : prevState.serverWakingMessage,
        telemetry: {
          ...prevState.telemetry,
          osBridge: prevState.hasBridgeEverConnected ? "disconnected" : prevState.telemetry.osBridge,
        },
      });
      this.ws = null;
      if (this.shouldReconnect) {
        this.reconnectTimer = window.setTimeout(() => this.connect(), 1500);
      }
    };

    ws.onerror = () => {
      const waking = `Waking ${APP_NAME} server (can take ~1 min on cold start)...`;
      if (!this.hasOpenedOnce) {
        agentStore.setState({ serverWakingMessage: waking, lastAction: waking });
      } else {
        agentStore.setState({ error: `Reconnecting to ${APP_NAME} orchestrator...` });
      }
    };

    ws.onmessage = (event: MessageEvent<string>) => {
      this.handleMessage(event.data);
    };
  }

  private cancelBrowserSpeech(): void {
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        // Ignore in headless environments
      }
    }
  }

  private openExternalWithFallback(url: string, detail?: string): void {
    const label = formatSiteLabelFromUrl(url);
    let blocked = false;
    try {
      const opened = window.open(url, "_blank", "noopener,noreferrer");
      if (!opened || opened.closed || typeof opened.closed === "undefined") {
        blocked = true;
      }
    } catch {
      blocked = true;
    }
    if (blocked) {
      agentStore.setState({
        blockedPopup: { label, url },
        lastAction: `Popup blocked — click Open ${label}`,
      });
      agentStore.appendTranscript({
        speaker: "assistant",
        text: `Browser blocked opening ${label} automatically. Click below to open it:`,
        timestampMs: Date.now(),
        actionType: "open_url",
        actionLabel: `Open ${label}`,
        actionUrl: url,
      });
    } else {
      agentStore.setState({
        blockedPopup: null,
        lastAction: detail ?? `Opened ${url} in browser`,
      });
    }
  }

  private handleMessage(raw: string): void {
    let msg: ServerEnvelope;
    try {
      msg = JSON.parse(raw) as ServerEnvelope;
    } catch {
      return;
    }

    const type = msg.type.toUpperCase();

    switch (type) {
      case "STATE_CHANGE":
        if (msg.mode) {
          agentStore.setState({
            mode: msg.mode,
            lastAction: msg.detail ?? msg.mode,
          });
        }
        break;

      case "TELEMETRY":
        if (msg.telemetry) {
          const prevState = agentStore.getState();
          const prev = prevState.telemetry;
          const geminiState =
            msg.telemetry.gemini_status ?? msg.telemetry.gemini_live ?? prev.geminiLive;
          const localOpen = Boolean(this.localWs && this.localWs.readyState === WebSocket.OPEN);
          const nextBridge = localOpen ? "local_connected" : (msg.telemetry.os_bridge ?? prev.osBridge);
          const bridgeNowOnline =
            nextBridge === "connected" || nextBridge === "ready" || nextBridge === "local_connected";
          if (bridgeNowOnline) {
            try {
              localStorage.setItem(DESKTOP_SEEN_KEY, "true");
            } catch {
              // Ignore storage error
            }
          }
          agentStore.setState({
            ...(msg.telemetry.pair_code !== undefined && msg.telemetry.pair_code !== ""
              ? { pairCode: msg.telemetry.pair_code }
              : {}),
            hasBridgeEverConnected: prevState.hasBridgeEverConnected || bridgeNowOnline,
            telemetry: {
              geminiLive: geminiState,
              geminiReason:
                msg.telemetry.gemini_reason ??
                (geminiState === "connected" || geminiState === "offline_no_key"
                  ? undefined
                  : prev.geminiReason),
              indexedApps: msg.telemetry.indexed_apps ?? prev.indexedApps,
              osBridge: nextBridge,
              capabilities:
                msg.telemetry.capabilities !== undefined
                  ? msg.telemetry.capabilities
                  : prev.capabilities,
            },
          });
        }
        break;

      case "TTS_AUDIO":
        if (msg.audio_b64) {
          this.lastTtsAudioAtMs = Date.now();
          this.cancelBrowserSpeech();
          try {
            this.audioPlayer.enqueueBase64Pcm16(
              msg.audio_b64,
              msg.sample_rate,
              msg.turn_id
            );
          } catch {
            // Ignore malformed PCM frames without breaking session
          }
        }
        break;

      case "TTS_TURN_COMPLETE":
        this.audioPlayer.finishTurn(msg.turn_id);
        break;

      case "TTS_FLUSH":
        this.audioPlayer.flush();
        this.cancelBrowserSpeech();
        break;

      case "TRANSCRIPT":
        if (msg.text) {
          const speaker = msg.speaker ?? "assistant";
          agentStore.appendTranscript({
            speaker,
            text: msg.text,
            timestampMs: msg.timestamp_ms ?? Date.now(),
            turnId: msg.turn_id,
            actionType: msg.action_type,
            actionLabel: msg.action_label,
            actionUrl: msg.action_url,
          });
          const geminiState = agentStore.getState().telemetry.geminiLive;
          const liveSessionActive =
            geminiState === "connected" && agentStore.getState().micActive;
          const nativeAudioActive =
            this.audioPlayer.isSpeaking || Date.now() - this.lastTtsAudioAtMs < 2000;
          if (
            shouldUseSpeechSynthesis({
              speaker,
              text: msg.text,
              liveSessionActive,
              nativeAudioActive,
              hasTurnId: msg.turn_id !== undefined && msg.turn_id !== null,
            }) &&
            typeof window !== "undefined" &&
            "speechSynthesis" in window
          ) {
            try {
              window.speechSynthesis.cancel();
              const utter = new SpeechSynthesisUtterance(msg.text);
              utter.rate = 1.05;
              window.speechSynthesis.speak(utter);
            } catch {
              // Ignore in headless environments
            }
          }
        }
        break;

      case "WORKFLOW_START":
        if (msg.workflow_id) {
          agentStore.startWorkflow(
            msg.workflow_id,
            msg.goal ?? "Workflow",
            msg.total_steps ?? 1
          );
        }
        break;

      case "WORKFLOW_COMPLETE":
        if (msg.workflow_id) {
          agentStore.completeWorkflow(msg.workflow_id);
        }
        break;

      case "FAST_PATH_EXECUTED": {
        const toolName = msg.tool_name ?? "fast_path";
        const wfId = `fp-${Date.now()}`;
        agentStore.setState({
          lastAction: `${toolName} (${msg.latency_ms?.toFixed(1) ?? "?"} ms)`,
        });
        agentStore.startWorkflow(wfId, `Fast-path: ${toolName}`, 1);
        agentStore.upsertWorkflowStep({
          workflowId: wfId,
          stepIndex: 1,
          totalSteps: 1,
          appName: "System",
          toolName,
          layer: msg.layer ?? "API",
          verified: true,
          status: "SUCCESS",
          detail: "Executed locally in <10 ms",
          latencyMs: msg.latency_ms,
          timestampMs: Date.now(),
        });
        break;
      }

      case "TOOL_CALL": {
        const toolName = msg.tool_name ?? "tool";
        const wfId = msg.workflow_id ?? `wf-${Date.now()}`;
        const stepIndex = msg.step_index ?? 1;
        const totalSteps = msg.total_steps ?? 1;
        agentStore.setState({
          lastAction: `Step ${stepIndex}/${totalSteps}: ${toolName}`,
        });
        agentStore.upsertWorkflowStep({
          workflowId: wfId,
          stepIndex,
          totalSteps,
          appName: msg.app_name,
          toolName,
          layer: msg.layer,
          status: "RUNNING",
          detail: msg.detail ?? JSON.stringify(msg.tool_args ?? msg.args ?? {}),
          timestampMs: Date.now(),
        });
        break;
      }

      case "TOOL_RESULT": {
        const toolName = msg.tool_name ?? "tool";
        const wfId = msg.workflow_id ?? `wf-${Date.now()}`;
        const stepIndex = msg.step_index ?? 1;
        const totalSteps = msg.total_steps ?? 1;
        const r = msg.result;
        const status = r?.denied
          ? "BLOCKED"
          : r?.aborted
            ? "ABORTED"
            : r?.success === false
              ? "BLOCKED"
              : "SUCCESS";
        agentStore.setState({
          lastAction: msg.detail ?? `${toolName} (${status})`,
        });
        agentStore.upsertWorkflowStep({
          workflowId: wfId,
          stepIndex,
          totalSteps,
          appName: msg.app_name,
          toolName,
          layer: msg.layer,
          verified: msg.verified,
          status,
          detail: msg.detail ?? r?.message ?? status,
          latencyMs: msg.latency_ms,
          timestampMs: Date.now(),
        });
        break;
      }

      case "PERMISSION_REQUIRED":
        if (msg.request_id) {
          const wfId = msg.workflow_id ?? `perm-${msg.request_id}`;
          const stepIndex = msg.step_index ?? 1;
          const totalSteps = msg.total_steps ?? 1;
          const appName = msg.app_name ?? "Application";
          agentStore.setState({
            mode: "AWAITING_PERMISSION",
            pendingPermission: {
              requestId: msg.request_id,
              workflowId: wfId,
              appName,
              stepIndex,
              totalSteps,
              category: msg.category ?? "Sensitive Action",
              reason: msg.reason ?? "Approval required before executing.",
              actionPreview: msg.action_preview ?? msg.tool_name ?? "Action",
              toolName: msg.tool_name ?? "action",
              args: msg.args ?? msg.tool_args ?? {},
              actionClass: msg.action_class,
              scriptPreview: msg.script_preview,
              riskSummary: msg.risk_summary,
            },
            lastAction: `Permission required: Step ${stepIndex}/${totalSteps} in ${appName}`,
          });
          agentStore.upsertWorkflowStep({
            workflowId: wfId,
            stepIndex,
            totalSteps,
            appName,
            toolName: msg.tool_name ?? "permission_gate",
            status: "AWAITING_PERMISSION",
            detail: msg.action_preview ?? msg.reason ?? "Awaiting approval",
            timestampMs: Date.now(),
          });
        }
        break;

      case "PERMISSION_RESOLVED":
        agentStore.setState({ pendingPermission: null });
        if (msg.workflow_id && msg.tool_name) {
          agentStore.upsertWorkflowStep({
            workflowId: msg.workflow_id,
            stepIndex: msg.step_index ?? 1,
            totalSteps: msg.total_steps ?? 1,
            appName: msg.app_name,
            toolName: msg.tool_name,
            status: msg.approved ? "RUNNING" : "BLOCKED",
            detail: msg.approved ? "Approved by user" : "Denied by user",
            timestampMs: Date.now(),
          });
        }
        break;

      case "GUARDRAILS_STATE":
        if (Array.isArray(msg.rules)) {
          const normalized: GuardrailRule[] = msg.rules.map((item) =>
            typeof item === "string"
              ? { keyword: item, policy: "ALWAYS_ASK" }
              : {
                  keyword: item.keyword,
                  policy: item.policy ?? "ALWAYS_ASK",
                }
          );
          agentStore.setState({ guardrailRules: normalized });
        }
        break;

      case "CLIENT_WEB_ACTION":
        if (msg.url) {
          this.openExternalWithFallback(msg.url, msg.detail);
        }
        break;

      case "CLIENT_BRIDGE_REQUEST":
        if (msg.bridge_payload && this.localWs && this.localWs.readyState === WebSocket.OPEN) {
          this.localWs.send(JSON.stringify(msg.bridge_payload));
        }
        break;

      case "ABORTED": {
        this.audioPlayer.flush();
        const rttMs =
          this.lastStopSentAtMs !== null
            ? performance.now() - this.lastStopSentAtMs
            : msg.latency_ms ?? null;
        this.lastStopSentAtMs = null;
        agentStore.setState({
          pendingPermission: null,
          lastAction: msg.detail ?? "Aborted",
          lastStopLatencyMs: rttMs,
        });
        agentStore.markWorkflowAborted(msg.detail ?? "Aborted", msg.latency_ms);
        break;
      }

      case "ERROR": {
        const errDetail = msg.detail ?? "Orchestrator error";
        const errTel = msg.telemetry;
        const prevState = agentStore.getState();
        const isLiveError = Boolean(errTel?.gemini_live === "error" || errTel?.gemini_status === "error");
        agentStore.setState({
          error: errDetail,
          ...(isLiveError
            ? {
                telemetry: {
                  ...prevState.telemetry,
                  geminiLive: "error",
                  geminiReason: errTel?.gemini_reason ?? prevState.telemetry.geminiReason,
                },
              }
            : {}),
        });
        break;
      }

      case "PONG":
        break;
    }
  }

  sendStop(reason = "user_stop"): void {
    this.audioPlayer.flush();
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
    this.lastStopSentAtMs = performance.now();
    agentStore.setState({
      mode: "STOPPED",
      pendingPermission: null,
      lastAction: `Stopping (${reason})...`,
    });
    if (this.localWs && this.localWs.readyState === WebSocket.OPEN) {
      this.localWs.send(
        JSON.stringify({
          type: "BRIDGE_ABORT",
          reason,
        })
      );
    }
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(
        JSON.stringify({
          type: "STOP",
          reason,
          timestamp_ms: Date.now(),
        })
      );
    }
  }

  sendStartListening(): void {
    this.sendJson({ type: "START_LISTENING" });
  }

  sendStopListening(): void {
    this.audioPlayer.flush();
    this.cancelBrowserSpeech();
    this.sendJson({ type: "STOP_LISTENING" });
  }

  sendAudioPcm(pcm16: Int16Array): boolean {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN || pcm16.length === 0) {
      return false;
    }
    this.seq++;
    this.ws.send(
      JSON.stringify({
        type: "AUDIO_PCM",
        seq: this.seq,
        sample_rate: 16000,
        pcm_b64: encodePcm16Base64(pcm16),
        timestamp_ms: Date.now(),
      })
    );
    return true;
  }

  sendTranscript(text: string, isFinal: boolean): void {
    this.sendJson({
      type: isFinal ? "TRANSCRIPT_FINAL" : "TRANSCRIPT_PARTIAL",
      text,
    });
  }

  sendTextCommand(text: string): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.sendJson({
        type: "TEXT_COMMAND",
        text,
      });
      return;
    }

    // Pure client-side Web Mode fallback when backend WS is unreachable
    const low = text.trim().toLowerCase();
    let url: string | null = null;
    const ytMatch = /^(?:open|go to)\s+youtube(?:\s+(?:and\s+)?search(?:\s+for)?\s+(.+))?$/i.exec(low);
    const googleMatch = /^(?:search(?:\s+google)?(?:\s+for)?)\s+(.+)$/i.exec(low);
    if (ytMatch) {
      url = ytMatch[1]
        ? `https://www.youtube.com/results?search_query=${encodeURIComponent(ytMatch[1].trim())}`
        : "https://www.youtube.com";
    } else if (googleMatch) {
      url = `https://www.google.com/search?q=${encodeURIComponent(googleMatch[1].trim())}`;
    } else if (/^(?:open|go to)\s+g[\s-]?mail$/i.test(low)) {
      url = "https://mail.google.com";
    } else if (/^(?:open|go to)\s+google$/i.test(low)) {
      url = "https://www.google.com";
    }
    if (url) {
      this.openExternalWithFallback(url, `Opened in Web Mode: ${url}`);
    }
  }

  sendPermissionResponse(
    requestId: string,
    approved: boolean,
    allowForSession = false
  ): void {
    this.sendJson({
      type: "permission_response",
      request_id: requestId,
      approved,
      allow_for_session: allowForSession,
    });
  }

  sendGuardrailsUpdate(rules: GuardrailRule[]): void {
    this.sendJson({
      type: "guardrails_update",
      rules,
    });
  }

  sendSetApiKey(apiKey: string): void {
    this.sendJson({
      type: "set_api_key",
      api_key: apiKey,
    });
  }

  sendPairSession(rawCode: string): void {
    const cleaned = rawCode.trim().toUpperCase();
    try {
      if (typeof localStorage !== "undefined") {
        localStorage.setItem("voiceos_pair_code", cleaned);
      }
    } catch {
      // Ignore storage failures
    }
    agentStore.setState({ pairCode: cleaned });
    if (cleaned) {
      this.sendJson({
        type: "pair_session",
        pair_code: cleaned,
      });
    }
  }

  private sendJson(payload: Record<string, unknown>): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({ ...payload, timestamp_ms: Date.now() }));
    }
  }

  async connectLocalAgent(port = 8765): Promise<void> {
    if (
      this.localWs &&
      (this.localWs.readyState === WebSocket.OPEN ||
        this.localWs.readyState === WebSocket.CONNECTING)
    ) {
      return;
    }

    // Safely query only loopback-network permission so older Chrome versions never throw
    try {
      if (typeof navigator !== "undefined" && navigator.permissions?.query) {
        const perm = await navigator.permissions.query({
          name: "loopback-network" as PermissionName,
        });
        if (perm.state === "denied") {
          agentStore.setState({
            localBridgeStatus: "denied",
            localBridgeError:
              "Local access is blocked. Fix: Lock/Site settings icon -> Apps on device / Local Network -> Allow, then click Connect Local Agent.",
          });
          return;
        }
      }
    } catch {
      // Ignore browsers that do not implement 'loopback-network' permission query
    }

    agentStore.setState({
      localBridgeStatus: "connecting",
      localBridgeError: null,
    });

    const localUrl = `ws://127.0.0.1:${port}`;
    let lws: WebSocket;
    try {
      lws = new WebSocket(localUrl);
    } catch {
      agentStore.setState({
        localBridgeStatus: "error",
        localBridgeError:
          "Could not open ws://127.0.0.1:8765. Check Lock/Site settings icon -> Apps on device / Local Network -> Allow.",
      });
      return;
    }

    this.localWs = lws;
    let handshakeSeen = false;

    lws.onopen = () => {
      lws.send(JSON.stringify({ type: "BRIDGE_CLIENT_HELLO" }));
    };

    lws.onmessage = (event: MessageEvent<string>) => {
      let data: Record<string, unknown>;
      try {
        data = JSON.parse(event.data) as Record<string, unknown>;
      } catch {
        return;
      }
      const mtype = String(data.type ?? "").toUpperCase();
      if (mtype === "BRIDGE_HELLO") {
        handshakeSeen = true;
        const indexedApps = Number(data.indexed_apps ?? 0);
        const platform = String(data.platform ?? "win32");
        const capabilities = (data.capabilities as CapabilitiesState | undefined) ?? null;
        this.localAgentInfo = { indexedApps, platform, capabilities };
        try {
          localStorage.setItem(DESKTOP_SEEN_KEY, "true");
        } catch {
          // Ignore storage failures
        }
        const prev = agentStore.getState();
        agentStore.setState({
          localBridgeStatus: "connected",
          localBridgeError: null,
          hasBridgeEverConnected: true,
          lastAction: `Local Agent connected (${indexedApps} apps)`,
          telemetry: {
            ...prev.telemetry,
            osBridge: "local_connected",
            indexedApps,
            capabilities,
          },
        });
        this.sendJson({
          type: "LOCAL_BRIDGE_STATUS",
          connected: true,
          indexed_apps: indexedApps,
          platform,
          capabilities,
        });
        return;
      }
      if (mtype === "BRIDGE_STEP_RESULT" || mtype === "BRIDGE_FOREGROUND") {
        this.sendJson({
          type: "LOCAL_BRIDGE_RESPONSE",
          bridge_payload: data,
        });
      }
    };

    lws.onclose = () => {
      if (this.localWs === lws) {
        this.localWs = null;
      }
      this.localAgentInfo = null;
      const prev = agentStore.getState();
      const wasDenied = prev.localBridgeStatus === "denied";
      agentStore.setState({
        localBridgeStatus: wasDenied ? "denied" : handshakeSeen ? "idle" : "error",
        localBridgeError:
          !handshakeSeen && !wasDenied
            ? "Could not reach ws://127.0.0.1:8765. Run local_bridge.py --local in CMD, or check Lock/Site settings icon -> Apps on device / Local Network -> Allow."
            : prev.localBridgeError,
        telemetry: {
          ...prev.telemetry,
          osBridge: prev.hasBridgeEverConnected ? "disconnected" : "unpaired",
        },
      });
      this.sendJson({
        type: "LOCAL_BRIDGE_STATUS",
        connected: false,
      });
    };

    lws.onerror = () => {
      if (!handshakeSeen && agentStore.getState().localBridgeStatus !== "denied") {
        agentStore.setState({
          localBridgeStatus: "error",
          localBridgeError:
            "Local agent connection failed. Ensure local_bridge.py --local is running and Lock/Site settings icon -> Apps on device / Local Network -> Allow.",
        });
      }
    };
  }

  disconnect(): void {
    this.shouldReconnect = false;
    this.clearColdStartTimer();
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.localWs?.close();
    this.localWs = null;
    this.ws?.close();
    this.ws = null;
  }
}
