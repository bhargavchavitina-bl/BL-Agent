/**
 * Client-side Voice Activity Detection (VAD) for speech boundaries.
 * Uses adaptive energy + zero-crossing heuristics with an optional Silero ONNX hook.
 */

export interface VadDecision {
  speaking: boolean;
  probability: number;
  rms: number;
  changed: boolean;
}

export interface VadCallbacks {
  onSpeechStart?: () => void;
  onSpeechEnd?: () => void;
}

export type OnnxVadRunner = (frame16k: Float32Array) => number;

export class VadDetector {
  private noiseFloor = 0.004;
  private speaking = false;
  private speechFrames = 0;
  private silenceFrames = 0;
  private readonly minSpeechFrames: number;
  private readonly hangoverFrames: number;
  private readonly callbacks: VadCallbacks;
  private onnxRunner: OnnxVadRunner | null = null;

  constructor(
    callbacks: VadCallbacks = {},
    options: { minSpeechFrames?: number; hangoverFrames?: number } = {}
  ) {
    this.callbacks = callbacks;
    this.minSpeechFrames = options.minSpeechFrames ?? 2; // 40ms onset
    this.hangoverFrames = options.hangoverFrames ?? 18; // 360ms hangover
  }

  attachOnnxRunner(runner: OnnxVadRunner | null): void {
    this.onnxRunner = runner;
  }

  get isSpeaking(): boolean {
    return this.speaking;
  }

  processFrame(frame16k: Float32Array): VadDecision {
    let sumSq = 0;
    let zeroCrossings = 0;
    for (let i = 0; i < frame16k.length; i++) {
      const s = frame16k[i];
      sumSq += s * s;
      if (i > 0 && ((s >= 0 && frame16k[i - 1] < 0) || (s < 0 && frame16k[i - 1] >= 0))) {
        zeroCrossings++;
      }
    }
    const rms = Math.sqrt(sumSq / Math.max(1, frame16k.length));
    const zcr = zeroCrossings / Math.max(1, frame16k.length);

    let probability: number;
    if (this.onnxRunner) {
      probability = this.onnxRunner(frame16k);
    } else {
      const threshold = Math.max(0.012, this.noiseFloor * 2.8);
      const speechBand = zcr >= 0.02 && zcr <= 0.38;
      const ratio = rms / threshold;
      probability = speechBand
        ? Math.min(1, Math.max(0, (ratio - 0.5) / 1.5))
        : Math.min(0.45, Math.max(0, (ratio - 0.8) / 2.5));

      if (!this.speaking && rms < threshold) {
        this.noiseFloor = this.noiseFloor * 0.96 + rms * 0.04;
      }
    }

    const active = probability >= 0.55;
    let changed = false;

    if (active) {
      this.speechFrames++;
      this.silenceFrames = 0;
      if (!this.speaking && this.speechFrames >= this.minSpeechFrames) {
        this.speaking = true;
        changed = true;
        this.callbacks.onSpeechStart?.();
      }
    } else {
      this.speechFrames = 0;
      if (this.speaking) {
        this.silenceFrames++;
        if (this.silenceFrames >= this.hangoverFrames) {
          this.speaking = false;
          this.silenceFrames = 0;
          changed = true;
          this.callbacks.onSpeechEnd?.();
        }
      }
    }

    return { speaking: this.speaking, probability, rms, changed };
  }

  reset(): void {
    this.speaking = false;
    this.speechFrames = 0;
    this.silenceFrames = 0;
  }
}
