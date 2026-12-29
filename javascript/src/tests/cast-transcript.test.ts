import { beforeEach, describe, expect, it, vi } from "vitest";

import "@/audio/custom-player";
import { _clearRegistry } from "@/audio/player-registry";
import type { Cue, PlayerPayload } from "@/audio/types";
import { installMediaMock, installSyncRaf } from "./media-mock";

const CUES: Cue[] = [
  { start: 0, end: 2, speaker: "Alice", text: "hello world" },
  { start: 2, end: 4, speaker: "Bob", text: "goodbye world" },
  { start: 4, end: 6, speaker: "Alice", text: "another line" },
];

function makePayload(overrides: Partial<PlayerPayload> = {}): PlayerPayload {
  return {
    audioId: 5,
    title: "E",
    subtitle: "",
    duration: 100,
    poster: "",
    sources: [{ type: "audio/mp4", src: "/a.m4a" }],
    chapters: [],
    transcript: { cues: CUES },
    ...overrides,
  };
}

function mount(payload: PlayerPayload, { transcriptFirst = false } = {}) {
  const script = document.createElement("script");
  script.type = "application/json";
  script.id = `cast-player-data-${payload.audioId}`;
  script.textContent = JSON.stringify(payload);
  document.body.appendChild(script);

  const player = document.createElement("cast-audio-player");
  player.id = `cast-player-${payload.audioId}`;
  player.setAttribute("data-payload", script.id);

  const transcript = document.createElement("cast-transcript");
  transcript.setAttribute("for", player.id);

  if (transcriptFirst) {
    document.body.appendChild(transcript);
    document.body.appendChild(player);
  } else {
    document.body.appendChild(player);
    document.body.appendChild(transcript);
  }
  return { player: player as HTMLElement & { controller?: any }, transcript };
}

function openPanel(transcript: HTMLElement): void {
  (transcript.querySelector(".cast-panel__toggle") as HTMLButtonElement).click();
}

beforeEach(() => {
  document.body.innerHTML = "";
  _clearRegistry();
  installMediaMock();
  installSyncRaf();
  Element.prototype.scrollIntoView = vi.fn();
  window.matchMedia = vi.fn().mockReturnValue({ matches: false }) as unknown as typeof window.matchMedia;
  installLocalStorage();
});

function installLocalStorage(): void {
  const store = new Map<string, string>();
  const mock: Storage = {
    get length() {
      return store.size;
    },
    clear: () => store.clear(),
    getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
    key: (index: number) => Array.from(store.keys())[index] ?? null,
    removeItem: (key: string) => store.delete(key),
    setItem: (key: string, value: string) => store.set(key, String(value)),
  };
  Object.defineProperty(window, "localStorage", { configurable: true, value: mock });
}

describe("cast-transcript rendering", () => {
  it("reconnects with a fresh panel and keeps accessibility preferences", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    transcript.querySelector<HTMLButtonElement>(".cast-transcript__follow")!.click();
    transcript.querySelector<HTMLButtonElement>(".cast-transcript__tabpref")!.click();
    const oldSearch = transcript.querySelector<HTMLInputElement>("input[type=search]")!;
    oldSearch.value = "world";
    oldSearch.dispatchEvent(new Event("input"));
    expect(transcript.querySelectorAll("mark")).toHaveLength(2);

    const audio = player.querySelector("audio")!;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    transcript.remove();
    document.body.appendChild(transcript);

    expect(transcript.querySelectorAll(".cast-panel__tools")).toHaveLength(1);
    expect(transcript.contains(oldSearch)).toBe(false);
    openPanel(transcript);
    const search = transcript.querySelector<HTMLInputElement>("input[type=search]")!;
    expect(search.value).toBe("");
    expect(transcript.querySelector("mark")).toBeNull();
    expect(transcript.querySelector(".cast-transcript__follow")!.getAttribute("aria-pressed")).toBe("false");
    expect(transcript.querySelector<HTMLButtonElement>(".cast-transcript__cue")!.tabIndex).toBe(0);
    expect(transcript.querySelector(".cast-transcript__cue[aria-current=true]")?.textContent).toContain("goodbye world");

    search.value = "another";
    search.dispatchEvent(new Event("input"));
    expect(Array.from(transcript.querySelectorAll("mark"), (match) => match.textContent)).toEqual(["another"]);
  });

  it("rebinds persistent companions when a player is replaced with the same ID", () => {
    const { player, transcript } = mount(makePayload({ chapters: [{ start: 1, title: "Old chapter" }] }));
    const oldAudio = player.querySelector("audio")!;
    const chapters = document.createElement("cast-chapters");
    chapters.setAttribute("for", player.id);
    document.body.appendChild(chapters);
    const oldController = player.controller;
    const oldChapter = chapters.querySelector(".cast-chapters__button")!;
    openPanel(transcript);
    mount(makePayload({ audioId: 6 }));
    expect(transcript.querySelector(".cast-panel.is-open")).not.toBeNull();

    const payloadId = player.getAttribute("data-payload")!;
    document.getElementById(payloadId)!.textContent = JSON.stringify(makePayload({
      chapters: [{ start: 10, title: "New chapter" }],
      transcript: { cues: [{ start: 10, end: 12, speaker: "", text: "Replacement cue" }] },
    }));
    const replacement = document.createElement("cast-audio-player");
    replacement.id = player.id;
    replacement.setAttribute("data-payload", payloadId);
    player.replaceWith(replacement);

    expect(chapters.querySelectorAll(".cast-chapters__button")).toHaveLength(1);
    expect(chapters.contains(oldChapter)).toBe(false);
    openPanel(chapters);
    const chapter = chapters.querySelector<HTMLButtonElement>(".cast-chapters__button")!;
    expect(chapter.textContent).toContain("New chapter");
    chapter.click();
    expect(replacement.querySelector("audio")!.currentTime).toBe(10);
    expect(oldAudio.currentTime).toBe(0);

    openPanel(transcript);
    expect(transcript.querySelectorAll(".cast-panel__tools")).toHaveLength(1);
    expect(transcript.querySelector(".cast-transcript__cue[aria-current=true]")?.textContent).toContain("Replacement cue");
    oldController.dispatchEvent(new CustomEvent("castpanelopen", { detail: { kind: "chapters" } }));
    expect(transcript.querySelector(".cast-panel.is-open")).not.toBeNull();
  });

  it("renders cues with textContent only (XSS-safe)", () => {
    const payload = makePayload({
      transcript: { cues: [{ start: 0, end: 1, speaker: "X", text: "<script>alert(1)</script>" }] },
    });
    const { transcript } = mount(payload);
    openPanel(transcript);
    const cue = transcript.querySelector(".cast-transcript__cue") as HTMLElement;
    expect(cue.querySelector("script")).toBeNull();
    expect(cue.textContent).toContain("<script>alert(1)</script>");
  });

  it("renders a speaker heading per turn with initial chip, name, and run timestamp", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const cue = transcript.querySelector(".cast-transcript__cue") as HTMLElement;
    // The speaker is its own block heading (not nested inside the cue button).
    expect(cue.querySelector(".cast-transcript__speaker")).toBeNull();
    const firstSpeaker = transcript.querySelector(".cast-transcript__speaker") as HTMLElement;
    expect(firstSpeaker.tagName).toBe("DIV");
    expect(firstSpeaker.querySelector(".cast-transcript__speaker-name")?.textContent).toBe("Alice");
    // The chip is decorative (the name carries the meaning for AT).
    const chip = firstSpeaker.querySelector(".cast-transcript__speaker-chip") as HTMLElement;
    expect(chip.textContent).toBe("A");
    expect(chip.getAttribute("aria-hidden")).toBe("true");
    // The run timestamp lives in the heading row, not the cue gutter.
    expect(firstSpeaker.querySelector(".cast-transcript__speaker-time")?.textContent).toBe("0:00");
  });

  it("repeats the speaker label only on speaker change", () => {
    const cues: Cue[] = [
      { start: 0, end: 1, speaker: "Alice", text: "one" },
      { start: 1, end: 2, speaker: "Alice", text: "two" },
      { start: 2, end: 3, speaker: "Bob", text: "three" },
    ];
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    const names = transcript.querySelectorAll(".cast-transcript__speaker-name");
    expect(Array.from(names).map((s) => s.textContent)).toEqual(["Alice", "Bob"]);
  });

  it("treats whitespace-padded speaker names as the same speaker (no duplicate heading)", () => {
    const cues: Cue[] = [
      { start: 0, end: 1, speaker: "Alice", text: "one" },
      { start: 1, end: 2, speaker: " Alice ", text: "two" },
      { start: 2, end: 3, speaker: "Bob", text: "three" },
    ];
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    const names = transcript.querySelectorAll(".cast-transcript__speaker-name");
    expect(Array.from(names).map((s) => s.textContent)).toEqual(["Alice", "Bob"]);
  });

  it("labelled mode: every run start gets a heading; gutter timestamps stay in the DOM for plain-mode reuse", () => {
    const cues: Cue[] = [
      { start: 0, end: 1, speaker: "Alice", text: "one" },
      { start: 1, end: 2, speaker: "Alice", text: "two" },
      { start: 2, end: 3, speaker: "Bob", text: "three" },
      { start: 3, end: 4, speaker: "", text: "four" }, // empty-speaker reset = anchored
    ];
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    const list = transcript.querySelector(".cast-transcript__cues") as HTMLElement;
    expect(list.classList.contains("cast-transcript__cues--labelled")).toBe(true);
    const cueButtons = transcript.querySelectorAll(".cast-transcript__cue");
    // Run starts at: Alice (0), Bob (2), and the empty-speaker reset (3).
    expect(cueButtons[0].classList.contains("is-run-start")).toBe(true);
    expect(cueButtons[1].classList.contains("is-run-start")).toBe(false);
    expect(cueButtons[2].classList.contains("is-run-start")).toBe(true);
    expect(cueButtons[3].classList.contains("is-run-start")).toBe(true);
    // One heading per run; the speakerless run gets a time-only anchor heading.
    const headings = transcript.querySelectorAll(".cast-transcript__speaker");
    expect(headings).toHaveLength(3);
    const anchor = headings[2] as HTMLElement;
    expect(anchor.querySelector(".cast-transcript__speaker-name")).toBeNull();
    expect(anchor.querySelector(".cast-transcript__speaker-time")?.textContent).toBe("0:03");
    // The continuation cue keeps its timestamp element (CSS hides it in labelled
    // mode) so click-to-seek still works per cue.
    expect(cueButtons[1].querySelector(".cast-transcript__time")?.textContent).toBe("0:01");
  });

  it("labelled mode: a leading empty-speaker cue is still anchored (run start with time-only heading)", () => {
    const cues: Cue[] = [
      { start: 0, end: 1, speaker: "", text: "intro music" }, // before anyone speaks
      { start: 1, end: 2, speaker: "Alice", text: "hello" },
      { start: 2, end: 3, speaker: "Alice", text: "world" },
    ];
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    const cueButtons = transcript.querySelectorAll(".cast-transcript__cue");
    expect(cueButtons[0].classList.contains("is-run-start")).toBe(true); // leading empty cue anchored
    expect(cueButtons[1].classList.contains("is-run-start")).toBe(true); // named-speaker run start
    expect(cueButtons[2].classList.contains("is-run-start")).toBe(false); // continuation
    const headings = transcript.querySelectorAll(".cast-transcript__speaker");
    expect(headings).toHaveLength(2);
    expect(headings[0].querySelector(".cast-transcript__speaker-name")).toBeNull(); // time-only anchor
    expect(headings[1].querySelector(".cast-transcript__speaker-name")?.textContent).toBe("Alice");
  });

  it("labelled mode: cue buttons announce their speaker without an extra box per line", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const cueButtons = transcript.querySelectorAll(".cast-transcript__cue");
    expect(cueButtons[0].getAttribute("aria-label")).toBe("Alice: hello world");
    expect(cueButtons[1].getAttribute("aria-label")).toBe("Bob: goodbye world");
    // A positioned, clipped box in every line made WebKit scroll sluggishly.
    expect(Array.from(cueButtons[0].children, (child) => child.className)).toEqual([
      "cast-transcript__time",
      "cast-transcript__text",
    ]);
  });

  it("plain mode: no speaker labels (nothing to announce)", () => {
    const cues: Cue[] = [
      { start: 0, end: 1, speaker: "", text: "one" },
      { start: 1, end: 2, speaker: "", text: "two" },
    ];
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    expect(transcript.querySelectorAll(".cast-transcript__cue[aria-label]")).toHaveLength(0);
    expect(transcript.querySelectorAll(".cast-transcript__speaker")).toHaveLength(0);
  });

  it("plain (unlabelled) mode keeps a per-cue timestamp and no labelled flag", () => {
    const cues: Cue[] = [
      { start: 0, end: 1, speaker: "", text: "one" },
      { start: 1, end: 2, speaker: "", text: "two" },
    ];
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    const list = transcript.querySelector(".cast-transcript__cues") as HTMLElement;
    expect(list.classList.contains("cast-transcript__cues--labelled")).toBe(false);
    const cueButtons = transcript.querySelectorAll(".cast-transcript__cue");
    expect(cueButtons[0].querySelector(".cast-transcript__time")?.textContent).toBe("0:00");
    expect(cueButtons[1].querySelector(".cast-transcript__time")?.textContent).toBe("0:01");
  });

  it("renders nothing when there is no transcript (null)", () => {
    const { transcript } = mount(makePayload({ transcript: null }));
    expect(transcript.querySelector(".cast-transcript")).toBeNull();
  });

  it("renders nothing when the transcript is loaded but empty", () => {
    const { transcript } = mount(makePayload({ transcript: { cues: [] } }));
    expect(transcript.querySelector(".cast-transcript")).toBeNull();
  });

  it("cue buttons are not tabbable by default", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const cue = transcript.querySelector(".cast-transcript__cue") as HTMLButtonElement;
    expect(cue.tabIndex).toBe(-1);
  });

  it("seeks on cue activation", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const audio = player.querySelector("audio") as HTMLAudioElement;
    (transcript.querySelectorAll(".cast-transcript__cue")[1] as HTMLButtonElement).click();
    expect(audio.currentTime).toBeCloseTo(2.01);
  });

  it("starts playback on cue activation (click to listen, no second play press)", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const audio = player.querySelector("audio") as HTMLAudioElement;
    expect(audio.paused).toBe(true);
    (transcript.querySelectorAll(".cast-transcript__cue")[1] as HTMLButtonElement).click();
    expect(audio.currentTime).toBeCloseTo(2.01);
    expect(audio.play).toHaveBeenCalled();
    expect(audio.paused).toBe(false);
  });

  it("keeps the line count out of the toggle (constant-width pill)", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const toggle = transcript.querySelector(".cast-panel__toggle") as HTMLElement;
    expect(toggle.querySelector(".cast-panel__count")).toBeNull();
    expect(transcript.querySelector(".cast-panel__tools .cast-panel__count")?.textContent).toContain("lines");
  });

  it("builds inline rows only when each panel first opens", () => {
    const players = [5, 6, 7].map((audioId) => mount(makePayload({ audioId })));
    const [{ player, transcript }] = players;
    const audio = player.querySelector("audio")!;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    players[1].player.controller.setCues(CUES.slice(0, 1));
    expect(document.querySelectorAll(".cast-transcript__cue")).toHaveLength(0);

    const toggle = transcript.querySelector<HTMLButtonElement>(".cast-panel__toggle")!;
    toggle.focus();
    openPanel(transcript);
    const rows = transcript.querySelectorAll<HTMLButtonElement>(".cast-transcript__cue");
    expect(document.querySelectorAll(".cast-transcript__cue")).toHaveLength(CUES.length);
    expect(rows[1].getAttribute("aria-current")).toBe("true");
    expect(document.activeElement).toBe(toggle);
    rows[2].click();
    expect(audio.currentTime).toBeCloseTo(4.01);

    openPanel(transcript);
    openPanel(transcript);
    expect(transcript.querySelectorAll(".cast-transcript__cue")[2]).toBe(rows[2]);
    expect(rows[2].getAttribute("aria-current")).toBe("true");
    openPanel(players[1].transcript);
    expect(document.querySelectorAll(".cast-transcript__cue")).toHaveLength(CUES.length + 1);
  });

  it("is collapsed by default and toggles open", () => {
    const { transcript } = mount(makePayload());
    const section = transcript.querySelector(".cast-transcript") as HTMLElement;
    expect(section.classList.contains("is-open")).toBe(false);
    openPanel(transcript);
    expect(section.classList.contains("is-open")).toBe(true);
    expect((transcript.querySelector(".cast-panel__toggle") as HTMLElement).getAttribute("aria-expanded")).toBe(
      "true",
    );
  });

  it("marks the collapsed panel inert so cues leave the tab order", () => {
    const { transcript } = mount(makePayload());
    const body = transcript.querySelector(".cast-panel__body") as HTMLElement;
    expect(body.hasAttribute("inert")).toBe(true); // collapsed by default
    openPanel(transcript);
    expect(body.hasAttribute("inert")).toBe(false);
  });
});

describe("cast-transcript highlight + follow", () => {
  it("marks the current cue with aria-current on cuechange (no aria-live region)", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    const cues = transcript.querySelectorAll(".cast-transcript__cue");
    expect(cues[1].getAttribute("aria-current")).toBe("true");
    expect(cues[1].classList.contains("is-current")).toBe(true);
    expect(transcript.querySelector(".cast-transcript__cues")?.hasAttribute("aria-live")).toBe(false);
  });

  it("follow auto-scrolls the current cue when the panel is open", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ behavior: "smooth" }));
  });

  it("does not auto-scroll when Follow is off", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const follow = transcript.querySelector(".cast-transcript__follow") as HTMLButtonElement;
    expect(follow.getAttribute("aria-pressed")).toBe("true");
    follow.click();
    expect(follow.getAttribute("aria-pressed")).toBe("false");
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    expect(scroll).not.toHaveBeenCalled();
  });

  it("respects reduced-motion (auto behavior)", () => {
    window.matchMedia = vi.fn().mockReturnValue({ matches: true }) as unknown as typeof window.matchMedia;
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ behavior: "auto" }));
  });

  it("uses an instant jump for far targets (smooth only for nearby follow steps)", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    // Far-below target: the panel viewport is 0–300, the cue sits ~5000px down.
    const panel = transcript.querySelector(".cast-panel__scroll") as HTMLElement;
    panel.getBoundingClientRect = () =>
      ({ top: 0, bottom: 300, height: 300, left: 0, right: 0, width: 0, x: 0, y: 0, toJSON: () => ({}) }) as DOMRect;
    const cueButtons = transcript.querySelectorAll(".cast-transcript__cue");
    (cueButtons[1] as HTMLElement).getBoundingClientRect = () =>
      ({ top: 5000, bottom: 5020, height: 20, left: 0, right: 0, width: 0, x: 0, y: 0, toJSON: () => ({}) }) as DOMRect;
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ behavior: "auto" }));
  });
});

describe("cast-transcript reader scrolling", () => {
  function setup() {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const region = transcript.querySelector(".cast-panel__scroll") as HTMLElement;
    const follow = transcript.querySelector(".cast-transcript__follow") as HTMLButtonElement;
    const audio = player.querySelector("audio") as HTMLAudioElement;
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const playTo = (seconds: number) => {
      audio.currentTime = seconds;
      audio.dispatchEvent(new Event("timeupdate"));
    };
    return { player, transcript, region, follow, scroll, playTo };
  }

  function rect(top: number, bottom: number): () => DOMRect {
    return () => ({ top, bottom, height: bottom - top }) as DOMRect;
  }

  function event(type: string, init: Record<string, unknown> = {}): Event {
    return Object.assign(new Event(type, { bubbles: true }), init);
  }

  it.each([
    ["wheel", event("wheel")],
    ["touch", event("touchmove")],
    ["Page Down", new KeyboardEvent("keydown", { key: "PageDown", bubbles: true })],
    ["scrollbar", event("pointerdown")],
    ["focus on a line", event("focusin", { relatedTarget: document.body })],
  ])("%s pauses follow so a cuechange does not pull the reader back", (_name, input) => {
    const { region, follow, scroll, playTo } = setup();
    region.dispatchEvent(input);
    playTo(3);
    expect(scroll).not.toHaveBeenCalled();
    expect(follow.getAttribute("aria-pressed")).toBe("true"); // the preference stays
    expect(follow.classList.contains("is-suspended")).toBe(true);
    expect(localStorage.getItem("cast-transcript-follow")).toBeNull();
  });

  it("other keys, a press on a line and the panel's own scrolling do not pause follow", () => {
    const { region, transcript, scroll, playTo } = setup();
    region.dispatchEvent(new KeyboardEvent("keydown", { key: "a", bubbles: true }));
    transcript.querySelector(".cast-transcript__cue")!.dispatchEvent(event("pointerdown"));
    region.dispatchEvent(new Event("scroll"));
    region.dispatchEvent(event("focusin", { relatedTarget: null })); // the window got the focus back
    playTo(3);
    expect(scroll).toHaveBeenCalledTimes(1);
  });

  it("starts at the current line when the reader scrolled before the lines arrived", () => {
    const { player, transcript, region, follow, scroll } = setup();
    region.dispatchEvent(event("wheel"));
    player.controller.dispatchEvent(new CustomEvent("cueschange"));
    expect(transcript.querySelector(".is-current")).not.toBeNull();
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(follow.classList.contains("is-suspended")).toBe(false);
  });

  it("the slider and the seek keys go to the new line and resume", () => {
    const { player, region, follow, scroll } = setup();
    region.dispatchEvent(event("wheel"));
    const slider = player.querySelector(".cast-player__seek") as HTMLInputElement;
    slider.value = "3";
    slider.dispatchEvent(new Event("input"));
    expect(scroll).toHaveBeenCalled();
    expect(follow.classList.contains("is-suspended")).toBe(false);
    region.dispatchEvent(event("wheel"));
    scroll.mockClear();
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true }));
    expect(scroll).toHaveBeenCalled();
    expect(follow.classList.contains("is-suspended")).toBe(false);
  });

  it("the follow button returns to the current line instead of switching follow off", () => {
    const { region, follow, scroll } = setup();
    region.dispatchEvent(event("wheel"));
    follow.click();
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(follow.getAttribute("aria-pressed")).toBe("true");
    expect(follow.classList.contains("is-suspended")).toBe(false);
    follow.click(); // a second click switches it off as before
    expect(follow.getAttribute("aria-pressed")).toBe("false");
  });

  it("resumes when the current line is visible again and the panel is at rest", () => {
    const { region, transcript, follow, scroll, playTo } = setup();
    const now = vi.spyOn(Date, "now").mockReturnValue(10_000);
    const cues = transcript.querySelectorAll<HTMLElement>(".cast-transcript__cue");
    region.getBoundingClientRect = rect(0, 300);
    cues[1].getBoundingClientRect = rect(100, 120);
    cues[2].getBoundingClientRect = rect(5000, 5020);
    region.dispatchEvent(event("wheel"));
    now.mockReturnValue(11_000);
    region.dispatchEvent(new Event("scroll")); // momentum keeps the panel moving
    now.mockReturnValue(12_000);
    playTo(3); // visible, but not at rest yet
    expect(scroll).not.toHaveBeenCalled();
    now.mockReturnValue(20_000);
    playTo(5); // at rest, but out of view
    expect(scroll).not.toHaveBeenCalled();
    playTo(3);
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(follow.classList.contains("is-suspended")).toBe(false);
    now.mockRestore();
  });

  it("resumes after a click on a line and after closing and opening the panel", () => {
    const { region, transcript, scroll, playTo } = setup();
    region.dispatchEvent(event("wheel"));
    transcript.querySelectorAll<HTMLButtonElement>(".cast-transcript__cue")[1].click();
    scroll.mockClear();
    playTo(5);
    expect(scroll).toHaveBeenCalledTimes(1);
    region.dispatchEvent(event("wheel"));
    openPanel(transcript); // close
    openPanel(transcript);
    expect(scroll).toHaveBeenCalledTimes(2);
  });
});

describe("cast-transcript search", () => {
  function searchInput(transcript: HTMLElement): HTMLInputElement {
    return transcript.querySelector(".cast-transcript__search-input") as HTMLInputElement;
  }

  it("marks matches via DOM splitting, case-insensitive, text-only", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.value = "WORLD";
    input.dispatchEvent(new Event("input"));
    const marks = transcript.querySelectorAll("mark");
    expect(marks).toHaveLength(2);
    expect(marks[0].textContent).toBe("world");
    input.value = "Alice"; // speaker labels are not searched
    input.dispatchEvent(new Event("input"));
    expect(transcript.querySelectorAll("mark")).toHaveLength(0);
  });

  it("announces the match count and highlights the first match", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    const status = transcript.querySelector(".cast-transcript__search-status") as HTMLElement;
    expect(status.getAttribute("aria-live")).toBe("polite");
    expect(status.textContent).toBe("2 matches");
    // the first match is made the active match (visible) automatically
    expect(transcript.querySelectorAll("mark.is-active-match")).toHaveLength(1);
  });

  it("previous/next are disabled until a search has matches", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const buttons = Array.from(transcript.querySelectorAll<HTMLButtonElement>(".cast-transcript__nav"));
    const disabled = () => buttons.map((button) => button.disabled);
    const input = searchInput(transcript);
    const search = (query: string) => {
      input.value = query;
      input.dispatchEvent(new Event("input"));
    };
    expect(disabled()).toEqual([true, true]); // no search yet
    search("world");
    expect(disabled()).toEqual([false, false]);
    search("no such word");
    expect(disabled()).toEqual([true, true]); // a search without results
    search("world");
    search("");
    expect(disabled()).toEqual([true, true]);
  });

  it("previous/next are disabled when the replacement transcript has no lines", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    const buttons = Array.from(transcript.querySelectorAll<HTMLButtonElement>(".cast-transcript__nav"));
    vi.spyOn(player.controller, "getCues").mockReturnValue([]);
    player.controller.dispatchEvent(new CustomEvent("cueschange"));
    expect(buttons.map((button) => button.disabled)).toEqual([true, true]);
  });

  it("next/prev wrap and move the active match without seeking", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 99;
    const input = searchInput(transcript);
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    const next = transcript.querySelector(".cast-transcript__nav[aria-label='Next match']") as HTMLButtonElement;
    next.click();
    next.click(); // wraps back to first
    expect(transcript.querySelectorAll("mark.is-active-match")).toHaveLength(1);
    expect(audio.currentTime).toBe(99);
  });

  it("navigates a long transcript by updating only the previous and next marks", () => {
    const cues = Array.from({ length: 2000 }, (_, start) => ({ start, end: start + 1, speaker: "", text: "match" }));
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    const input = searchInput(transcript);
    input.value = "match";
    input.dispatchEvent(new Event("input"));
    const list = transcript.querySelector(".cast-transcript__cues")!;
    const marks = list.querySelectorAll("mark");
    expect(marks).toHaveLength(cues.length);
    const scan = vi.spyOn(list, "querySelectorAll");
    const observer = new MutationObserver(() => {});
    observer.observe(list, { subtree: true, attributes: true, attributeFilter: ["class"] });
    const prev = transcript.querySelector<HTMLButtonElement>("[aria-label='Previous match']")!;
    const next = transcript.querySelector<HTMLButtonElement>("[aria-label='Next match']")!;
    const last = marks[marks.length - 1];
    prev.click();
    expect(observer.takeRecords().map(({ target }) => target)).toEqual([marks[0], last]);
    expect(last.classList.contains("is-active-match")).toBe(true);
    expect(document.activeElement).toBe(last.closest("button"));
    next.click();
    expect(observer.takeRecords().map(({ target }) => target)).toEqual([last, marks[0]]);
    expect(marks[0].classList.contains("is-active-match")).toBe(true);
    observer.disconnect();
    expect(scan).not.toHaveBeenCalled();
  });

  it("only rewrites matched rows when extending and clearing a Unicode query", () => {
    const cues = Array.from({ length: 1000 }, (_, start) => ({
      start,
      end: start + 1,
      speaker: "",
      text: start === 0 ? "İstanbul" : start === 1 ? "İzmir" : "unrelated",
    }));
    const { transcript } = mount(makePayload({ transcript: { cues } }));
    openPanel(transcript);
    const input = searchInput(transcript);
    const status = transcript.querySelector(".cast-transcript__search-status")!;
    const list = transcript.querySelector(".cast-transcript__cues")!;
    const spans = list.querySelectorAll(".cast-transcript__text");
    const observer = new MutationObserver(() => {});
    observer.observe(list, { childList: true, subtree: true });
    const search = (query: string) => {
      input.value = query;
      input.dispatchEvent(new Event("input"));
      return new Set(observer.takeRecords().map(({ target }) => target));
    };

    expect(search("i̇")).toEqual(new Set([spans[0], spans[1]]));
    expect(status.textContent).toBe("2 matches");
    expect(spans[0].querySelector("mark")?.textContent).toBe("İ");
    expect(search("i̇s")).toEqual(new Set([spans[0], spans[1]]));
    expect(status.textContent).toBe("1 match");
    expect(spans[0].querySelector("mark")?.textContent).toBe("İs");
    expect(spans[1].querySelector("mark")).toBeNull();
    expect(search("")).toEqual(new Set([spans[0]]));
    expect(status.textContent).toBe("");
    expect(spans[0].textContent).toBe("İstanbul");
    observer.disconnect();
  });

  it("keeps focus in the search input while typing (auto-jump does not steal focus)", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.focus();
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    expect(document.activeElement).toBe(input);
  });

  it("clears marks when the query is emptied", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    input.value = "";
    input.dispatchEvent(new Event("input"));
    expect(transcript.querySelectorAll("mark")).toHaveLength(0);
  });

  it("suspends follow while a query is active so cuechange does not scroll away from matches", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    expect(scroll).not.toHaveBeenCalled(); // follow is on, but searching wins
    // The follow toggle signals the suspension without losing its pressed state.
    const follow = transcript.querySelector(".cast-transcript__follow") as HTMLButtonElement;
    expect(follow.getAttribute("aria-pressed")).toBe("true");
    expect(follow.classList.contains("is-suspended")).toBe(true);
  });

  it("resumes follow and re-anchors to the current cue when the query is cleared", () => {
    const { player, transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    const audio = player.querySelector("audio") as HTMLAudioElement;
    audio.currentTime = 3;
    audio.dispatchEvent(new Event("timeupdate"));
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    input.value = "";
    input.dispatchEvent(new Event("input"));
    expect(scroll).toHaveBeenCalled(); // back to the line being spoken
    const follow = transcript.querySelector(".cast-transcript__follow") as HTMLButtonElement;
    expect(follow.classList.contains("is-suspended")).toBe(false);
  });

  it("does not re-anchor on clear when follow is off", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    (transcript.querySelector(".cast-transcript__follow") as HTMLButtonElement).click(); // follow off
    const input = searchInput(transcript);
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    input.value = "";
    input.dispatchEvent(new Event("input"));
    expect(scroll).not.toHaveBeenCalled();
  });

  it("Escape clears the query, keeps focus in the input, and resumes follow", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const input = searchInput(transcript);
    input.focus();
    input.value = "world";
    input.dispatchEvent(new Event("input"));
    expect(transcript.querySelectorAll("mark").length).toBeGreaterThan(0);
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    expect(input.value).toBe("");
    expect(transcript.querySelectorAll("mark")).toHaveLength(0);
    expect(document.activeElement).toBe(input);
    const follow = transcript.querySelector(".cast-transcript__follow") as HTMLButtonElement;
    expect(follow.classList.contains("is-suspended")).toBe(false);
  });
});

describe("cast-transcript keyboard-navigable toggle", () => {
  function tabbableToggle(transcript: HTMLElement): HTMLButtonElement {
    return transcript.querySelector(".cast-transcript__tabpref") as HTMLButtonElement;
  }

  it("is a demoted icon-only secondary control in the tools row (no 'Tab cues' text)", () => {
    const { transcript } = mount(makePayload());
    const toggle = tabbableToggle(transcript);
    expect(toggle.tagName).toBe("BUTTON");
    expect(toggle.getAttribute("aria-label")).toBe("Keyboard-navigable cues");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(toggle.getAttribute("title")).toBeTruthy();
    // Demoted from a primary "Tab cues" text pill to an icon-only control.
    expect(toggle.textContent?.trim()).toBe("");
    expect(toggle.querySelector("svg")).not.toBeNull();
    expect(toggle.classList.contains("cast-transcript__iconpref")).toBe(true);
    expect(transcript.querySelector(".cast-panel__tools .cast-transcript__tabpref")).not.toBeNull();
  });

  it("flips tabindex and persists the preference", () => {
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const toggle = tabbableToggle(transcript);
    toggle.click();
    const cue = transcript.querySelector(".cast-transcript__cue") as HTMLButtonElement;
    expect(cue.tabIndex).toBe(0);
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(window.localStorage.getItem("cast-transcript-tabbable")).toBe("true");
  });

  it("restores tabbable cues from a persisted preference", () => {
    window.localStorage.setItem("cast-transcript-tabbable", "true");
    const { transcript } = mount(makePayload());
    openPanel(transcript);
    const cue = transcript.querySelector(".cast-transcript__cue") as HTMLButtonElement;
    expect(cue.tabIndex).toBe(0);
  });
});

describe("cast-transcript lazy fallback path", () => {
  const okFetch = () =>
    vi.fn(() =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ cues: CUES }),
      }),
    );

  it("does not fetch on mount while collapsed; fetches once on first open", async () => {
    const fetchMock = okFetch();
    vi.stubGlobal("fetch", fetchMock);
    const { transcript } = mount(makePayload({ transcript: { url: "/api/audios/5/player-transcript/" } }));
    // The button/panel renders, but nothing is fetched and no loading shows yet.
    expect(transcript.querySelector(".cast-transcript")).not.toBeNull();
    expect(transcript.querySelector(".cast-transcript__loading")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
    // First open triggers exactly one fetch and shows the loading state.
    openPanel(transcript);
    expect(transcript.querySelector(".cast-transcript__loading")).not.toBeNull();
    await vi.waitFor(() => expect(transcript.querySelectorAll(".cast-transcript__cue").length).toBe(3));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // Closing and reopening does not refetch.
    openPanel(transcript); // close
    openPanel(transcript); // open again
    expect(fetchMock).toHaveBeenCalledTimes(1);
    vi.unstubAllGlobals();
  });

  it("exposes a spinner + aria-busy while the lazy fetch is in flight, cleared on cues", async () => {
    let resolveFetch: (value: unknown) => void = () => {};
    const fetchMock = vi.fn(() => new Promise((resolve) => (resolveFetch = resolve)));
    vi.stubGlobal("fetch", fetchMock as unknown as typeof fetch);
    const { transcript } = mount(makePayload({ transcript: { url: "/api/audios/5/player-transcript/" } }));
    openPanel(transcript);
    const scroll = transcript.querySelector(".cast-panel__scroll") as HTMLElement;
    expect(scroll.getAttribute("aria-busy")).toBe("true");
    expect(transcript.querySelector(".cast-transcript__spinner")).not.toBeNull();
    resolveFetch({ ok: true, json: () => Promise.resolve({ cues: CUES }) });
    await vi.waitFor(() => expect(transcript.querySelectorAll(".cast-transcript__cue").length).toBe(3));
    expect(scroll.hasAttribute("aria-busy")).toBe(false);
    expect(transcript.querySelector(".cast-transcript__spinner")).toBeNull();
    vi.unstubAllGlobals();
  });

  it.each([true, false])("shows busy state in a view opened midflight (fetch ok: %s)", async (ok) => {
    let resolveFetch: (value: unknown) => void = () => {};
    const fetchMock = vi.fn(() => new Promise((resolve) => (resolveFetch = resolve)));
    vi.stubGlobal("fetch", fetchMock);
    const { player, transcript } = mount(makePayload({ transcript: { url: "/transcript" } }));
    openPanel(transcript);

    const lateView = document.createElement("cast-transcript");
    lateView.setAttribute("for", player.id);
    document.body.appendChild(lateView);
    openPanel(lateView);
    const scroll = lateView.querySelector(".cast-panel__scroll")!;
    expect(scroll.getAttribute("aria-busy")).toBe("true");
    expect(lateView.querySelector("[role='status'].cast-transcript__loading")?.textContent).toBe("Loading transcript…");
    expect(fetchMock).toHaveBeenCalledTimes(1);

    resolveFetch({ ok, json: () => Promise.resolve({ cues: CUES }) });
    await vi.waitFor(() => expect(scroll.hasAttribute("aria-busy")).toBe(false));
    expect(lateView.querySelector(".cast-transcript__spinner")).toBeNull();
    if (ok) {
      expect(lateView.querySelectorAll(".cast-transcript__cue")).toHaveLength(CUES.length);
    } else {
      expect(lateView.querySelector(".cast-transcript__loading")?.textContent).toBe("Transcript unavailable.");
    }
    expect(fetchMock).toHaveBeenCalledTimes(1);
    vi.unstubAllGlobals();
  });

  it("the transcript element never fetches itself (the player owns fetching)", async () => {
    const fetchMock = okFetch();
    vi.stubGlobal("fetch", fetchMock);
    // Mount the transcript WITHOUT a player; opening cannot resolve a controller,
    // so no fetch can originate from the transcript element.
    const script = document.createElement("script");
    script.type = "application/json";
    script.id = "cast-player-data-5";
    script.textContent = JSON.stringify(makePayload({ transcript: { url: "/x" } }));
    document.body.appendChild(script);
    const transcript = document.createElement("cast-transcript");
    transcript.setAttribute("for", "cast-player-5");
    document.body.appendChild(transcript);
    // No controller resolved -> the element rendered nothing and cannot fetch.
    expect(fetchMock).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("shows 'unavailable' on a failed fetch and retries on a later open", async () => {
    const fetchMock = vi.fn(() => Promise.resolve({ ok: false }));
    vi.stubGlobal("fetch", fetchMock as unknown as typeof fetch);
    const { transcript } = mount(makePayload({ transcript: { url: "/api/audios/5/player-transcript/" } }));
    openPanel(transcript);
    await vi.waitFor(() =>
      expect(transcript.querySelector(".cast-transcript__loading")?.textContent).toContain("unavailable"),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // The dead toolbar is hidden while the failure message shows.
    expect((transcript.querySelector(".cast-panel__tools") as HTMLElement).hidden).toBe(true);
    // A later open retries (transcriptFailed cleared loading without marking loaded).
    fetchMock.mockImplementation(() => Promise.resolve({ ok: true, json: () => Promise.resolve({ cues: CUES }) }));
    openPanel(transcript); // close
    openPanel(transcript); // open -> retry
    await vi.waitFor(() => expect(transcript.querySelectorAll(".cast-transcript__cue").length).toBe(3));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    // Cues arrived after the earlier failure: the tools row is usable again.
    expect((transcript.querySelector(".cast-panel__tools") as HTMLElement).hidden).toBe(false);
    vi.unstubAllGlobals();
  });

  it("shows a no-transcript message and hides the tools when the lazy fetch resolves to zero cues", async () => {
    // The staging bug: a transcript URL is advertised (file reference exists)
    // but the endpoint returns {"cues": []} (missing/empty stored file). The
    // panel must say so instead of showing a dead toolbar over an empty list.
    const fetchMock = vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({ cues: [] }) }));
    vi.stubGlobal("fetch", fetchMock as unknown as typeof fetch);
    const { transcript } = mount(makePayload({ transcript: { url: "/api/audios/5/player-transcript/" } }));
    openPanel(transcript);
    await vi.waitFor(() =>
      expect(transcript.querySelector(".cast-transcript__loading")?.textContent).toContain("No transcript"),
    );
    expect((transcript.querySelector(".cast-panel__tools") as HTMLElement).hidden).toBe(true);
    expect(transcript.querySelectorAll(".cast-transcript__cue").length).toBe(0);
    expect((transcript.querySelector(".cast-panel__scroll") as HTMLElement).hasAttribute("aria-busy")).toBe(false);
    vi.unstubAllGlobals();
  });

  it("always starts collapsed and does not fetch on connect (ignores stored open state)", () => {
    window.localStorage.setItem("cast-transcript-open", "true"); // stale pref must be ignored
    const fetchMock = okFetch();
    vi.stubGlobal("fetch", fetchMock);
    const { transcript } = mount(makePayload({ transcript: { url: "/api/audios/5/player-transcript/" } }));
    expect(transcript.querySelector(".cast-panel.is-open")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });
});

describe("cast-transcript late wiring", () => {
  it("resolves a controller that connects after the transcript (cast:player-ready)", () => {
    const { transcript } = mount(makePayload(), { transcriptFirst: true });
    openPanel(transcript);
    expect(transcript.querySelectorAll(".cast-transcript__cue")).toHaveLength(3);
  });
});

describe("cast-transcript + chapters accordion", () => {
  it("opening one panel closes the other (single open at a time)", () => {
    const payload = makePayload({
      chapters: [
        { start: 0, title: "Intro" },
        { start: 10, title: "Body" },
      ],
    });
    const { transcript } = mount(payload);
    const chapters = document.createElement("cast-chapters");
    chapters.setAttribute("for", "cast-player-5");
    chapters.setAttribute("data-mode", "list");
    document.body.appendChild(chapters);

    const tToggle = transcript.querySelector(".cast-panel__toggle") as HTMLButtonElement;
    const cToggle = chapters.querySelector(".cast-panel__toggle") as HTMLButtonElement;

    tToggle.click(); // open transcript
    expect(transcript.querySelector(".cast-panel.is-open")).not.toBeNull();

    cToggle.click(); // open chapters -> transcript collapses
    expect(chapters.querySelector(".cast-panel.is-open")).not.toBeNull();
    expect(transcript.querySelector(".cast-panel.is-open")).toBeNull();
  });
});


describe("transcript DOM API", () => {
  it("preserves native scrolling methods", () => {
    const transcript = document.createElement("cast-transcript");
    document.body.appendChild(transcript);
    expect(Object.hasOwn(transcript, "scroll")).toBe(false);
    expect(transcript.scroll).toBe(HTMLElement.prototype.scroll);
    expect(transcript.scrollIntoView).toBe(HTMLElement.prototype.scrollIntoView);
  });
});

it.each([
  ["İx x", "x", ["x", "x"]],
  ["before İx after", "İx", ["İx"]],
  ["İx", "i", ["İ"]],
  ["İx", "\u0307", ["İ"]],
  ["İ😀e\u0301 x😀", "😀", ["😀", "😀"]],
  ["İ e\u0301", "e\u0301", ["e\u0301"]],
  ["ΟΣ", "ος", ["ΟΣ"]],
])("preserves original Unicode while marking %s / %s", (text, query, expected) => {
  const {transcript} = mount(makePayload({transcript: {cues: [{start: 0, end: 1, speaker: "", text: text as string}]}}));
  openPanel(transcript);
  const input = transcript.querySelector<HTMLInputElement>(".cast-transcript__search-input")!;
  input.value = query as string; input.dispatchEvent(new Event("input"));
  const span = transcript.querySelector(".cast-transcript__text")!;
  expect(span.textContent).toBe(text);
  expect(Array.from(span.querySelectorAll("mark"), (mark) => mark.textContent)).toEqual(expected);
  expect(span.querySelector("script")).toBeNull();
});
