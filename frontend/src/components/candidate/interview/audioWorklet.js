/**
 * AudioWorklet Setup for Interview V2
 * Pure Web Audio Worklets for low-latency mic streaming (16kHz PCM16)
 * and Aura-2 TTS playback (24kHz PCM16) with ring-buffering.
 */

export const CAPTURE_WORKLET_CODE = `
class CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buffer = new Int16Array(480);
    this.bufferIdx = 0;
    this.resamplePhase = 0;
    this.inputSum = 0;
    this.inputCount = 0;
    this.sampleCount = 0;
    this.energySum = 0;
  }
  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0]) return true;
    const channel = input[0];

    // Carry fractional samples across the browser's render blocks.
    let outLength = 0;
    for (let i = 0; i < channel.length; i++) {
      this.inputSum += channel[i];
      this.inputCount++;
      this.resamplePhase += 16000;
      if (this.resamplePhase < sampleRate) continue;
      this.resamplePhase -= sampleRate;
      outLength++;
      const s = Math.max(-1, Math.min(1, this.inputSum / this.inputCount));
      this.inputSum = 0;
      this.inputCount = 0;
      const val = s < 0 ? s * 0x8000 : s * 0x7FFF;
      this.energySum += Math.abs(s);
      this.buffer[this.bufferIdx++] = val;

      if (this.bufferIdx >= 480) { // 30ms @ 16kHz = 480 samples = 960 bytes
        const chunk = this.buffer.slice(0, 480);
        this.port.postMessage({ type: 'pcm_chunk', buffer: chunk.buffer }, [chunk.buffer]);
        this.bufferIdx = 0;
      }
    }

    this.sampleCount += outLength;
    if (this.sampleCount >= 800) { // ~50ms interval for level telemetry
      const avg = this.energySum / this.sampleCount;
      this.port.postMessage({ type: 'mic_level', level: Math.min(1, avg * 4.5) });
      this.sampleCount = 0;
      this.energySum = 0;
    }

    return true;
  }
}
registerProcessor('capture-processor', CaptureProcessor);
`;

export const PLAYBACK_WORKLET_CODE = `
class PlaybackProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    // 30 seconds circular buffer at 24kHz
    this.ring = new Float32Array(24000 * 30);
    this.writeIdx = 0;
    this.readIdx = 0;
    this.hasStarted = false;
    this.isTtsDone = false;
    this.currentSpeechId = null;
    this.sampleRatio = 24000 / sampleRate; // Aura-2 is 24kHz
    this.prebufferSamples = 2880; // 120ms at 24kHz
    this.resamplePos = 0;
    this.levelEmitCounter = 0;
    this.speechStart = 0;
    this.needsRefill = false;

    this.port.onmessage = (e) => {
      const { type, speechId, pcm16 } = e.data;
      if (type === 'chunk' && pcm16) {
        if (speechId && speechId !== this.currentSpeechId) {
          this.currentSpeechId = speechId;
          this.hasStarted = false;
          this.isTtsDone = false;
          this.readIdx = this.writeIdx;
          this.speechStart = this.readIdx;
          this.needsRefill = false;
          this.resamplePos = 0;
        }
        const arr = new Int16Array(pcm16);
        for (let i = 0; i < arr.length; i++) {
          this.ring[this.writeIdx % this.ring.length] = arr[i] / 32768.0;
          this.writeIdx++;
        }
      } else if (type === 'start_speech') {
        if (speechId) {
          if (speechId !== this.currentSpeechId) {
            this.readIdx = this.writeIdx;
          }
          this.currentSpeechId = speechId;
        }
        this.hasStarted = false;
        this.isTtsDone = false;
      } else if (type === 'tts_done') {
        if (speechId && speechId !== this.currentSpeechId) return;
        this.isTtsDone = true;
        if (this.writeIdx - this.readIdx <= 0) {
          this.hasStarted = false;
          this.isTtsDone = false;
          this.port.postMessage({ type: 'playback_drained', speechId: this.currentSpeechId });
        }
      } else if (type === 'flush') {
        this.readIdx = this.writeIdx;
        this.hasStarted = false;
        this.isTtsDone = false;
        this.resamplePos = 0;
      }
    };
  }

  process(inputs, outputs) {
    const out = outputs[0][0];
    const buffered = this.writeIdx - this.readIdx;

    // Pre-buffer threshold: 120ms at 24kHz is 2880 samples, or start immediately if tts_done
    if (!this.hasStarted && (buffered >= this.prebufferSamples || (this.isTtsDone && buffered > 0))) {
      this.hasStarted = true;
      this.port.postMessage({ type: 'playback_started', speechId: this.currentSpeechId });
    }

    if (this.hasStarted && !buffered && !this.isTtsDone) this.needsRefill = true;
    if (this.needsRefill && (buffered >= this.prebufferSamples || this.isTtsDone)) this.needsRefill = false;
    if (this.hasStarted && buffered > 0 && !this.needsRefill) {
      let sumSq = 0;
      for (let i = 0; i < out.length; i++) {
        if (this.readIdx < this.writeIdx) {
          const sample = this.ring[this.readIdx % this.ring.length];
          out[i] = sample;
          sumSq += sample * sample;

          this.resamplePos += this.sampleRatio;
          while (this.resamplePos >= 1.0) {
            this.readIdx++;
            this.resamplePos -= 1.0;
          }
        } else {
          out[i] = 0;
        }
      }

      this.levelEmitCounter++;
      if (this.levelEmitCounter % 12 === 0) {
        const rms = Math.sqrt(sumSq / out.length);
        this.port.postMessage({ type: 'bot_level', level: Math.min(1, rms * 3.5), speechId: this.currentSpeechId,
          played: this.readIdx - this.speechStart, total: this.isTtsDone ? this.writeIdx - this.speechStart : 0 });
      }

      if (this.readIdx >= this.writeIdx && this.isTtsDone) {
        this.hasStarted = false;
        this.isTtsDone = false;
        this.port.postMessage({ type: 'playback_drained', speechId: this.currentSpeechId });
      }
    } else {
      out.fill(0);
      if (this.hasStarted && this.isTtsDone && buffered <= 0) {
        this.hasStarted = false;
        this.isTtsDone = false;
        this.port.postMessage({ type: 'playback_drained', speechId: this.currentSpeechId });
      }
    }
    return true;
  }
}
registerProcessor('playback-processor', PlaybackProcessor);
`;

/**
 * Initializes and registers the AudioWorklets on an AudioContext
 */
export async function initAudioPipeline({
  audioCtx,
  micStream,
  onPcmChunk,
  onPlaybackProgress,
  onPlaybackStarted,
  onPlaybackEnded,
  onPlaybackDrained,
  onMicLevel,
  onBotLevel,
}) {
  // Track each module independently. Marking the whole context registered
  // after a failed addModule leaves retries permanently broken: the next
  // attempt skips registration and AudioWorkletNode construction fails.
  if (!audioCtx.__registeredWorklets) {
    audioCtx.__registeredWorklets = { capture: false, playback: false };
  }

  const registerModule = async (key, url) => {
    if (audioCtx.__registeredWorklets[key]) return;
    try {
      await audioCtx.audioWorklet.addModule(url);
    } catch (e) {
      // A module may already be registered after a partially successful
      // attempt. Treat that specific error as success; otherwise propagate.
      if (!String(e).includes('already registered')) {
        throw e;
      }
    }
    audioCtx.__registeredWorklets[key] = true;
  };

  if (!audioCtx.__registeredWorklets.capture || !audioCtx.__registeredWorklets.playback) {
    const captureBlob = new Blob([CAPTURE_WORKLET_CODE], { type: 'application/javascript' });
    const playbackBlob = new Blob([PLAYBACK_WORKLET_CODE], { type: 'application/javascript' });

    const captureUrl = URL.createObjectURL(captureBlob);
    const playbackUrl = URL.createObjectURL(playbackBlob);

    try {
      const results = await Promise.allSettled([
        registerModule('capture', captureUrl),
        registerModule('playback', playbackUrl),
      ]);
      const failed = results.find((result) => result.status === 'rejected');
      if (failed) throw failed.reason;
    } finally {
      URL.revokeObjectURL(captureUrl);
      URL.revokeObjectURL(playbackUrl);
    }
  }

  // Create worklet nodes
  const captureNode = new AudioWorkletNode(audioCtx, 'capture-processor');
  const playbackNode = new AudioWorkletNode(audioCtx, 'playback-processor');

  const micSource = audioCtx.createMediaStreamSource(micStream);
  micSource.connect(captureNode);
  playbackNode.connect(audioCtx.destination);

  captureNode.port.onmessage = (e) => {
    const { type, buffer, level } = e.data;
    if (type === 'pcm_chunk' && onPcmChunk) {
      onPcmChunk(buffer);
    } else if (type === 'mic_level' && onMicLevel) {
      onMicLevel(level);
    }
  };

  playbackNode.port.onmessage = (e) => {
    const { type, speechId, level } = e.data;
    if (type === 'playback_started' && onPlaybackStarted) {
      onPlaybackStarted(speechId);
    } else if (type === 'playback_drained') {
      if (onPlaybackDrained) {
        onPlaybackDrained(speechId);
      } else if (onPlaybackEnded) {
        onPlaybackEnded(speechId);
      }
    } else if (type === 'playback_ended' && onPlaybackEnded) {
      onPlaybackEnded(speechId);
    } else if (type === 'bot_level') {
      onBotLevel?.(level);
      // Rendered samples are queued ahead of the audible signal, especially on Bluetooth.
      const queued = Math.round(Math.max(0, audioCtx.outputLatency || 0) * 24000);
      onPlaybackProgress?.(speechId, Math.max(0, e.data.played - queued), e.data.total);
    }
  };

  return {
    captureNode,
    playbackNode,
    micSource,
    feedPlaybackChunk: (speechId, arrayBuffer) => {
      playbackNode.port.postMessage(
        { type: 'chunk', speechId, pcm16: arrayBuffer },
        [arrayBuffer]
      );
    },
    markSpeechDone: (speechId) => {
      playbackNode.port.postMessage({ type: 'tts_done', speechId });
    },
    flushPlayback: () => {
      playbackNode.port.postMessage({ type: 'flush' });
    },
    dispose: () => {
      try {
        if (captureNode) {
          captureNode.port.onmessage = null;
          captureNode.disconnect();
        }
        if (micSource) {
          micSource.disconnect();
        }
        if (playbackNode) {
          playbackNode.port.onmessage = null;
          playbackNode.disconnect();
        }
      } catch (err) {
        console.warn('Error disposing audio pipeline:', err);
      }
    },
  };
}
