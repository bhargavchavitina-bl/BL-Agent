/**
 * Local fast-path keyword spotter for instant <50ms "stop" / "halt" / "cancel".
 * Combines zero-round-trip interim Web Speech recognition with a pluggable
 * local acoustic frame classifier hook.
 */

export interface StopDetectionEvent {
  keyword: string;
  source: "speech_interim" | "acoustic_model" | "manual";
  detectedAtMs: number;
}

export type StopHandler = (event: StopDetectionEvent) => void;
export type AcousticStopClassifier = (frame16k: Float32Array) => string | null;

const STOP_KEYWORDS_RE = /\b(stop|halt|cancel|abort|freeze)\b/i;

interface SpeechRecognitionLike {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  onresult: ((ev: SpeechRecognitionEventLike) => void) | null;
  onerror: ((ev: { error: string }) => void) | null;
  onend: (() => void) | null;
  start(): void;
  stop(): void;
}

interface SpeechRecognitionEventLike {
  resultIndex: number;
  results: ArrayLike<{
    isFinal: boolean;
    0: { transcript: string };
  }>;
}

export function matchStopKeyword(transcript: string): string | null {
  const m = STOP_KEYWORDS_RE.exec(transcript);
  return m ? m[1].toLowerCase() : null;
}

export class StopKeywordSpotter {
  private onStop: StopHandler;
  private onInterimTranscript?: (text: string, isFinal: boolean) => void;
  private recognition: SpeechRecognitionLike | null = null;
  private acousticClassifier: AcousticStopClassifier | null = null;
  private running = false;
  private lastTriggerMs = 0;
  private readonly cooldownMs: number;

  constructor(
    onStop: StopHandler,
    options: {
      cooldownMs?: number;
      onInterimTranscript?: (text: string, isFinal: boolean) => void;
    } = {}
  ) {
    this.onStop = onStop;
    this.cooldownMs = options.cooldownMs ?? 350;
    this.onInterimTranscript = options.onInterimTranscript;
  }

  attachAcousticClassifier(classifier: AcousticStopClassifier | null): void {
    this.acousticClassifier = classifier;
  }

  /**
   * Inspects local 16kHz audio frames if a local KWS model is attached.
   */
  processAudioFrame(frame16k: Float32Array): boolean {
    if (!this.acousticClassifier) {
      return false;
    }
    const hit = this.acousticClassifier(frame16k);
    if (hit) {
      return this.emitStop(hit, "acoustic_model");
    }
    return false;
  }

  /**
   * Synchronously checks any local partial transcript for stop/halt/cancel.
   */
  checkTranscript(transcript: string): boolean {
    const keyword = matchStopKeyword(transcript);
    if (keyword) {
      return this.emitStop(keyword, "speech_interim");
    }
    return false;
  }

  private emitStop(
    keyword: string,
    source: StopDetectionEvent["source"]
  ): boolean {
    const now = performance.now();
    if (now - this.lastTriggerMs < this.cooldownMs) {
      return false;
    }
    this.lastTriggerMs = now;
    this.onStop({
      keyword,
      source,
      detectedAtMs: now,
    });
    return true;
  }

  start(): void {
    if (this.running) {
      return;
    }
    this.running = true;

    const w = window as unknown as {
      SpeechRecognition?: new () => SpeechRecognitionLike;
      webkitSpeechRecognition?: new () => SpeechRecognitionLike;
    };
    const SpeechRecCtor = w.SpeechRecognition ?? w.webkitSpeechRecognition;
    if (!SpeechRecCtor) {
      return;
    }

    const rec = new SpeechRecCtor();
    rec.continuous = true;
    rec.interimResults = true;
    rec.lang = "en-US";
    rec.onresult = (event: SpeechRecognitionEventLike) => {
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const result = event.results[i];
        const text = result[0]?.transcript ?? "";
        if (!text) continue;
        this.checkTranscript(text);
        this.onInterimTranscript?.(text, Boolean(result.isFinal));
      }
    };
    rec.onerror = () => {
      // Keep running even if browser speech recognition hits transient network/no-speech errors
    };
    rec.onend = () => {
      if (this.running) {
        try {
          rec.start();
        } catch {
          // Ignore restart race
        }
      }
    };

    try {
      rec.start();
      this.recognition = rec;
    } catch {
      this.recognition = null;
    }
  }

  stop(): void {
    this.running = false;
    if (this.recognition) {
      try {
        this.recognition.onend = null;
        this.recognition.stop();
      } catch {
        // Ignore stop errors
      }
      this.recognition = null;
    }
  }
}
