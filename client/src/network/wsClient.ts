import { RingBufferAudioPlayer } from "../audio/audioPlayer";
import { agentStore } from "../state/agentStore";
import type { GuardrailRule, ServerEnvelope } from "../types/events";

export function encodePcm16Base64(pcm16: Int16Array): string {
  const bytes = new Uint8Array(pcm16.buffer, pcm16.byteOffset, pcm16.byteLength);
  let binary = "";
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

export class OrchestratorWsClient {
  private ws: WebSocket | null = null;
  private url: string;
  private audioPlayer: RingBufferAudioPlayer;
  private seq = 0;
  private reconnectTimer: number | null = null;
  private shouldReconnect = true;
  private lastStopSentAtMs: number | null = null;

  constructor(url: string, audioPlayer: RingBufferAudioPlayer) {
    this.url = url;
    this.audioPlayer = audioPlayer;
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

    const ws = new WebSocket(this.url);
    this.ws = ws;

    ws.onopen = () => {
      agentStore.setState({ connected: true, error: null });
      const storedCode = agentStore.getState().pairCode.trim();
      if (storedCode) {
        this.sendPairSession(storedCode);
      }
      if (agentStore.getState().micActive) {
        this.sendStartListening();
      }
    };

    ws.onclose = () => {
      agentStore.setState({
        connected: false,
        telemetry: {
          ...agentStore.getState().telemetry,
          osBridge: "disconnected",
        },
      });
      this.ws = null;
      if (this.shouldReconnect) {
        this.reconnectTimer = window.setTimeout(() => this.connect(), 1200);
      }
    };

    ws.onerror = () => {
      agentStore.setState({ error: "Orchestrator WebSocket error" });
    };

    ws.onmessage = (event: MessageEvent<string>) => {
      this.handleMessage(event.data);
    };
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
          const prev = agentStore.getState().telemetry;
          const geminiState =
            msg.telemetry.gemini_status ?? msg.telemetry.gemini_live ?? prev.geminiLive;
          agentStore.setState({
            ...(msg.telemetry.pair_code !== undefined && msg.telemetry.pair_code !== ""
              ? { pairCode: msg.telemetry.pair_code }
              : {}),
            telemetry: {
              geminiLive: geminiState,
              indexedApps: msg.telemetry.indexed_apps ?? prev.indexedApps,
              osBridge: msg.telemetry.os_bridge ?? prev.osBridge,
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
          this.audioPlayer.enqueueBase64Pcm16(msg.audio_b64);
        }
        break;

      case "TTS_FLUSH":
        this.audioPlayer.flush();
        if (typeof window !== "undefined" && "speechSynthesis" in window) {
          window.speechSynthesis.cancel();
        }
        break;

      case "TRANSCRIPT":
        if (msg.text) {
          const speaker = msg.speaker ?? "assistant";
          agentStore.appendTranscript({
            speaker,
            text: msg.text,
            timestampMs: msg.timestamp_ms ?? Date.now(),
          });
          if (
            speaker === "assistant" &&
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
          try {
            window.open(msg.url, "_blank", "noopener,noreferrer");
          } catch {
            // Ignore popup block in headless tests
          }
          agentStore.setState({
            lastAction: msg.detail ?? `Opened ${msg.url} in browser`,
          });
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

      case "ERROR":
        agentStore.setState({ error: msg.detail ?? "Orchestrator error" });
        break;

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
    this.sendJson({ type: "STOP_LISTENING" });
  }

  sendAudioPcm(pcm16: Int16Array): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return;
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
      window.open(url, "_blank", "noopener,noreferrer");
      agentStore.setState({ lastAction: `Opened in Web Mode: ${url}` });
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

  disconnect(): void {
    this.shouldReconnect = false;
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.ws?.close();
    this.ws = null;
  }
}
