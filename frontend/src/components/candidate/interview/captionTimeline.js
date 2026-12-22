// Estimate word onsets on the PCM clock. Aura supplies audio, without word marks.
// Long words, initialisms and punctuation take more time than short connectors.
export function captionTimeline(text) {
  const words = text.trim().split(/\s+/).filter(Boolean);
  let duration = 0;
  const starts = words.map((word) => {
    const start = duration;
    const letters = word.replace(/[^a-z0-9]/gi, '');
    const syllables = /^[A-Z]{2,4}$/.test(letters)
      ? letters.length
      : Math.max(1, (letters.match(/[aeiouy]+/gi) || []).length);
    const pause = /[.?!]$/.test(word) ? 230 : /[,;:]$/.test(word) ? 125 : 0;
    duration += 105 + 125 * syllables + pause;
    return start;
  });
  return { words, starts, duration };
}

export function visibleWords(timeline, played, total) {
  // While synthesis is in flight we have a lower bound on the duration.
  // Once TTSDone arrives, scale the word boundaries to the actual recording.
  const position = total > 0 ? timeline.duration * played / total : played / 24;
  const next = timeline.starts.findIndex((start) => start > position);
  return next < 0 ? timeline.words.length : next;
}
