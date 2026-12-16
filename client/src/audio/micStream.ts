/**
 * 16 kHz mono PCM microphone capture with Acoustic Echo Cancellation (AEC).
 */

export interface MicFrameHandler {
  (pcm16: Int16Array, float32_16k: Float32Array): void;
}

const TARGET_SAMPLE_RATE = 16000;
const FRAME_SAMPLES = 320; // 20 ms at 16 kHz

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

export class MicStream {
  private mediaStream: MediaStream | null = null;
  private audioCtx: AudioContext | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private workletNode: AudioWorkletNode | null = null;
  private scriptNode: ScriptProcessorNode | null = null;
  private workletUrl: string | null = null;
  private pendingSamples: number[] = [];
  private onFrame: MicFrameHandler;

  constructor(onFrame: MicFrameHandler) {
    this.onFrame = onFrame;
  }

  async start(): Promise<void> {
    if (this.mediaStream) {
      return;
    }

    this.mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: { ideal: 1 },
        sampleRate: { ideal: TARGET_SAMPLE_RATE },
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      video: false,
    });

    this.audioCtx = new AudioContext({ sampleRate: TARGET_SAMPLE_RATE });
    if (this.audioCtx.state === "suspended") {
      await this.audioCtx.resume();
    }

    this.sourceNode = this.audioCtx.createMediaStreamSource(this.mediaStream);
    const actualRate = this.audioCtx.sampleRate;

    if (typeof AudioWorkletNode !== "undefined" && this.audioCtx.audioWorklet) {
      const blob = new Blob([WORKLET_PROCESSOR_SOURCE], {
        type: "application/javascript",
      });
      this.workletUrl = URL.createObjectURL(blob);
      await this.audioCtx.audioWorklet.addModule(this.workletUrl);
      this.workletNode = new AudioWorkletNode(
        this.audioCtx,
        "pcm-capture-processor"
      );
      this.workletNode.port.onmessage = (event: MessageEvent<Float32Array>) => {
        this.handleChunk(event.data, actualRate);
      };
      this.sourceNode.connect(this.workletNode);
    } else {
      // Fallback for WebViews without AudioWorklet
      this.scriptNode = this.audioCtx.createScriptProcessor(1024, 1, 1);
      this.scriptNode.onaudioprocess = (event: AudioProcessingEvent) => {
        const channel = event.inputBuffer.getChannelData(0);
        this.handleChunk(channel, actualRate);
      };
      this.sourceNode.connect(this.scriptNode);
      this.scriptNode.connect(this.audioCtx.destination);
    }
  }

  private handleChunk(chunk: Float32Array, sourceRate: number): void {
    const downsampled = downsampleTo16k(chunk, sourceRate);
    for (let i = 0; i < downsampled.length; i++) {
      this.pendingSamples.push(downsampled[i]);
    }
    while (this.pendingSamples.length >= FRAME_SAMPLES) {
      const slice = new Float32Array(this.pendingSamples.splice(0, FRAME_SAMPLES));
      const pcm16 = floatToPcm16(slice);
      this.onFrame(pcm16, slice);
    }
  }

  async stop(): Promise<void> {
    this.pendingSamples = [];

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
    if (this.sourceNode) {
      this.sourceNode.disconnect();
      this.sourceNode = null;
    }
    if (this.workletUrl) {
      URL.revokeObjectURL(this.workletUrl);
      this.workletUrl = null;
    }
    if (this.audioCtx) {
      await this.audioCtx.close();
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
