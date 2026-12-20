/**
 * Ring-buffer TTS PCM audio player with instant <2ms flush() on interrupt.
 */

export class RingBufferAudioPlayer {
  private audioCtx: AudioContext | null = null;
  private ringBuffer: Float32Array;
  private readPtr = 0;
  private writePtr = 0;
  private bufferedSamples = 0;
  private scriptNode: ScriptProcessorNode | null = null;
  private readonly sampleRate: number;

  constructor(sampleRate = 24000, bufferSeconds = 12) {
    this.sampleRate = sampleRate;
    this.ringBuffer = new Float32Array(sampleRate * bufferSeconds);
  }

  private ensureContext(): void {
    if (!this.audioCtx) {
      try {
        this.audioCtx = new AudioContext({ sampleRate: this.sampleRate });
      } catch {
        this.audioCtx = new AudioContext();
      }
      this.scriptNode = this.audioCtx.createScriptProcessor(1024, 0, 1);
      this.scriptNode.onaudioprocess = (event: AudioProcessingEvent) => {
        const out = event.outputBuffer.getChannelData(0);
        const cap = this.ringBuffer.length;
        for (let i = 0; i < out.length; i++) {
          if (this.bufferedSamples > 0) {
            const sample = this.ringBuffer[this.readPtr];
            out[i] = Math.max(-1, Math.min(1, sample));
            this.readPtr = (this.readPtr + 1) % cap;
            this.bufferedSamples--;
          } else {
            out[i] = 0;
          }
        }
      };
      this.scriptNode.connect(this.audioCtx.destination);
    }
    if (this.audioCtx.state === "suspended") {
      void this.audioCtx.resume().catch(() => {
        // Browser may require another user gesture
      });
    }
  }

  /**
   * Unlock and resume the output AudioContext inside a user gesture (e.g. Start Mic click).
   */
  async resume(): Promise<void> {
    this.ensureContext();
    if (this.audioCtx && this.audioCtx.state === "suspended") {
      try {
        await this.audioCtx.resume();
      } catch {
        // Ignore if autoplay policy still blocks
      }
    }
  }

  enqueuePcm16(pcm16: Int16Array): void {
    this.ensureContext();
    const actualRate = this.audioCtx?.sampleRate ?? this.sampleRate;
    const cap = this.ringBuffer.length;
    if (actualRate === this.sampleRate || pcm16.length === 0) {
      for (let i = 0; i < pcm16.length; i++) {
        this.ringBuffer[this.writePtr] = Math.max(-1, Math.min(1, pcm16[i] / 32768));
        this.writePtr = (this.writePtr + 1) % cap;
        if (this.bufferedSamples < cap) {
          this.bufferedSamples++;
        } else {
          this.readPtr = (this.readPtr + 1) % cap;
        }
      }
      return;
    }

    // Simple linear resampling when output AudioContext runs at a hardware sample rate (e.g. 48 kHz)
    const ratio = actualRate / this.sampleRate;
    const outLen = Math.max(1, Math.round(pcm16.length * ratio));
    for (let i = 0; i < outLen; i++) {
      const srcPos = i / ratio;
      const idx0 = Math.min(pcm16.length - 1, Math.floor(srcPos));
      const idx1 = Math.min(pcm16.length - 1, idx0 + 1);
      const frac = srcPos - idx0;
      const sample = (pcm16[idx0] * (1 - frac) + pcm16[idx1] * frac) / 32768;
      this.ringBuffer[this.writePtr] = Math.max(-1, Math.min(1, sample));
      this.writePtr = (this.writePtr + 1) % cap;
      if (this.bufferedSamples < cap) {
        this.bufferedSamples++;
      } else {
        this.readPtr = (this.readPtr + 1) % cap;
      }
    }
  }

  enqueueBase64Pcm16(base64Pcm: string): void {
    const binary = atob(base64Pcm);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    const evenLength = bytes.byteLength - (bytes.byteLength % 2);
    if (evenLength <= 0) {
      return;
    }
    const pcm16 = new Int16Array(bytes.buffer, 0, evenLength / 2);
    this.enqueuePcm16(pcm16);
  }

  /**
   * Immediately drops all queued TTS audio on STOP/interrupt in <2 ms.
   */
  flush(): number {
    const t0 = performance.now();
    this.readPtr = 0;
    this.writePtr = 0;
    this.bufferedSamples = 0;
    this.ringBuffer.fill(0);
    return performance.now() - t0;
  }

  async dispose(): Promise<void> {
    this.flush();
    if (this.scriptNode) {
      this.scriptNode.onaudioprocess = null;
      this.scriptNode.disconnect();
      this.scriptNode = null;
    }
    if (this.audioCtx) {
      await this.audioCtx.close();
      this.audioCtx = null;
    }
  }
}
