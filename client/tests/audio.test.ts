import assert from "node:assert/strict";
import test from "node:test";
import { Pcm16StreamDecoder, parsePcmSampleRate } from "../src/audio/audioPlayer.ts";
import { SilenceGuard } from "../src/audio/silenceGuard.ts";

test("SilenceGuard stays quiet at 3s, during playback + grace, and fires once at >=13s near zero", () => {
  const guard = new SilenceGuard({
    rmsThreshold: 0.0005,
    silenceDurationMs: 13_000,
    playbackGraceMs: 1_500,
  });

  // Start at t=1000
  let res = guard.update({
    nowMs: 1000,
    rms: 0,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, false);

  // At 3s and 11s: must NOT warn
  res = guard.update({
    nowMs: 4000,
    rms: 0.0001,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, false);

  res = guard.update({
    nowMs: 12000,
    rms: 0.0002,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, false);

  // Assistant speaking resets timer and suppresses warning even past 13s
  res = guard.update({
    nowMs: 14500,
    rms: 0,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: true,
  });
  assert.equal(res.showWarning, false);

  // 1s after playback ends (inside 1.5s grace): still suppressed
  res = guard.update({
    nowMs: 15500,
    rms: 0,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, false);

  // Anchor at t=15500 -> 12.9s later (28400): still quiet
  res = guard.update({
    nowMs: 28400,
    rms: 0.0001,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, false);

  // 13s after grace (28500): fires ONCE (changed=true)
  res = guard.update({
    nowMs: 28500,
    rms: 0.0001,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, true);
  assert.equal(res.changed, true);
  assert.ok(res.warningText && res.warningText.length > 0);

  // Subsequent silent frames do NOT re-trigger changed=true
  res = guard.update({
    nowMs: 35000,
    rms: 0,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, true);
  assert.equal(res.changed, false);

  // Any RMS >= 0.0005 clears warning immediately
  res = guard.update({
    nowMs: 35100,
    rms: 0.001,
    micActive: true,
    micStreaming: true,
    micMuted: false,
    isAssistantSpeaking: false,
  });
  assert.equal(res.showWarning, false);
  assert.equal(res.warningText, null);
  assert.equal(res.changed, true);
});

test("Pcm16StreamDecoder preserves odd leftover byte across chunks without corruption", () => {
  const inputSamples = [0, 1234, -1234, 32767, -32768, 512, -2048];
  const rawBytes = new Uint8Array(inputSamples.length * 2);
  const view = new DataView(rawBytes.buffer);
  for (let i = 0; i < inputSamples.length; i++) {
    view.setInt16(i * 2, inputSamples[i], true); // little-endian
  }

  // Reference single-chunk decode
  const refDecoder = new Pcm16StreamDecoder();
  const expected = refDecoder.pushBytes(rawBytes);

  // Split at an odd byte boundary (5 bytes + rest, then also 1-byte split test)
  const splitDecoder = new Pcm16StreamDecoder();
  const partA = splitDecoder.pushBytes(rawBytes.slice(0, 5));
  assert.equal(partA.length, 2);
  assert.equal(splitDecoder.hasCarryByte, true);

  const partB = splitDecoder.pushBytes(rawBytes.slice(5));
  assert.equal(partB.length, 5);
  assert.equal(splitDecoder.hasCarryByte, false);

  const merged = new Float32Array(partA.length + partB.length);
  merged.set(partA, 0);
  merged.set(partB, partA.length);

  assert.equal(merged.length, expected.length);
  for (let i = 0; i < expected.length; i++) {
    assert.equal(merged[i], expected[i], `Sample mismatch at index ${i}`);
  }
  assert.ok(expected[3] > 0.99 && expected[3] <= 1.0);
  assert.equal(expected[4], -1.0);

  // Sample rate parser
  assert.equal(parsePcmSampleRate("audio/pcm;rate=24000"), 24000);
  assert.equal(parsePcmSampleRate(16000), 16000);
  assert.equal(parsePcmSampleRate(undefined, 24000), 24000);
});
