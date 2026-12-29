// <cast-transcript for="..."> — a collapsible, django-chat-style transcript:
// a timestamp column + speaker-labelled text, current-cue highlight with
// follow-along auto-scroll, click-to-seek, and search (visible match marks +
// scroll-to-match). Never fetches; it only reads controller cues (the player
// owns all fetching). Renders cue text via textContent only (XSS-safe).

import { AudioController } from "./audio-controller";
import { formatTime } from "./format";
import { ENGLISH_TEXTS, fill } from "./texts";
import type { Cue } from "./types";
import { CastPlayerView } from "./view-base";

const FOLLOW_STORAGE_KEY = "cast-transcript-follow";
const TABBABLE_STORAGE_KEY = "cast-transcript-tabbable";

function readBool(key: string, fallback: boolean): boolean {
  try {
    const value = window.localStorage.getItem(key);
    return value === null ? fallback : value === "true";
  } catch {
    return fallback;
  }
}

function writeBool(key: string, value: boolean): void {
  try {
    window.localStorage.setItem(key, value ? "true" : "false");
  } catch {
    /* storage unavailable */
  }
}

// Keys that scroll the panel when the scroll region or a line has the focus.
const SCROLL_KEYS = new Set(["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "]);

// How long the panel must rest before follow-along may take over again. Covers
// the momentum phase of a flick, which sends scroll events but no input events.
const READER_REST_MS = 1500;

const CHEVRON =
  '<svg class="cast-panel__chevron" width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5l8 7-8 7z"/></svg>';

// Keyboard glyph for the demoted "keyboard-navigable cues" preference: an
// icon-only secondary control instead of a primary "Tab cues" toolbar button.
const KEYBOARD_ICON =
  '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10"/></svg>';

export class CastTranscriptElement extends CastPlayerView {
  private section?: HTMLElement;
  private panelBody?: HTMLElement;
  private scrollRegion?: HTMLElement;
  private list?: HTMLElement;
  private toggleButton?: HTMLButtonElement;
  private toolsEl?: HTMLElement;
  private countLabel?: HTMLElement;
  private searchInput?: HTMLInputElement;
  private searchStatus?: HTMLElement;
  private matchButtons: HTMLButtonElement[] = [];
  private followButton?: HTMLButtonElement;
  private loadingEl?: HTMLElement;
  private cueButtons: HTMLButtonElement[] = [];
  private pendingCues?: readonly Cue[];
  private cueSearchRows: { span: HTMLElement; text: string; folded: string; marked: boolean }[] = [];
  private activeIndex = -1;
  private open = false;
  private follow = true;
  private tabbable = false;
  private matchIndices: number[] = [];
  private matchCursor = -1;
  private activeMatch?: HTMLElement;
  // True while the search query is non-empty: follow-along scrolling is
  // suspended so cuechange never scrolls away from the match being read.
  private searchSuspended = false;
  // True after the reader scrolled the panel: follow-along waits, so a
  // cuechange never pulls the reader back to the line being spoken.
  private readerScrolled = false;
  private readerScrolledAt = 0;
  private texts = ENGLISH_TEXTS;

  protected onController(controller: AudioController): void {
    this.section?.remove();
    this.section = undefined;
    this.panelBody = undefined;
    this.scrollRegion = undefined;
    this.list = undefined;
    this.toggleButton = undefined;
    this.toolsEl = undefined;
    this.countLabel = undefined;
    this.searchInput = undefined;
    this.searchStatus = undefined;
    this.matchButtons = [];
    this.followButton = undefined;
    this.loadingEl = undefined;
    this.pendingCues = undefined;
    this.cueButtons = [];
    this.cueSearchRows = [];
    this.activeIndex = -1;
    this.matchIndices = [];
    this.matchCursor = -1;
    this.activeMatch = undefined;
    this.searchSuspended = false;
    this.readerScrolled = false;
    this.texts = controller.texts;

    if (!controller.hasTranscript) {
      return; // no transcript at all -> render nothing
    }
    if (controller.transcriptLoaded && controller.getCues().length === 0) {
      return; // loaded but empty (no cues, no pending url) -> render nothing
    }
    // Always start collapsed — the reader clicks to open (no persisted open
    // state), so an episode never loads with the transcript already expanded
    // and no transcript fetch happens until an explicit open.
    this.open = false;
    this.follow = readBool(FOLLOW_STORAGE_KEY, true);
    this.tabbable = readBool(TABBABLE_STORAGE_KEY, false);
    this.build();
    this.pendingCues = controller.transcriptLoaded ? controller.getCues() : undefined;
    this.listen("cueschange", () => {
      const cues = controller.getCues();
      if (this.pendingCues !== undefined) {
        this.pendingCues = cues;
      } else {
        this.renderCues(cues);
      }
    });
    this.listen("cuechange", () => this.setActive(controller.currentCueIndex));
    // A click on a line or chapter, the slider and the seek keys ask for that
    // position: go there and follow again.
    for (const type of ["navseek", "userseek"]) {
      this.listen(type, () => {
        this.resumeFollow();
        this.setActive(controller.currentCueIndex);
      });
    }
    this.listen("transcripterror", () => this.onTranscriptError());
    // Accordion: when the sibling panel (chapters) opens, collapse this one so
    // only one panel is open at a time.
    this.listen("castpanelopen", (event) => {
      const detail = (event as CustomEvent<{ kind: string }>).detail;
      if (detail && detail.kind !== "transcript" && this.open) {
        this.toggleOpen();
      }
    });
  }

  // ---- structure ------------------------------------------------------------

  private build(): void {
    const section = document.createElement("section");
    section.className = "cast-transcript cast-panel";
    section.setAttribute("aria-label", this.texts.transcript);
    if (this.open) {
      section.classList.add("is-open");
    }

    const header = document.createElement("div");
    header.className = "cast-panel__header";

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "cast-panel__toggle";
    toggle.setAttribute("aria-expanded", this.open ? "true" : "false");
    toggle.innerHTML = CHEVRON;
    const label = document.createElement("span");
    label.textContent = this.texts.transcript;
    // The line count lives inside the open panel (the tools row), not on the
    // toggle — so the collapsed pill keeps a constant width.
    toggle.append(label);
    toggle.addEventListener("click", () => this.toggleOpen());
    this.toggleButton = toggle;

    header.append(toggle);

    // The body is the flex item; a `reveal` wrapper carries the card chrome and
    // the spring reveal/collapse motion, and an inner `clip` is the
    // overflow-hidden track that the grid-rows animation expands (see the
    // `.cast-panel__reveal` rules in custom-player.css). Restructuring like this
    // keeps the collapsed panel out of the flex flow (body is display:none) so
    // it adds no row gap, while still animating open/closed height + opacity.
    const body = document.createElement("div");
    body.className = "cast-panel__body";
    const reveal = document.createElement("div");
    reveal.className = "cast-panel__reveal";
    const clip = document.createElement("div");
    clip.className = "cast-panel__clip";
    const scroll = document.createElement("div");
    scroll.className = "cast-panel__scroll";
    this.watchReaderScroll(scroll);
    const list = document.createElement("div");
    list.className = "cast-transcript__cues";
    scroll.appendChild(list);
    // Tools (search / follow / tab-cues) live at the top of the body, not in the
    // button row, so the collapsed toggle stays a compact pill.
    clip.append(this.buildTools(), scroll);
    reveal.appendChild(clip);
    body.appendChild(reveal);
    this.panelBody = body;
    this.scrollRegion = scroll;
    this.list = list;
    // A collapsed panel is only visually clipped; mark it inert so its buttons
    // are removed from the tab order and not interactive while hidden.
    this.applyInert();

    section.append(header, body);
    this.section = section;
    this.appendChild(section);
  }

  private buildTools(): HTMLElement {
    const tools = document.createElement("div");
    tools.className = "cast-panel__tools";

    const count = document.createElement("span");
    count.className = "cast-panel__count";
    this.countLabel = count;

    const search = document.createElement("input");
    search.type = "search";
    search.className = "cast-transcript__search-input";
    search.setAttribute("aria-label", this.texts.searchTranscript);
    search.placeholder = this.texts.search;
    search.addEventListener("input", () => this.runSearch(search.value));
    // Escape clears the query (deterministically across engines — the native
    // type=search behavior varies) and resumes follow; focus stays in the input.
    search.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && search.value) {
        event.preventDefault();
        event.stopPropagation();
        search.value = "";
        this.runSearch("");
      }
    });
    this.searchInput = search;

    const prev = document.createElement("button");
    prev.type = "button";
    prev.className = "cast-transcript__nav";
    prev.textContent = "‹";
    prev.setAttribute("aria-label", this.texts.previousMatch);
    prev.addEventListener("click", () => this.gotoMatch(-1));

    const next = document.createElement("button");
    next.type = "button";
    next.className = "cast-transcript__nav";
    next.textContent = "›";
    next.setAttribute("aria-label", this.texts.nextMatch);
    next.addEventListener("click", () => this.gotoMatch(1));
    this.matchButtons = [prev, next];
    this.updateMatchButtons();

    const status = document.createElement("span");
    status.className = "cast-transcript__search-status";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    this.searchStatus = status;

    const follow = document.createElement("button");
    follow.type = "button";
    follow.className = "cast-transcript__follow";
    follow.textContent = this.texts.follow;
    follow.setAttribute("aria-pressed", this.follow ? "true" : "false");
    follow.addEventListener("click", () => this.toggleFollow());
    this.followButton = follow;

    // Keyboard-navigable-cues preference, demoted to an icon-only secondary
    // control: the old "Tab cues" text read as a primary action and did not
    // explain itself. The accessible name + tooltip carry the meaning; the
    // persisted `cast-transcript-tabbable` preference is unchanged.
    const tab = document.createElement("button");
    tab.type = "button";
    tab.className = "cast-transcript__iconpref cast-transcript__tabpref";
    tab.innerHTML = KEYBOARD_ICON;
    tab.title = this.texts.keyboardLinesHint;
    tab.setAttribute("aria-label", this.texts.keyboardLines);
    tab.setAttribute("aria-pressed", this.tabbable ? "true" : "false");
    tab.addEventListener("click", () => {
      this.tabbable = !this.tabbable;
      tab.setAttribute("aria-pressed", this.tabbable ? "true" : "false");
      writeBool(TABBABLE_STORAGE_KEY, this.tabbable);
      this.applyTabbable();
    });

    tools.append(count, search, prev, next, status, follow, tab);
    this.toolsEl = tools;
    return tools;
  }

  private showLoading(): void {
    if (!this.list || this.loadingEl) {
      return;
    }
    this.list.textContent = ""; // clear any prior "unavailable" message before retrying
    // Busy semantics on the scroll region so assistive tech announces the
    // in-flight fetch; cleared when cues (or an error) land. Reserving the row
    // height keeps the toolbar/panel from shifting when cues replace it.
    this.scrollRegion?.setAttribute("aria-busy", "true");
    const loading = document.createElement("p");
    loading.className = "cast-transcript__loading";
    loading.setAttribute("role", "status");
    const spinner = document.createElement("span");
    spinner.className = "cast-transcript__spinner";
    spinner.setAttribute("aria-hidden", "true");
    loading.append(spinner, document.createTextNode(this.texts.loadingTranscript));
    this.list.appendChild(loading);
    this.loadingEl = loading;
  }

  private onTranscriptError(): void {
    this.showStatusMessage(this.texts.transcriptUnavailable);
  }

  // Replace the panel content with a status line (load failure, or a transcript
  // URL that resolved to zero cues) and hide the tools row — search/follow
  // controls are meaningless without cues, and an empty toolbar-only panel
  // otherwise reads as broken.
  private showStatusMessage(text: string): void {
    if (!this.list) {
      return;
    }
    this.list.textContent = "";
    this.loadingEl = undefined;
    this.scrollRegion?.removeAttribute("aria-busy");
    if (this.toolsEl) {
      this.toolsEl.hidden = true;
    }
    const message = document.createElement("p");
    message.className = "cast-transcript__loading";
    message.setAttribute("role", "status");
    message.textContent = text;
    this.list.appendChild(message);
  }

  // ---- open / follow toggles ------------------------------------------------

  private toggleOpen(): void {
    this.open = !this.open;
    this.section?.classList.toggle("is-open", this.open);
    this.toggleButton?.setAttribute("aria-expanded", this.open ? "true" : "false");
    this.applyInert();
    if (this.open && this.controller) {
      this.readerScrolled = false; // opening always starts at the current line
      this.updateSuspended();
      // Accordion: tell the sibling chapters panel to collapse.
      this.controller.dispatchEvent(new CustomEvent("castpanelopen", { detail: { kind: "transcript" } }));
      // Show loading even if another view already requested the transcript.
      // The controller only starts a fetch when no request is in flight.
      if (!this.controller.transcriptLoaded) {
        this.showLoading();
        this.controller.requestTranscript();
      }
      if (this.pendingCues !== undefined) {
        const cues = this.pendingCues;
        this.pendingCues = undefined;
        this.renderCues(cues, true);
      } else {
        this.setActive(this.controller.currentCueIndex, true);
      }
    }
  }

  private applyInert(): void {
    if (!this.panelBody) {
      return;
    }
    if (this.open) {
      this.panelBody.removeAttribute("inert");
    } else {
      this.panelBody.setAttribute("inert", "");
    }
  }

  private toggleFollow(): void {
    // Follow is on but waits for the reader: the click means "back to the
    // current line", not "turn follow off".
    const resume = this.follow && this.readerScrolled && !this.searchSuspended;
    this.readerScrolled = false;
    if (!resume) {
      this.follow = !this.follow;
      this.followButton?.setAttribute("aria-pressed", this.follow ? "true" : "false");
      writeBool(FOLLOW_STORAGE_KEY, this.follow);
    }
    this.updateSuspended();
    if (this.follow && this.controller) {
      this.setActive(this.controller.currentCueIndex, true);
    }
  }

  // ---- reader scrolling pauses follow-along ---------------------------------

  // Input events tell the reader's own scrolling from the scrolling that
  // follow-along does itself; a plain scroll event cannot.
  private watchReaderScroll(scroll: HTMLElement): void {
    const pause = () => this.pauseFollow();
    scroll.addEventListener("wheel", pause, { passive: true });
    scroll.addEventListener("touchmove", pause, { passive: true });
    // Tab through the lines. Without a previous element the window itself got
    // the focus back (another tab or app was in front): nobody moved.
    scroll.addEventListener("focusin", (event) => {
      if (event.relatedTarget) {
        pause();
      }
    });
    scroll.addEventListener("keydown", (event) => {
      if (SCROLL_KEYS.has(event.key)) {
        pause();
      }
    });
    scroll.addEventListener("pointerdown", (event) => {
      if (event.target === scroll) {
        pause(); // the scrollbar
      }
    });
    scroll.addEventListener(
      "scroll",
      () => {
        if (this.readerScrolled) {
          this.readerScrolledAt = Date.now();
        }
      },
      { passive: true },
    );
  }

  private pauseFollow(): void {
    this.readerScrolledAt = Date.now();
    if (!this.readerScrolled) {
      this.readerScrolled = true;
      this.updateSuspended();
    }
  }

  private resumeFollow(): void {
    if (this.readerScrolled) {
      this.readerScrolled = false;
      this.updateSuspended();
    }
  }

  private updateSuspended(): void {
    const suspended = this.follow && (this.searchSuspended || this.readerScrolled);
    this.followButton?.classList.toggle("is-suspended", suspended);
  }

  // The reader is back at the line being spoken and the panel is at rest.
  private readerIsBack(current: HTMLElement): boolean {
    if (!this.scrollRegion || Date.now() - this.readerScrolledAt < READER_REST_MS) {
      return false;
    }
    const panel = this.scrollRegion.getBoundingClientRect();
    const line = current.getBoundingClientRect();
    return line.bottom > panel.top && line.top < panel.bottom;
  }

  // ---- cue rendering --------------------------------------------------------

  private renderCues(cues: readonly Cue[], forceScroll = false): void {
    if (!this.list) {
      return;
    }
    this.cueSearchRows = [];
    this.activeMatch = undefined;
    this.list.textContent = "";
    this.loadingEl = undefined;
    this.scrollRegion?.removeAttribute("aria-busy");
    this.cueButtons = [];
    if (this.countLabel) {
      this.countLabel.textContent = cues.length ? fill(this.texts.lineCount, { count: cues.length }) : "";
    }
    if (cues.length === 0) {
      // A transcript URL was advertised but the lazy fetch resolved to zero
      // cues (missing or empty stored file). Without this, the opened panel
      // would show a dead toolbar over an empty list.
      this.activeIndex = -1;
      this.matchIndices = [];
      this.matchCursor = -1;
      this.updateMatchButtons();
      this.showStatusMessage(this.texts.noTranscript);
      return;
    }
    if (this.toolsEl) {
      this.toolsEl.hidden = false; // cues arrived after an earlier empty/error state
    }

    // Labelled (diarized) transcripts read like dialogue: every speaker run gets
    // a heading row — initial chip + name + the run's timestamp for a named
    // speaker, a time-only anchor for a speakerless run (intro music, a speaker
    // reset). Per-cue gutter timestamps are hidden via CSS in labelled mode (the
    // heading carries the time); they stay in the DOM so plain transcripts —
    // which have no headings — keep a timestamp per cue, and click-to-seek keeps
    // working per cue either way. Speaker names are compared trimmed so
    // whitespace-padded variants never split a run.
    const labelled = cues.some((cue) => cue.speaker.trim() !== "");
    this.list.classList.toggle("cast-transcript__cues--labelled", labelled);

    let previousSpeaker: string | null = null;
    cues.forEach((cue, index) => {
      // A speaker change (including a reset to an empty speaker) starts a new
      // run. The very first cue always anchors (previousSpeaker is null), so a
      // leading empty-speaker cue gets its own time anchor instead of being
      // treated as a continuation of a non-existent prior run.
      const speakerName = cue.speaker.trim();
      const runStart = previousSpeaker === null || speakerName !== previousSpeaker;
      if (labelled && runStart) {
        const heading = document.createElement("div");
        heading.className = "cast-transcript__speaker";
        if (speakerName) {
          const chip = document.createElement("span");
          chip.className = "cast-transcript__speaker-chip";
          chip.setAttribute("aria-hidden", "true"); // decorative; the name carries the meaning
          chip.textContent = (Array.from(speakerName)[0] ?? "").toUpperCase();
          const name = document.createElement("span");
          name.className = "cast-transcript__speaker-name";
          name.textContent = speakerName; // textContent only
          heading.append(chip, name);
        }
        const headingTime = document.createElement("span");
        headingTime.className = "cast-transcript__speaker-time";
        headingTime.textContent = formatTime(cue.start);
        heading.appendChild(headingTime);
        this.list!.appendChild(heading);
      }
      previousSpeaker = speakerName;

      const button = document.createElement("button");
      button.type = "button";
      button.className = "cast-transcript__cue";
      if (runStart) {
        button.classList.add("is-run-start");
      }
      button.tabIndex = this.tabbable ? 0 : -1;
      button.dataset.start = String(cue.start);
      button.dataset.end = String(cue.end);

      const time = document.createElement("span");
      time.className = "cast-transcript__time";
      time.textContent = formatTime(cue.start);

      const text = document.createElement("span");
      text.className = "cast-transcript__text";
      text.textContent = cue.text; // textContent only — never innerHTML
      this.cueSearchRows.push({ span: text, text: cue.text, folded: cue.text.toLowerCase(), marked: false });

      if (labelled && speakerName) {
        // Focus context for AT: a heading div is skipped when tabbing straight
        // to a cue button, so each labelled line announces its speaker. A label
        // instead of a visually hidden span: one absolutely positioned box per
        // line makes WebKit do about ten times the work on every scroll step.
        button.setAttribute("aria-label", `${speakerName}: ${cue.text}`);
      }
      button.append(time, text);
      // Click-to-listen: seek to the cue AND start playback, so clicking a line
      // plays from there immediately without a second trip to the play button.
      // Always play (never toggle) — a click on a line is a request to hear it.
      button.addEventListener("click", () => {
        this.controller?.seekToCue(index);
        void this.controller?.play();
      });
      this.list!.appendChild(button);
      this.cueButtons.push(button);
    });

    this.activeIndex = -1;
    this.resumeFollow(); // new lines: the position the reader had is gone
    if (this.controller) {
      this.setActive(this.controller.currentCueIndex, forceScroll);
    }
    if (this.searchInput && this.searchInput.value) {
      this.runSearch(this.searchInput.value);
    }
  }

  // ---- highlight + follow-along scroll --------------------------------------

  private setActive(index: number, forceScroll = false): void {
    if (index !== this.activeIndex) {
      const previous = this.cueButtons[this.activeIndex];
      if (previous) {
        previous.removeAttribute("aria-current");
        previous.classList.remove("is-current");
      }
      this.activeIndex = index;
      const current = this.cueButtons[index];
      if (current) {
        current.setAttribute("aria-current", "true");
        current.classList.add("is-current");
      }
    }
    const current = this.cueButtons[index];
    if (!current || !this.open || this.searchSuspended) {
      return;
    }
    if (this.readerScrolled && this.readerIsBack(current)) {
      this.resumeFollow();
    }
    if (forceScroll || (this.follow && !this.readerScrolled)) {
      this.scrollCueIntoView(current);
    }
  }

  private scrollCueIntoView(element: HTMLElement): void {
    const reduce =
      typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    let behavior: ScrollBehavior = reduce ? "auto" : "smooth";
    // A far target (search jump, chapter seek) would smooth-scroll for seconds
    // across a long transcript — land instantly instead. Smooth stays for the
    // neighbor-line steps of follow-along.
    if (behavior === "smooth" && this.scrollRegion) {
      const panel = this.scrollRegion.getBoundingClientRect();
      const target = element.getBoundingClientRect();
      const overshoot = Math.max(panel.top - target.bottom, target.top - panel.bottom);
      if (panel.height > 0 && overshoot > panel.height * 2) {
        behavior = "auto";
      }
    }
    try {
      element.scrollIntoView({ behavior, block: "nearest" });
    } catch {
      /* unsupported in some environments */
    }
  }

  // ---- search ---------------------------------------------------------------

  private runSearch(query: string): void {
    const needle = query.trim().toLowerCase();
    const wasSuspended = this.searchSuspended;
    // Searching suspends follow-along (the persisted preference is untouched);
    // the follow toggle shows the suspension while staying pressed.
    this.searchSuspended = needle !== "";
    if (wasSuspended !== this.searchSuspended) {
      this.readerScrolled = false; // starting or leaving a search sets the position itself
    }
    this.updateSuspended();
    this.matchIndices = [];
    this.matchCursor = -1;
    this.activeMatch = undefined;
    this.cueSearchRows.forEach((row, index) => {
      if (needle && row.folded.includes(needle)) {
        this.markMatches(row.span, row.text, row.folded, needle);
        row.marked = true;
        this.matchIndices.push(index);
      } else if (row.marked) {
        row.span.textContent = row.text;
        row.marked = false;
      }
    });
    this.updateMatchButtons();
    this.announceMatches(needle);
    if (needle && this.matchIndices.length) {
      // Scroll to the first match so it's visible, but keep focus in the search
      // input so the user can keep typing.
      this.gotoMatch(1, false);
    }
    if (wasSuspended && !this.searchSuspended && this.follow && this.controller) {
      // Query cleared: resume follow and re-anchor to the line being spoken.
      this.setActive(this.controller.currentCueIndex, true);
    }
  }

  private markMatches(textSpan: HTMLElement, text: string, haystack: string, needle: string): void {
    // Lowercasing can expand a code point (e.g. İ -> i + combining dot).
    // Map folded UTF-16 offsets back to complete original code points, while
    // searching the whole-string fold so contextual casing (Greek sigma) stays intact.
    const starts: number[] = [];
    const ends: number[] = [];
    let original = 0;
    for (const character of text) {
      for (let i = 0; i < character.toLowerCase().length; i++) {
        starts.push(original);
        ends.push(original + character.length);
      }
      original += character.length;
    }
    textSpan.textContent = "";
    let cursor = 0;
    let found = haystack.indexOf(needle);
    while (found !== -1) {
      const start = starts[found];
      const end = ends[found + needle.length - 1];
      if (start >= cursor) {
        textSpan.appendChild(document.createTextNode(text.slice(cursor, start)));
        const mark = document.createElement("mark");
        mark.textContent = text.slice(start, end);
        textSpan.appendChild(mark);
        cursor = end;
      }
      found = haystack.indexOf(needle, found + needle.length);
    }
    textSpan.appendChild(document.createTextNode(text.slice(cursor)));
  }

  private announceMatches(needle: string): void {
    if (!this.searchStatus) {
      return;
    }
    if (!needle) {
      this.searchStatus.textContent = "";
      return;
    }
    const count = this.matchIndices.length;
    this.searchStatus.textContent = count === 1 ? this.texts.oneMatch : fill(this.texts.matches, { count });
  }

  private updateMatchButtons(): void {
    for (const button of this.matchButtons) {
      button.disabled = this.matchIndices.length === 0;
    }
  }

  // Only reachable with matches: the buttons are disabled without any.
  private gotoMatch(direction: 1 | -1, focus = true): void {
    this.activeMatch?.classList.remove("is-active-match");
    if (this.matchCursor === -1) {
      this.matchCursor = direction === 1 ? 0 : this.matchIndices.length - 1;
    } else {
      this.matchCursor = (this.matchCursor + direction + this.matchIndices.length) % this.matchIndices.length;
    }
    const cueIndex = this.matchIndices[this.matchCursor];
    const button = this.cueButtons[cueIndex];
    if (button) {
      this.activeMatch = button.querySelector("mark") ?? undefined;
      this.activeMatch?.classList.add("is-active-match");
      this.scrollCueIntoView(button);
      if (focus) {
        button.focus(); // explicit prev/next: scroll + focus, never seek
      }
    }
  }

  // ---- keyboard-navigable preference ---------------------------------------

  private applyTabbable(): void {
    for (const button of this.cueButtons) {
      button.tabIndex = this.tabbable ? 0 : -1;
    }
  }
}

export const CAST_TRANSCRIPT_TAG = "cast-transcript";

export function defineCastTranscript(): void {
  if (!customElements.get(CAST_TRANSCRIPT_TAG)) {
    customElements.define(CAST_TRANSCRIPT_TAG, CastTranscriptElement);
  }
}
