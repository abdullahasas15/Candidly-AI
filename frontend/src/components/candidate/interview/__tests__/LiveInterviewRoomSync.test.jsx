import React from 'react';
import { render, screen, act, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import LiveInterviewRoom from '../LiveInterviewRoom';

let audio;
vi.mock('../audioWorklet', () => ({
  initAudioPipeline: vi.fn(async (options) => { audio = options; return ({
    captureNode: { port: { postMessage: vi.fn() }, connect: vi.fn() },
    playbackNode: { port: { postMessage: vi.fn() }, connect: vi.fn() },
    micSource: { connect: vi.fn() },
    feedPlaybackChunk: vi.fn(),
    markSpeechDone: vi.fn(),
    flushPlayback: vi.fn(),
  }); }),
}));

class MockWebSocket {
  static instances = [];
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.send = vi.fn();
    this.close = vi.fn();
    MockWebSocket.instances.push(this);
    setTimeout(() => {
      if (this.onopen) this.onopen();
    }, 10);
  }
}
MockWebSocket.CONNECTING = 0;
MockWebSocket.OPEN = 1;
MockWebSocket.CLOSING = 2;
MockWebSocket.CLOSED = 3;

describe('LiveInterviewRoom Audio-Caption Synchronization', () => {
  beforeEach(() => {
    MockWebSocket.instances = [];
    vi.stubGlobal('WebSocket', MockWebSocket);
    localStorage.setItem('candidly-auth-token', 'mock-valid-jwt-token');
    global.fetch = vi.fn(async (url) => {
      if (typeof url === 'string' && url.includes('/ws-ticket')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ ticket: 'mock-ws-ticket-abc', session_id: 'test-session-123' }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });
    window.HTMLMediaElement.prototype.play = vi.fn().mockResolvedValue();
    window.HTMLMediaElement.prototype.pause = vi.fn();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it('holds question text reveal when QuestionDelta arrives during ack playback until question TTSStarted arrives', async () => {
    render(
      <LiveInterviewRoom
        sessionId="sess-sync-test"
        jobTitle="Software Engineer"
        candidateName="John Doe"
      />
    );

    // Fast-forward initial connection and ticket fetch
    await waitFor(() => {
      expect(MockWebSocket.instances.length).toBeGreaterThan(0);
    });

    const ws = MockWebSocket.instances[0];

    // 1. Initial greeting speech completes
    act(() => {
      ws.onmessage({
        data: JSON.stringify({ type: 'TTSStarted', speech_id: 'speech_greet_1', is_ack: false, text: 'Hello John' }),
      });
    });

    // 2. Candidate answers, bot speaks acknowledgment ("Got it.")
    act(() => {
      ws.onmessage({
        data: JSON.stringify({
          type: 'TTSStarted',
          speech_id: 'speech_ack_1',
          is_ack: true,
          text: 'Got it.',
        }),
      });
    });

    // 3. Conductor streams QuestionDelta tokens for the next question while ack is still playing
    act(() => {
      ws.onmessage({
        data: JSON.stringify({
          type: 'QuestionDelta',
          text: 'Can you explain how database indexing works under the hood?',
        }),
      });
    });

    // 4. The question text MUST NOT be immediately revealed while ack is playing
    const captionEl = screen.getByTestId('current-bot-caption');
    expect(captionEl.textContent).not.toContain('database indexing works under the hood');

    // 5. Now Deepgram question audio starts playing (is_ack: false)
    act(() => {
      ws.onmessage({
        data: JSON.stringify({
          type: 'TTSStarted',
          speech_id: 'speech_q_1',
          is_ack: false,
          text: 'Can you explain how database indexing works under the hood?',
        }),
      });
    });

    expect(captionEl.textContent).not.toContain('database indexing');
    act(() => audio.onPlaybackStarted('speech_q_1'));
    expect(captionEl.textContent).toBe('Can');
    act(() => audio.onPlaybackProgress('speech_q_1', 36000, 48000));
    expect(captionEl.textContent).toContain('database indexing');
    const caption = captionEl.textContent;
    act(() => audio.onPlaybackProgress('speech_q_1', 36000, 96000));
    act(() => audio.onPlaybackProgress('speech_greet_1', 96000, 96000));
    expect(captionEl.textContent).toBe(caption);
    act(() => audio.onPlaybackProgress('speech_q_1', 96000, 96000));
    expect(captionEl.textContent).toBe('Can you explain how database indexing works under the hood?');
  });
});
