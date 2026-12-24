// The texts of the custom player. English is built in; a page in another
// language hands its translations over as JSON in the player's `data-texts`
// attribute. The keys and the English texts are those of
// `CUSTOM_PLAYER_TEXTS` in `src/cast/player_texts.py`.

export const ENGLISH_TEXTS = {
  audioPlayer: "Audio player",
  play: "Play",
  pause: "Pause",
  seek: "Seek",
  durationUnknown: "duration unknown",
  timeOfDuration: "%(time)s of %(duration)s",
  oneHour: "1 hour",
  hours: "%(count)s hours",
  oneMinute: "1 minute",
  minutes: "%(count)s minutes",
  oneSecond: "1 second",
  seconds: "%(count)s seconds",
  loading: "Loading…",
  playing: "Playing",
  paused: "Paused",
  playbackFailed: "Playback failed. Try again.",
  audioUnavailable: "Audio unavailable.",
  shareWithTime: "Share with current time",
  share: "Share",
  startAt: "Start at",
  startTime: "Start time (minutes:seconds)",
  invalidStartTime: "Enter a valid start time.",
  shareUrl: "Share URL",
  copy: "Copy",
  copied: "Copied!",
  close: "Close",
  keyboardShortcuts: "Keyboard shortcuts",
  playPauseKeys: "Space / K",
  playPause: "play / pause",
  skip: "skip 5 seconds",
  startEndKeys: "Home / End",
  startEnd: "start / end",
  chapters: "Chapters",
  chapterCount: "%(count)s chapters",
  transcript: "Transcript",
  lineCount: "%(count)s lines",
  searchTranscript: "Search transcript",
  search: "Search…",
  previousMatch: "Previous match",
  nextMatch: "Next match",
  oneMatch: "1 match",
  matches: "%(count)s matches",
  follow: "Follow",
  keyboardLines: "Keyboard-navigable cues",
  keyboardLinesHint: "Make transcript lines keyboard-focusable with Tab",
  loadingTranscript: "Loading transcript…",
  transcriptUnavailable: "Transcript unavailable.",
  noTranscript: "No transcript available for this episode.",
};

export type PlayerTexts = typeof ENGLISH_TEXTS;

export function readTexts(element: Element): PlayerTexts {
  try {
    return Object.assign({}, ENGLISH_TEXTS, JSON.parse(element.getAttribute("data-texts") || "{}"));
  } catch {
    return ENGLISH_TEXTS;
  }
}

// Fill Python-style placeholders such as `%(count)s`.
export function fill(text: string, values: Record<string, string | number>): string {
  return text.replace(/%\((\w+)\)s/g, (placeholder, name) => String(values[name] ?? placeholder));
}
