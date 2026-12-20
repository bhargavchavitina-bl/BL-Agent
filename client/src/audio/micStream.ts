/**
 * 16 kHz mono PCM microphone capture with Acoustic Echo Cancellation (AEC).
 */

export interface MicFrameHandler {
  (pcm16: Int16Array, float32_16k: Float32Array): void;
}

const TARGET_SAMPLE_RATE = 16000;
const FRAME_SAMPLES = 320; // 20 ms at 16 kHz for local VAD / keyword spotting
const SEND_CHUNK_SAMPLES = 1600; // 100 ms at 16 kHz (3200 bytes Int16 LE PCM) for WS streaming

const WORKLET_PROCESSOR_SOURCE = `
class PcmCaptureProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const input = inputs[0];
    if (input && input[0] && input[0].length > 0) {
      this.port.postMessage(input[0].slice(0));
    }
    return true;
  }
}
registerProcessor("pcm-capture-processor", PcmCaptureProcessor);
`;

export function downsampleTo16k(
  input: Float32Array,
  sourceSampleRate: number
): Float32Array {
  if (sourceSampleRate === TARGET_SAMPLE_RATE) {
    return input;
  }
  const ratio = sourceSampleRate / TARGET_SAMPLE_RATE;
  const outputLength = Math.max(1, Math.floor(input.length / ratio));
  const output = new Float32Array(outputLength);
  for (let i = 0; i < outputLength; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    let count = 0;
    for (let j = start; j < end; j++) {
      sum += input[j];
      count++;
    }
    output[i] = count > 0 ? sum / count : input[Math.min(start, input.length - 1)];
  }
  return output;
}

export function floatToPcm16(samples: Float32Array): Int16Array {
  const out = new Int16Array(samples.length);
  for (let i = 0; i < samples.length; i++) {
    const clamped = Math.max(-1, Math.min(1, samples[i]));
    out[i] = clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
  }
  return out;
}

export function computeRms(samples: Float32Array): number {
  if (samples.length === 0) return 0;
  let sumSq = 0;
  for (let i = 0; i < samples.length; i++) {
    const s = samples[i];
    sumSq += s * s;
  }
  return Math.sqrt(sumSq / samples.length);
}

export interface MicStreamOptions {
  onTrackEnded?: (reason: string) => void;
  onTrackMuteChange?: (muted: boolean) => void;
  onPcmChunk?: (pcm16Chunk: Int16Array, rms: number) => void;
  onDeviceChange?: () => void;
}

function formatMicError(err: unknown): Error {
  const domErr = err as { name?: string; message?: string } | null;
  const name = domErr?.name ?? "";
  if (name === "NotAllowedError" || name === "PermissionDeniedError") {
    return new Error(
      "Microphone permission denied. Allow microphone access in your browser site settings and try again."
    );
  }
  if (name === "NotFoundError" || name === "DevicesNotFoundError") {
    return new Error(
      "No microphone detected. Connect or enable an input device and try again."
    );
  }
  if (name === "NotReadableError" || name === "TrackStartError") {
    return new Error(
      "Microphone is busy or unavailable in another application. Close the other app and try again."
    );
  }
  if (name === "SecurityError") {
    return new Error(
      "Microphone requires a secure context (HTTPS or http://localhost)."
    );
  }
  if (err instanceof Error && err.message) {
    return err;
  }
  return new Error("Unable to access microphone.");
}

function isLocalhostHost(): boolean {
  if (typeof window === "undefined") return true;
  const h = window.location.hostname;
  return h === "localhost" || h === "127.0.0.1" || h === "[::1]";
}

export class MicStream {
  private mediaStream: MediaStream | null = null;
  private audioCtx: AudioContext | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private workletNode: AudioWorkletNode | null = null;
  private silentGainNode: GainNode | null = null;
  private scriptNode: ScriptProcessorNode | null = null;
  private workletUrl: string | null = null;
  private pendingSamples: number[] = [];
  private pendingSendSamples: number[] = [];
  private onFrame: MicFrameHandler;
  private onTrackEnded?: (reason: string) => void;
  private onTrackMuteChange?: (muted: boolean) => void;
  private onPcmChunk?: (pcm16Chunk: Int16Array, rms: number) => void;
  private onDeviceChange?: () => void;
  private activeTrack: MediaStreamTrack | null = null;
  private handleTrackEndedBound = () => {
    void this.stop();
    this.onTrackEnded?.("Microphone disconnected or permission revoked.");
  };
  private handleTrackMuteBound = () => {
    this.onTrackMuteChange?.(true);
  };
  private handleTrackUnmuteBound = () => {
    this.onTrackMuteChange?.(false);
  };
  private handleDeviceChangeBound = () => {
    if (this.activeTrack && this.activeTrack.readyState !== "live") {
      this.handleTrackEndedBound();
      return;
    }
    this.onDeviceChange?.();
  };

  constructor(onFrame: MicFrameHandler, options?: MicStreamOptions) {
    this.onFrame = onFrame;
    this.onTrackEnded = options?.onTrackEnded;
    this.onTrackMuteChange = options?.onTrackMuteChange;
    this.onPcmChunk = options?.onPcmChunk;
    this.onDeviceChange = options?.onDeviceChange;
  }

  get isActive(): boolean {
    return Boolean(
      this.mediaStream &&
        this.activeTrack &&
        this.activeTrack.readyState === "live" &&
        !this.activeTrack.muted &&
        this.audioCtx &&
        this.audioCtx.state === "running"
    );
  }

  get isTrackMuted(): boolean {
    return Boolean(this.activeTrack?.muted);
  }

  private createAudioContext(): AudioContext {
    try {
      return new AudioContext({ sampleRate: TARGET_SAMPLE_RATE });
    } catch {
      return new AudioContext();
    }
  }

  async start(): Promise<void> {
    if (this.mediaStream) {
      if (this.audioCtx && this.audioCtx.state === "suspended") {
        await this.audioCtx.resume();
      }
      return;
    }

    if (typeof window !== "undefined" && !window.isSecureContext && !isLocalhostHost()) {
      throw new Error(
        "Microphone capture requires HTTPS or localhost. Open this app over HTTPS or http://localhost."
      );
    }

    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices ||
      typeof navigator.mediaDevices.getUserMedia !== "function"
    ) {
      throw new Error(
        "Browser microphone API is unavailable. Use a modern Chrome/Edge/Firefox browser over HTTPS or localhost."
      );
    }

    // Create and resume AudioContext inside the user click gesture before awaiting mic prompt
    const ctx = this.createAudioContext();
    this.audioCtx = ctx;
    if (ctx.state === "suspended") {
      try {
        await ctx.resume();
      } catch {
        // Retry resume after getUserMedia resolves
      }
    }

    try {
      this.mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        },
        video: false,
      });
    } catch (err) {
      await this.stop();
      throw formatMicError(err);
    }

    try {
      const track = this.mediaStream.getAudioTracks()[0] ?? null;
      this.activeTrack = track;
      if (!track || track.readyState !== "live") {
        throw new Error("Microphone track failed to start. Check your input device and try again.");
      }
      track.addEventListener("ended", this.handleTrackEndedBound);
      track.addEventListener("mute", this.handleTrackMuteBound);
      track.addEventListener("unmute", this.handleTrackUnmuteBound);
      if (navigator.mediaDevices?.addEventListener) {
        navigator.mediaDevices.addEventListener("devicechange", this.handleDeviceChangeBound);
      }
      this.onTrackMuteChange?.(Boolean(track.muted));

      if (ctx.state === "suspended") {
        await ctx.resume();
      }

      this.sourceNode = ctx.createMediaStreamSource(this.mediaStream);
      const actualRate = ctx.sampleRate;

      let workletReady = false;
      if (typeof AudioWorkletNode !== "undefined" && ctx.audioWorklet) {
        try {
          const blob = new Blob([WORKLET_PROCESSOR_SOURCE], {
            type: "application/javascript",
          });
          this.workletUrl = URL.createObjectURL(blob);
          await ctx.audioWorklet.addModule(this.workletUrl);
          this.workletNode = new AudioWorkletNode(ctx, "pcm-capture-processor");
          this.workletNode.port.onmessage = (event: MessageEvent<Float32Array>) => {
            this.handleChunk(event.data, actualRate);
          };
          // Connect through zero-gain node so Chromium always pumps frames without feedback
          this.silentGainNode = ctx.createGain();
          this.silentGainNode.gain.value = 0;
          this.sourceNode.connect(this.workletNode);
          this.workletNode.connect(this.silentGainNode);
          this.silentGainNode.connect(ctx.destination);
          workletReady = true;
        } catch {
          workletReady = false;
          if (this.workletNode) {
            this.workletNode.port.onmessage = null;
            this.workletNode.disconnect();
            this.workletNode = null;
          }
          if (this.silentGainNode) {
            this.silentGainNode.disconnect();
            this.silentGainNode = null;
          }
          if (this.workletUrl) {
            URL.revokeObjectURL(this.workletUrl);
            this.workletUrl = null;
          }
        }
      }

      if (!workletReady) {
        // Fallback for WebViews / strict CSP environments without AudioWorklet
        this.scriptNode = ctx.createScriptProcessor(1024, 1, 1);
        this.silentGainNode = ctx.createGain();
        this.silentGainNode.gain.value = 0;
        this.scriptNode.onaudioprocess = (event: AudioProcessingEvent) => {
          const channel = event.inputBuffer.getChannelData(0);
          this.handleChunk(channel, actualRate);
        };
        this.sourceNode.connect(this.scriptNode);
        this.scriptNode.connect(this.silentGainNode);
        this.silentGainNode.connect(ctx.destination);
      }
    } catch (err) {
      await this.stop();
      throw formatMicError(err);
    }
  }

  private handleChunk(chunk: Float32Array, sourceRate: number): void {
    const downsampled = downsampleTo16k(chunk, sourceRate);
    for (let i = 0; i < downsampled.length; i++) {
      this.pendingSamples.push(downsampled[i]);
      if (this.onPcmChunk) {
        this.pendingSendSamples.push(downsampled[i]);
      }
    }
    while (this.pendingSamples.length >= FRAME_SAMPLES) {
      const slice = new Float32Array(this.pendingSamples.splice(0, FRAME_SAMPLES));
      const pcm16 = floatToPcm16(slice);
      this.onFrame(pcm16, slice);
    }
    if (this.onPcmChunk) {
      while (this.pendingSendSamples.length >= SEND_CHUNK_SAMPLES) {
        const sendSlice = new Float32Array(
          this.pendingSendSamples.splice(0, SEND_CHUNK_SAMPLES)
        );
        const pcm16Chunk = floatToPcm16(sendSlice);
        this.onPcmChunk(pcm16Chunk, computeRms(sendSlice));
      }
    }
  }

  async stop(): Promise<void> {
    if (this.onPcmChunk && this.pendingSendSamples.length >= FRAME_SAMPLES) {
      const tail = new Float32Array(this.pendingSendSamples);
      this.onPcmChunk(floatToPcm16(tail), computeRms(tail));
    }
    this.pendingSamples = [];
    this.pendingSendSamples = [];

    if (typeof navigator !== "undefined" && navigator.mediaDevices?.removeEventListener) {
      navigator.mediaDevices.removeEventListener("devicechange", this.handleDeviceChangeBound);
    }
    if (this.activeTrack) {
      this.activeTrack.removeEventListener("ended", this.handleTrackEndedBound);
      this.activeTrack.removeEventListener("mute", this.handleTrackMuteBound);
      this.activeTrack.removeEventListener("unmute", this.handleTrackUnmuteBound);
      this.activeTrack = null;
    }
    if (this.workletNode) {
      this.workletNode.port.onmessage = null;
      this.workletNode.disconnect();
      this.workletNode = null;
    }
    if (this.scriptNode) {
      this.scriptNode.onaudioprocess = null;
      this.scriptNode.disconnect();
      this.scriptNode = null;
    }
    if (this.silentGainNode) {
      this.silentGainNode.disconnect();
      this.silentGainNode = null;
    }
    if (this.sourceNode) {
      this.sourceNode.disconnect();
      this.sourceNode = null;
    }
    if (this.workletUrl) {
      URL.revokeObjectURL(this.workletUrl);
      this.workletUrl = null;
    }
    if (this.audioCtx) {
      try {
        await this.audioCtx.close();
      } catch {
        // Ignore already-closed context
      }
      this.audioCtx = null;
    }
    if (this.mediaStream) {
      for (const track of this.mediaStream.getTracks()) {
        track.stop();
      }
      this.mediaStream = null;
    }
  }
}
