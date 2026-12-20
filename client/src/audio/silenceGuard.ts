/**
 * Non-spamming silence guard for dead/hardware-muted microphones.
 *
 * Only raises a single quiet status banner (never a transcript message) when:
 *  1. Mic is actively listening, streaming, and unmuted.
 *  2. The assistant is NOT speaking (plus a 1.5s grace period after playback ends).
 *  3. No user speech/transcript has arrived for at least 12-15s (default 13s).
 *  4. Input RMS has remained strictly near digital zero (< 0.0005).
 */

export interface SilenceGuardOptions {
  rmsThreshold?: number;
  silenceDurationMs?: number;
  playbackGraceMs?: number;
  warningMessage?: string;
}

export interface SilenceGuardInput {
  nowMs: number;
  rms: number;
  micActive: boolean;
  micStreaming: boolean;
  micMuted: boolean;
  isAssistantSpeaking: boolean;
}

export interface SilenceGuardResult {
  showWarning: boolean;
  warningText: string | null;
  changed: boolean;
}

export const DEFAULT_SILENCE_WARNING =
  "Microphone input appears silent — check that the right mic is selected and not muted.";

export class SilenceGuard {
  private readonly rmsThreshold: number;
  private readonly silenceDurationMs: number;
  private readonly playbackGraceMs: number;
  private readonly warningMessage: string;

  private lastActivityAtMs = 0;
  private lastAssistantSpeakingAtMs = 0;
  private warningActive = false;

  constructor(options: SilenceGuardOptions = {}) {
    this.rmsThreshold = options.rmsThreshold ?? 0.0005;
    this.silenceDurationMs = options.silenceDurationMs ?? 13_000;
    this.playbackGraceMs = options.playbackGraceMs ?? 1_500;
    this.warningMessage = options.warningMessage ?? DEFAULT_SILENCE_WARNING;
  }

  get isWarningActive(): boolean {
    return this.warningActive;
  }

  reset(nowMs = 0): void {
    this.lastActivityAtMs = nowMs;
    this.lastAssistantSpeakingAtMs = 0;
    this.warningActive = false;
  }

  noteUserActivity(nowMs: number): boolean {
    this.lastActivityAtMs = nowMs;
    if (this.warningActive) {
      this.warningActive = false;
      return true;
    }
    return false;
  }

  update(input: SilenceGuardInput): SilenceGuardResult {
    const prev = this.warningActive;

    // Inactive, not streaming, or OS-muted -> reset dead-input timer & clear notice
    if (!input.micActive || !input.micStreaming || input.micMuted) {
      this.lastActivityAtMs = input.nowMs;
      this.warningActive = false;
      return {
        showWarning: false,
        warningText: null,
        changed: prev !== false,
      };
    }

    // While assistant speaks (or within 1.5s grace period after), never warn and push baseline forward
    if (input.isAssistantSpeaking) {
      this.lastAssistantSpeakingAtMs = input.nowMs;
      this.lastActivityAtMs = input.nowMs;
      this.warningActive = false;
      return {
        showWarning: false,
        warningText: null,
        changed: prev !== false,
      };
    }
    if (
      this.lastAssistantSpeakingAtMs > 0 &&
      input.nowMs - this.lastAssistantSpeakingAtMs < this.playbackGraceMs
    ) {
      this.lastActivityAtMs = input.nowMs;
      this.warningActive = false;
      return {
        showWarning: false,
        warningText: null,
        changed: prev !== false,
      };
    }

    // Initialize activity anchor lazily
    if (this.lastActivityAtMs <= 0) {
      this.lastActivityAtMs = input.nowMs;
    }

    // Any real signal above digital-zero threshold clears the notice immediately
    if (input.rms >= this.rmsThreshold) {
      this.lastActivityAtMs = input.nowMs;
      this.warningActive = false;
      return {
        showWarning: false,
        warningText: null,
        changed: prev !== false,
      };
    }

    // Only flip to active once after >= silenceDurationMs of true near-zero RMS
    if (!this.warningActive && input.nowMs - this.lastActivityAtMs >= this.silenceDurationMs) {
      this.warningActive = true;
    }

    return {
      showWarning: this.warningActive,
      warningText: this.warningActive ? this.warningMessage : null,
      changed: prev !== this.warningActive,
    };
  }
}

export interface MicGateInput {
  allowBargeIn: boolean;
  isAssistantSpeaking: boolean;
  lastSpeakingEndedAtMs: number;
  nowMs: number;
  tailGraceMs?: number;
}

/**
 * Half-duplex mic gate: when allowBargeIn is false (default for speakers),
 * suppress outbound mic PCM while the assistant speaks plus a ~500 ms tail grace period.
 */
export function shouldForwardMicChunk(input: MicGateInput): boolean {
  if (input.allowBargeIn) {
    return true;
  }
  if (input.isAssistantSpeaking) {
    return false;
  }
  const graceMs = input.tailGraceMs ?? 500;
  if (
    input.lastSpeakingEndedAtMs > 0 &&
    input.nowMs - input.lastSpeakingEndedAtMs < graceMs
  ) {
    return false;
  }
  return true;
}

const RAW_API_ERROR_RE =
  /\b(invalid_argument|400\s+invalid|401\s|403\s|429\s|500\s|503\s|traceback|exception|gemini api error|function response turn)\b|\{"|\{'/i;

export interface SpeechSynthesisGateInput {
  speaker: "user" | "assistant" | "system";
  text: string;
  liveSessionActive: boolean;
  nativeAudioActive: boolean;
  hasTurnId: boolean;
}

/**
 * Strictly enforce a single audio output path: never speak via window.speechSynthesis
 * when Gemini Live native audio is active, when a turn belongs to Live, or for raw API errors.
 */
export function shouldUseSpeechSynthesis(input: SpeechSynthesisGateInput): boolean {
  if (input.speaker !== "assistant") return false;
  if (input.liveSessionActive || input.nativeAudioActive || input.hasTurnId) return false;
  if (RAW_API_ERROR_RE.test(input.text)) return false;
  return true;
}

