import { describe, expect, it } from 'vitest';
import { captionTimeline, visibleWords } from '../captionTimeline';

describe('Audio-clock captions', () => {
  it('allows more time for a long word and punctuation', () => {
    const timeline = captionTimeline('Asynchronous processing, or a queue?');
    const [a, b, c, d, e] = timeline.starts;
    expect(b - a).toBeGreaterThan(d - c);
    expect(c - b).toBeGreaterThan(e - d);
    expect(visibleWords(timeline, 0, 0)).toBe(1);
    expect(visibleWords(timeline, 9600, 0)).toBe(1);
  });

  it('scales to measured PCM length while preserving the positions of pauses', () => {
    const timeline = captionTimeline('How did you test the API?');
    expect(visibleWords(timeline, 12000, 48000)).toBe(visibleWords(timeline, 24000, 96000));
    expect(visibleWords(timeline, 48000, 48000)).toBe(6);
    expect(visibleWords(captionTimeline(''), 0, 0)).toBe(0);
  });
});
