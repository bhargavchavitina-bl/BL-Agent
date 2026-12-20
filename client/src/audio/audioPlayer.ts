/**
 * Gapless Web Audio PCM16 output player with:
 * - Single persistent AudioContext + GainNode
 * - Explicit little-endian Int16 decoding with 1-byte odd-byte carryover buffer
 * - 180-250 ms jitter pre-buffer + gapless AudioBufferSourceNode scheduling
 * - Tail flush on turn_complete and ~10 ms fade-out on STOP / interruption
 * - Accurate isAssistantSpeaking tracking (+250 ms tail)
 */

const DEFAULT_SAMPLE_RATE = 24000;
const PREBUFFER_MS = 220; // 180-250 ms cushion (~5,280 samples at 24 kHz)
const SCHEDULE_LEAD_S = 0.03;
const FADE_OUT_S = 0.01;
const SPEAKING_TAIL_MS = 250;

export function parsePcmSampleRate(
  mimeOrRate?: string | number | null,
  fallback = DEFAULT_SAMPLE_RATE
): number {
  if (typeof mimeOrRate === "number" && Number.isFinite(mimeOrRate)) {
    const rounded = Math.round(mimeOrRate);
    if (rounded >= 8000 && rounded <= 48000) return rounded;
  }
  if (typeof mimeOrRate === "string") {
    const match = /rate\s*=\s*(\d{4,6})/i.exec(mimeOrRate);
    if (match) {
      const parsed = Number.parseInt(match[1], 10);
      if (parsed >= 8000 && parsed <= 48000) return parsed;
    }
  }
  return fallback;
}

/**
 * Stateful little-endian signed 16-bit PCM byte-stream decoder.
 * Preserves 1 leftover byte across chunk boundaries so odd-byte splits never crackle.
 */
export class Pcm16StreamDecoder {
  private carryByte: Uint8Array | null = null;

  pushBytes(incoming: Uint8Array): Float32Array {
    if (incoming.byteLength === 0) {
      return new Float32Array(0);
    }

    let combined: Uint8Array;
    if (this.carryByte && this.carryByte.byteLength === 1) {
      combined = new Uint8Array(1 + incoming.byteLength);
      combined[0] = this.carryByte[0];
      combined.set(incoming, 1);
      this.carryByte = null;
    } else {
      combined = incoming;
    }

    const sampleCount = Math.floor(combined.byteLength / 2);
    const consumedBytes = sampleCount * 2;
    if (combined.byteLength > consumedBytes) {
      this.carryByte = new Uint8Array([combined[consumedBytes]]);
    }

    if (sampleCount === 0) {
      return new Float32Array(0);
    }

    const view = new DataView(
      combined.buffer,
      combined.byteOffset,
      consumedBytes
    );
    const out = new Float32Array(sampleCount);
    for (let i = 0; i < sampleCount; i++) {
      const sample = view.getInt16(i * 2, true); // explicit little-endian
      const normalized = sample / 32768.0;
      out[i] = normalized < -1 ? -1 : normalized > 1 ? 1 : normalized;
    }
    return out;
  }

  get hasCarryByte(): boolean {
    return this.carryByte !== null && this.carryByte.byteLength > 0;
  }

  reset(): void {
    this.carryByte = null;
  }
}

function decodeBase64ToBytes(base64: string): Uint8Array {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

export type SpeakingChangeCallback = (speaking: boolean) => void;

export class RingBufferAudioPlayer {
  private audioCtx: AudioContext | null = null;
  private gainNode: GainNode | null = null;
  private activeSources = new Set<AudioBufferSourceNode>();
  private decoder = new Pcm16StreamDecoder();
  private pendingChunks: Float32Array[] = [];
  private pendingSampleCount = 0;
  private nextPlayTime = 0;
  private sampleRate: number;
  private currentTurnId: number | null = null;
  private isPrimed = false;
  private speaking = false;
  private speakingTailTimer: number | null = null;
  private fadeResetTimer: number | null = null;
  private onSpeakingChange?: SpeakingChangeCallback;

  // Per-turn diagnostic counters (logged once on turn_complete via console.debug)
  private turnChunksPlayed = 0;
  private turnUnderruns = 0;

  constructor(sampleRate = DEFAULT_SAMPLE_RATE, onSpeakingChange?: SpeakingChangeCallback) {
    this.sampleRate = parsePcmSampleRate(sampleRate, DEFAULT_SAMPLE_RATE);
    this.onSpeakingChange = onSpeakingChange;
  }

  setOnSpeakingChange(cb?: SpeakingChangeCallback): void {
    this.onSpeakingChange = cb;
  }

  get isSpeaking(): boolean {
    return this.speaking;
  }

  private setSpeakingState(next: boolean): void {
    if (this.speakingTailTimer !== null) {
      window.clearTimeout(this.speakingTailTimer);
      this.speakingTailTimer = null;
    }
    if (next) {
      if (!this.speaking) {
        this.speaking = true;
        this.onSpeakingChange?.(true);
      }
      return;
    }
    if (this.speaking) {
      this.speakingTailTimer = window.setTimeout(() => {
        this.speakingTailTimer = null;
        if (this.activeSources.size === 0 && this.pendingSampleCount === 0) {
          this.speaking = false;
          this.onSpeakingChange?.(false);
        }
      }, SPEAKING_TAIL_MS);
    }
  }

  private ensureContext(): AudioContext | null {
    if (typeof AudioContext === "undefined") {
      return null;
    }
    if (!this.audioCtx) {
      // Single persistent output AudioContext (never recreated per chunk)
      try {
        this.audioCtx = new AudioContext({ sampleRate: this.sampleRate });
      } catch {
        this.audioCtx = new AudioContext();
      }
      this.gainNode = this.audioCtx.createGain();
      this.gainNode.gain.value = 1;
      this.gainNode.connect(this.audioCtx.destination);
    }
    if (this.audioCtx.state === "suspended") {
      void this.audioCtx.resume().catch(() => {
        // Autoplay policy may wait for next user gesture
      });
    }
    return this.audioCtx;
  }

  /**
   * Create/resume the single persistent output AudioContext inside a user gesture
   * (e.g., clicking Start Mic or Run).
   */
  async resume(): Promise<void> {
    const ctx = this.ensureContext();
    if (ctx && ctx.state === "suspended") {
      try {
        await ctx.resume();
      } catch {
        // Ignore if autoplay policy still blocks
      }
    }
  }

  private prebufferSamplesTarget(): number {
    return Math.round(this.sampleRate * (PREBUFFER_MS / 1000));
  }

  private drainPendingSamples(): Float32Array {
    if (this.pendingSampleCount === 0) {
      return new Float32Array(0);
    }
    const merged = new Float32Array(this.pendingSampleCount);
    let offset = 0;
    for (const chunk of this.pendingChunks) {
      merged.set(chunk, offset);
      offset += chunk.length;
    }
    this.pendingChunks = [];
    this.pendingSampleCount = 0;
    return merged;
  }

  private scheduleSamples(samples: Float32Array): void {
    if (samples.length === 0) {
      return;
    }
    const ctx = this.ensureContext();
    if (!ctx || !this.gainNode) {
      return;
    }

    // Detect underrun if previous scheduled audio already finished before new data arrived
    if (this.isPrimed && this.nextPlayTime > 0 && ctx.currentTime > this.nextPlayTime + 0.01) {
      this.turnUnderruns++;
    }

    // Always restore unity gain before scheduling new audio after an earlier fade-out
    if (this.fadeResetTimer !== null) {
      window.clearTimeout(this.fadeResetTimer);
      this.fadeResetTimer = null;
    }
    this.gainNode.gain.cancelScheduledValues(ctx.currentTime);
    this.gainNode.gain.setValueAtTime(1, ctx.currentTime);

    const buffer = ctx.createBuffer(1, samples.length, this.sampleRate);
    buffer.getChannelData(0).set(samples);

    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gainNode);

    const startAt = Math.max(ctx.currentTime + SCHEDULE_LEAD_S, this.nextPlayTime);
    source.start(startAt);
    this.nextPlayTime = startAt + buffer.duration;
    this.turnChunksPlayed++;
    this.activeSources.add(source);
    this.setSpeakingState(true);

    source.onended = () => {
      source.disconnect();
      this.activeSources.delete(source);
      if (this.activeSources.size === 0 && this.pendingSampleCount === 0) {
        this.isPrimed = false;
        this.setSpeakingState(false);
      }
    };
  }

  private acceptTurnId(turnId?: number | null): boolean {
    if (turnId === undefined || turnId === null) {
      return true;
    }
    if (this.currentTurnId !== null && turnId < this.currentTurnId) {
      // Drop late audio chunks belonging to an older/interrupted turn
      return false;
    }
    if (this.currentTurnId !== null && turnId > this.currentTurnId) {
      // Immediately fade out and stop previous turn sources before playing the new turn
      this.flush();
    }
    this.currentTurnId = turnId;
    return true;
  }

  get activeTurnId(): number | null {
    return this.currentTurnId;
  }

  enqueueSamples(
    samples: Float32Array,
    mimeOrRate?: string | number | null,
    turnId?: number | null
  ): void {
    if (!this.acceptTurnId(turnId)) {
      return;
    }
    const nextRate = parsePcmSampleRate(mimeOrRate, this.sampleRate);
    if (nextRate !== this.sampleRate) {
      if (this.pendingSampleCount > 0) {
        this.scheduleSamples(this.drainPendingSamples());
      }
      this.sampleRate = nextRate;
      this.isPrimed = false;
    }

    if (samples.length === 0) {
      return;
    }

    this.pendingChunks.push(samples);
    this.pendingSampleCount += samples.length;
    this.setSpeakingState(true);

    if (!this.isPrimed) {
      if (this.pendingSampleCount < this.prebufferSamplesTarget()) {
        return;
      }
      this.isPrimed = true;
    }

    this.scheduleSamples(this.drainPendingSamples());
  }

  enqueuePcm16(
    pcm16: Int16Array,
    mimeOrRate?: string | number | null,
    turnId?: number | null
  ): void {
    if (!this.acceptTurnId(turnId)) {
      return;
    }
    const bytes = new Uint8Array(pcm16.buffer, pcm16.byteOffset, pcm16.byteLength);
    const decoded = this.decoder.pushBytes(bytes);
    this.enqueueSamples(decoded, mimeOrRate, turnId);
  }

  enqueueBase64Pcm16(
    base64Pcm: string,
    mimeOrRate?: string | number | null,
    turnId?: number | null
  ): void {
    if (!this.acceptTurnId(turnId)) {
      return;
    }
    const bytes = decodeBase64ToBytes(base64Pcm);
    const decoded = this.decoder.pushBytes(bytes);
    this.enqueueSamples(decoded, mimeOrRate, turnId);
  }

  /**
   * Flush any tail samples still held in the jitter pre-buffer on turn_complete
   * and emit a single concise console.debug summary.
   */
  finishTurn(turnId?: number | null): void {
    if (
      turnId !== undefined &&
      turnId !== null &&
      this.currentTurnId !== null &&
      turnId < this.currentTurnId
    ) {
      return;
    }
    if (this.pendingSampleCount > 0) {
      this.isPrimed = true;
      this.scheduleSamples(this.drainPendingSamples());
    }
    this.decoder.reset();
    if (this.turnChunksPlayed > 0 || this.turnUnderruns > 0) {
      console.debug("[AudioPlayer] turn_complete", {
        chunksPlayed: this.turnChunksPlayed,
        underruns: this.turnUnderruns,
        sampleRate: this.sampleRate,
      });
    }
    this.turnChunksPlayed = 0;
    this.turnUnderruns = 0;
    this.isPrimed = false;
    if (this.activeSources.size === 0) {
      this.setSpeakingState(false);
    }
  }

  /**
   * Smoothly fade out (~10 ms) and stop all queued/playing audio on STOP/interrupt.
   */
  flush(): number {
    const t0 = performance.now();
    this.pendingChunks = [];
    this.pendingSampleCount = 0;
    this.decoder.reset();
    this.isPrimed = false;
    this.nextPlayTime = 0;
    this.turnChunksPlayed = 0;
    this.turnUnderruns = 0;

    const sources = Array.from(this.activeSources);
    this.activeSources.clear();

    if (this.audioCtx && this.gainNode && sources.length > 0) {
      const now = this.audioCtx.currentTime;
      this.gainNode.gain.cancelScheduledValues(now);
      this.gainNode.gain.setValueAtTime(this.gainNode.gain.value, now);
      this.gainNode.gain.linearRampToValueAtTime(0, now + FADE_OUT_S);

      for (const source of sources) {
        try {
          source.onended = null;
          source.stop(now + FADE_OUT_S + 0.002);
        } catch {
          // Source may have already stopped
        }
      }

      if (this.fadeResetTimer !== null) {
        window.clearTimeout(this.fadeResetTimer);
      }
      this.fadeResetTimer = window.setTimeout(() => {
        this.fadeResetTimer = null;
        if (this.audioCtx && this.gainNode) {
          this.gainNode.gain.cancelScheduledValues(this.audioCtx.currentTime);
          this.gainNode.gain.setValueAtTime(1, this.audioCtx.currentTime);
        }
      }, Math.round((FADE_OUT_S + 0.015) * 1000));
    } else {
      for (const source of sources) {
        try {
          source.onended = null;
          source.stop();
          source.disconnect();
        } catch {
          // Ignore already stopped
        }
      }
    }

    if (this.speakingTailTimer !== null) {
      window.clearTimeout(this.speakingTailTimer);
      this.speakingTailTimer = null;
    }
    if (this.speaking) {
      this.speaking = false;
      this.onSpeakingChange?.(false);
    }

    return performance.now() - t0;
  }

  async dispose(): Promise<void> {
    this.flush();
    if (this.fadeResetTimer !== null) {
      window.clearTimeout(this.fadeResetTimer);
      this.fadeResetTimer = null;
    }
    if (this.gainNode) {
      this.gainNode.disconnect();
      this.gainNode = null;
    }
    if (this.audioCtx) {
      try {
        await this.audioCtx.close();
      } catch {
        // Ignore already closed
      }
      this.audioCtx = null;
    }
  }
}
