// Framework-free audio controller: the single source of truth for playback
// state. Owns one HTMLAudioElement and a sorted cue/chapter model, and emits
// CustomEvents that the (UI-agnostic) views subscribe to. Extends the native
// EventTarget so the same pub/sub is reused unchanged by a future persistent
// player.

import { ENGLISH_TEXTS, type PlayerTexts } from "./texts";
import { isFallbackTranscript, isInlineTranscript } from "./types";
import type { Chapter, Cue, PlayerPayload } from "./types";

// Small seek offset so seeking "to a cue" lands strictly inside it
// (start is inclusive, end exclusive).
const CUE_SEEK_EPSILON = 0.01;

// MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED: the file is missing, unreachable or unreadable.
const SOURCE_UNUSABLE = 4;

// WebKit says "ended" when the connection breaks during playback. So many seconds
// before the end of the recording it counts as a failure.
const ENDING_SECONDS = 15;

function isFiniteNumber(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

export class AudioController extends EventTarget {
  readonly audio: HTMLAudioElement;
  readonly payload: PlayerPayload;
  readonly texts: PlayerTexts; // also read by the transcript and chapter panels
  private cues: Cue[];
  private readonly chapters: Chapter[];
  private cueIndex = -1;
  private chapterIndex = -1;
  private pendingFrame?: { cancel?: () => void };
  private destroyed = false;
  private sourceIndex = 0;
  // Whether the listener wants to hear something. Chromium sets `audio.paused`
  // when a source fails, without a "pause" event.
  private started = false;
  // The duration the media element has announced. WebKit cuts `audio.duration` down
  // without a "durationchange" event when the connection breaks.
  private announcedDuration: number | null = null;
  // Transcript loading state (revision 4): the transcript is fetched lazily on
  // first open, never inlined into the page. `transcriptUrl` is set when the
  // payload carries a `{url}`; `loaded` flips once real cues arrive via
  // setCues(); `loading` is true between requestTranscript() and setCues()/
  // transcriptFailed().
  private readonly transcriptUrl?: string;
  private loading = false;
  private loaded: boolean;
  private readonly boundListeners: Array<[string, EventListener]>;

  constructor(audio: HTMLAudioElement, payload: PlayerPayload, texts: PlayerTexts = ENGLISH_TEXTS) {
    super();
    this.audio = audio;
    this.payload = payload;
    this.texts = texts;
    // Inline `{cues}` is only ever supplied by the endpoint hydration or tests;
    // the rendered page supplies `{url}` (lazy) or `null` (no transcript).
    this.cues = isInlineTranscript(payload.transcript) ? payload.transcript.cues.slice() : [];
    this.chapters = payload.chapters.slice();
    this.transcriptUrl = isFallbackTranscript(payload.transcript) ? payload.transcript.url : undefined;
    // Cues supplied inline count as already loaded; a url-only transcript is
    // unloaded until requestTranscript() -> fetch -> setCues().
    this.loaded = isInlineTranscript(payload.transcript);

    this.boundListeners = [
      ["play", () => this.onStarted(true)],
      ["pause", () => this.onStarted(false)],
      ["timeupdate", () => this.scheduleFrame()],
      ["durationchange", () => this.onDurationChange()],
      ["seeking", () => this.dispatch("seeking", { currentTime: this.currentTime })],
      ["seeked", () => this.onSeeked()],
      ["ended", () => this.onEnded()],
      ["error", (event) => this.onError(event)],
    ];
    for (const [name, listener] of this.boundListeners) {
      this.audio.addEventListener(name, listener);
    }

    this.loadSource(0);

    // Establish initial indices from the (possibly 0) current time.
    this.refreshIndices(false);
  }

  // ---- getters --------------------------------------------------------------

  get currentTime(): number {
    return this.audio.currentTime || 0;
  }

  get duration(): number | null {
    return this.announcedDuration ?? (isFiniteNumber(this.payload.duration) ? this.payload.duration : null);
  }

  get paused(): boolean {
    return this.audio.paused;
  }

  get currentChapterIndex(): number {
    return this.chapterIndex;
  }

  get currentCueIndex(): number {
    return this.cueIndex;
  }

  getCues(): readonly Cue[] {
    return this.cues;
  }

  getChapters(): readonly Chapter[] {
    return this.chapters;
  }

  // True when the audio has a transcript at all (inline cues or a lazy url).
  get hasTranscript(): boolean {
    return this.payload.transcript != null;
  }

  // True between requestTranscript() and the resolving setCues()/transcriptFailed().
  get transcriptLoading(): boolean {
    return this.loading;
  }

  // True once real cues have been installed (inline or via a successful fetch).
  get transcriptLoaded(): boolean {
    return this.loaded;
  }

  // ---- transport ------------------------------------------------------------

  async play(): Promise<void> {
    if (this.audio.error) {
      // The media element does not recover by itself: start over with the first source.
      this.loadSource(0);
    }
    try {
      await this.audio.play();
    } catch (error) {
      // A play() interrupted by a pause()/load rejects with AbortError; that is
      // not a real failure and must be swallowed. NotSupportedError says that the
      // source is unusable: the media element reports that as "error", too, and
      // onError() knows whether another source is left. WebKit rejects first.
      if (!["AbortError", "NotSupportedError"].includes((error as DOMException)?.name)) {
        this.dispatch("error", { error });
      }
    }
  }

  pause(): void {
    this.audio.pause();
  }

  toggle(): void {
    if (this.audio.paused) {
      void this.play();
    } else {
      this.pause();
    }
  }

  seek(seconds: number): void {
    const lower = Math.max(0, seconds);
    const duration = this.duration;
    const clamped = isFiniteNumber(duration) ? Math.min(lower, duration) : lower;
    this.audio.currentTime = clamped;
    // Update model + listeners immediately so dragging the bar moves the
    // transcript/chapters without waiting for a media event.
    this.dispatch("seeking", { currentTime: clamped });
    this.refreshIndices(true);
    this.emitTimeUpdate();
    this.dispatch("seeked", { currentTime: clamped });
  }

  // The slider and the seek keys. Not "navseek": that one also marks the player
  // as the one in use, which these callers do themselves.
  seekByUser(seconds: number): void {
    this.seek(seconds);
    this.dispatch("userseek", { currentTime: this.currentTime });
  }

  seekToCue(index: number): void {
    const cue = this.cues[index];
    if (cue) {
      this.seek(cue.start + CUE_SEEK_EPSILON);
      // User-initiated navigation (a transcript-line click). Distinct from the
      // low-level seek() used by scrubbing and the initial ?t= deep-link, so
      // consumers can treat cue/chapter clicks as engagement without reacting
      // to programmatic seeks.
      this.dispatch("navseek", { currentTime: this.currentTime });
    }
  }

  seekToChapter(index: number): void {
    const chapter = this.chapters[index];
    if (chapter) {
      this.seek(chapter.start);
      this.dispatch("navseek", { currentTime: this.currentTime });
    }
  }

  // ---- lazy transcript loading ---------------------------------------------

  // Idempotent: ask the player (the sole fetcher) to load the transcript. Only
  // emits when there is a transcript url that is not already loaded or loading.
  // A no-op while loading or after a successful load.
  requestTranscript(): void {
    if (this.loaded || this.loading || !this.transcriptUrl) {
      return;
    }
    this.loading = true;
    this.dispatch("transcriptrequested", { url: this.transcriptUrl });
  }

  // Called by the player when the fetch fails: clear loading WITHOUT marking
  // loaded, so a later requestTranscript() may retry. No cues are installed.
  transcriptFailed(): void {
    if (!this.loading) {
      return;
    }
    this.loading = false;
    this.dispatch("transcripterror", {});
  }

  // Install real cues (inline endpoint hydration or a successful fetch). Marks
  // the transcript loaded, clears loading, and recomputes the current cue.
  setCues(cues: Cue[]): void {
    this.cues = cues.slice();
    this.loaded = true;
    this.loading = false;
    const previous = this.cueIndex;
    this.cueIndex = this.computeCueIndex(this.currentTime);
    this.dispatch("cueschange", { count: this.cues.length });
    if (this.cueIndex !== previous) {
      this.dispatch("cuechange", { index: this.cueIndex });
    }
  }

  // ---- lifecycle ------------------------------------------------------------

  destroy(): void {
    if (this.destroyed) {
      return;
    }
    this.destroyed = true;
    this.pendingFrame?.cancel?.();
    this.pendingFrame = undefined;
    for (const [name, listener] of this.boundListeners) {
      this.audio.removeEventListener(name, listener);
    }
    try {
      this.audio.pause();
    } catch {
      // ignore — element may already be detached
    }
    this.cues = [];
    this.cueIndex = -1;
    this.chapterIndex = -1;
  }

  // ---- internals ------------------------------------------------------------

  private scheduleFrame(): void {
    if (this.pendingFrame || this.destroyed) {
      return;
    }
    const frame: { cancel?: () => void } = {};
    this.pendingFrame = frame;
    const update = () => {
      this.pendingFrame = undefined;
      if (this.destroyed) {
        return;
      }
      this.emitTimeUpdate();
      this.refreshIndices(true);
    };
    if (typeof requestAnimationFrame === "function" && typeof cancelAnimationFrame === "function") {
      const cancel = cancelAnimationFrame.bind(globalThis);
      const handle = requestAnimationFrame(update);
      frame.cancel = () => cancel(handle);
    } else {
      const cancel = clearTimeout;
      const handle = setTimeout(update, 16);
      frame.cancel = () => cancel(handle);
    }
  }

  private emitTimeUpdate(): void {
    this.dispatch("timeupdate", { currentTime: this.currentTime, duration: this.duration });
  }

  private onStarted(started: boolean): void {
    this.started = started;
    this.dispatch(started ? "play" : "pause");
  }

  private onDurationChange(): void {
    if (isFiniteNumber(this.audio.duration)) {
      this.announcedDuration = this.audio.duration;
    }
    this.dispatch("durationchange", { duration: this.duration });
    this.refreshIndices(true);
  }

  private onSeeked(): void {
    this.refreshIndices(true);
    this.dispatch("seeked", { currentTime: this.currentTime });
  }

  private onEnded(): void {
    const length = Math.min(this.duration ?? 0, this.payload.duration ?? Infinity);
    if (this.currentTime < length - ENDING_SECONDS) {
      // Without this WebKit cannot leave the part it has and begins at 0:00 again. It asks for the
      // file at once: if the connection is still broken, onError() goes on from here.
      this.loadSource(this.sourceIndex);
      this.dispatch("error", { error: null });
      return;
    }
    // Explicit exception to the exclusive-end rule: keep the last cue/chapter
    // highlighted at the very end instead of blanking out.
    const newCue = this.cues.length ? this.cues.length - 1 : -1;
    const newChapter = this.chapters.length ? this.chapters.length - 1 : -1;
    this.applyIndices(newCue, newChapter, true);
    this.dispatch("pause");
  }

  // The sources go to the `src` attribute one after the other. With <source>
  // children the media element reports no error when none of them works, and
  // WebKit does not even go on to the second one.
  private loadSource(index: number): void {
    const source = this.payload.sources[index];
    if (!source) {
      return;
    }
    const position = this.currentTime;
    this.sourceIndex = index;
    this.audio.src = source.src;
    if (position > 0) {
      this.audio.currentTime = position;
    }
  }

  private onError(event: Event): void {
    const next = this.sourceIndex + 1;
    if (this.audio.error?.code === SOURCE_UNUSABLE && next < this.payload.sources.length) {
      // Not a failure yet, so listeners of the page on the media element must not see it.
      event.stopImmediatePropagation();
      this.loadSource(next);
      if (this.started) {
        void this.play();
      }
      return;
    }
    this.dispatch("error", { error: this.audio.error });
  }

  private refreshIndices(emit: boolean): void {
    const t = this.currentTime;
    this.applyIndices(this.computeCueIndex(t), this.computeChapterIndex(t), emit);
  }

  private applyIndices(newCue: number, newChapter: number, emit: boolean): void {
    if (newCue !== this.cueIndex) {
      this.cueIndex = newCue;
      if (emit) {
        this.dispatch("cuechange", { index: this.cueIndex });
      }
    }
    if (newChapter !== this.chapterIndex) {
      this.chapterIndex = newChapter;
      if (emit) {
        this.dispatch("chapterchange", { index: this.chapterIndex });
      }
    }
  }

  private computeCueIndex(t: number): number {
    if (this.cues.length === 0) {
      return -1;
    }
    const duration = this.duration;
    if (isFiniteNumber(duration) && t >= duration) {
      return this.cues.length - 1; // ended exception
    }
    let result = -1;
    for (let i = 0; i < this.cues.length; i++) {
      const cue = this.cues[i];
      if (cue.start <= t && t < cue.end) {
        result = i; // overlap: last matching cue wins
      }
    }
    return result;
  }

  private computeChapterIndex(t: number): number {
    if (this.chapters.length === 0) {
      return -1;
    }
    const duration = this.duration;
    if (isFiniteNumber(duration) && t >= duration) {
      return this.chapters.length - 1; // ended exception
    }
    if (t < this.chapters[0].start) {
      return -1;
    }
    let result = -1;
    for (let i = 0; i < this.chapters.length; i++) {
      if (this.chapters[i].start <= t) {
        result = i;
      } else {
        break;
      }
    }
    return result;
  }

  private dispatch(type: string, detail: Record<string, unknown> = {}): void {
    this.dispatchEvent(new CustomEvent(type, { detail }));
  }
}
