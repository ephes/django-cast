import { beforeEach, describe, expect, it, vi } from "vitest";

import "@/audio/custom-player";
import { _clearRegistry } from "@/audio/player-registry";
import type { PlayerPayload } from "@/audio/types";
import { installMediaMock, installSyncRaf } from "./media-mock";

function makePayload(overrides: Partial<PlayerPayload> = {}): PlayerPayload {
  return {
    audioId: 7,
    title: "Episode",
    subtitle: "",
    duration: 60,
    poster: "",
    sources: [{ type: "audio/mp4", src: "/a.m4a" }],
    chapters: [],
    transcript: { cues: [] },
    ...overrides,
  };
}

function mountPlayer(payload: PlayerPayload, id = "cast-player-7") {
  const dataId = `cast-player-data-${payload.audioId}`;
  const script = document.createElement("script");
  script.type = "application/json";
  script.id = dataId;
  script.textContent = JSON.stringify(payload);
  document.body.appendChild(script);

  const player = document.createElement("cast-audio-player");
  player.id = id;
  player.setAttribute("data-payload", dataId);
  document.body.appendChild(player);
  return player as HTMLElement & {
    controller?: import("@/audio/audio-controller").AudioController;
    currentTime: number;
    duration: number | null;
    getShareState(): { currentTime: number; duration: number | null; audioId: number };
  };
}

function audioOf(player: HTMLElement): HTMLAudioElement {
  return player.querySelector("audio") as HTMLAudioElement;
}

beforeEach(() => {
  document.body.innerHTML = "";
  _clearRegistry();
  installMediaMock();
  installSyncRaf();
  vi.useRealTimers();
});

describe("cast-audio-player transport", () => {
  it("uses preload=none and the first source", () => {
    const sources = [{ type: "audio/mp4", src: "/a.m4a" }, { type: "audio/mpeg", src: "/a.mp3" }];
    const player = mountPlayer(makePayload({ sources }));
    const audio = audioOf(player);
    expect(audio.preload).toBe("none");
    expect(audio.getAttribute("src")).toBe("/a.m4a");
  });

  it("toggles play/pause label and state", () => {
    const player = mountPlayer(makePayload());
    const button = player.querySelector(".cast-player__play") as HTMLButtonElement;
    expect(button.getAttribute("aria-label")).toBe("Play");
    button.click();
    expect(button.getAttribute("aria-label")).toBe("Pause");
    button.click();
    expect(button.getAttribute("aria-label")).toBe("Play");
  });

  it("range input calls seek and shows elapsed + remaining, with no aria-live on time", () => {
    const player = mountPlayer(makePayload({ duration: 75 }));
    const range = player.querySelector(".cast-player__seek") as HTMLInputElement;
    const elapsed = player.querySelector(".cast-player__time") as HTMLOutputElement;
    const remaining = player.querySelector(".cast-player__remaining") as HTMLOutputElement;
    expect(range.max).toBe("75");
    expect(elapsed.hasAttribute("aria-live")).toBe(false);
    expect(remaining.hasAttribute("aria-live")).toBe(false);
    range.value = "65";
    range.dispatchEvent(new Event("input"));
    expect(audioOf(player).currentTime).toBe(65);
    expect(elapsed.textContent).toBe("1:05");
    expect(remaining.textContent).toBe("-0:10");
    expect(range.getAttribute("aria-valuetext")).toContain("of");
  });

  it("formats hours as h:mm:ss for elapsed and remaining", () => {
    const player = mountPlayer(makePayload({ duration: 3725 }));
    const elapsed = player.querySelector(".cast-player__time") as HTMLOutputElement;
    const remaining = player.querySelector(".cast-player__remaining") as HTMLOutputElement;
    expect(elapsed.textContent).toBe("0:00");
    expect(remaining.textContent).toBe("-1:02:05");
  });

  it("duration-unknown disables the range and shows --:-- remaining, then fills on durationchange", () => {
    const player = mountPlayer(makePayload({ duration: null }));
    const range = player.querySelector(".cast-player__seek") as HTMLInputElement;
    const elapsed = player.querySelector(".cast-player__time") as HTMLOutputElement;
    const remaining = player.querySelector(".cast-player__remaining") as HTMLOutputElement;
    expect(range.disabled).toBe(true);
    expect(range.max).toBe("0");
    expect(range.getAttribute("aria-valuetext")).toBe("duration unknown");
    expect(elapsed.textContent).toBe("0:00");
    expect(remaining.textContent).toBe("--:--");

    const audio = audioOf(player);
    Object.defineProperty(audio, "duration", { configurable: true, value: 90 });
    audio.dispatchEvent(new Event("durationchange"));
    expect(range.disabled).toBe(false);
    expect(range.max).toBe("90");
    expect(remaining.textContent).toBe("-1:30");
  });

  it("clamps remaining time to zero past the end", () => {
    const player = mountPlayer(makePayload({ duration: 75 }));
    const audio = audioOf(player);
    audio.currentTime = 80; // past the end
    audio.dispatchEvent(new Event("timeupdate"));
    const remaining = player.querySelector(".cast-player__remaining") as HTMLOutputElement;
    expect(remaining.textContent).toBe("-0:00");
  });

  it("does not hijack Space from interactive controls (e.g. the share button)", () => {
    const player = mountPlayer(makePayload({ duration: 100 }));
    const play = player.querySelector(".cast-player__play") as HTMLButtonElement;
    const share = player.querySelector(".cast-player__share") as HTMLButtonElement;
    expect(play.getAttribute("aria-label")).toBe("Play");
    // Space originating from the share button must NOT toggle playback (it should
    // activate the button natively) — so the play state stays unchanged.
    share.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true }));
    expect(play.getAttribute("aria-label")).toBe("Play");
  });

  it("renders a keyboard-shortcuts button with a popover (not a raw <details>)", () => {
    const player = mountPlayer(makePayload());
    const button = player.querySelector(".cast-player__shortcuts-btn") as HTMLButtonElement;
    expect(button).not.toBeNull();
    expect(button.getAttribute("aria-label")).toBe("Keyboard shortcuts");
    const popover = player.querySelector("#" + button.getAttribute("popovertarget")) as HTMLElement;
    expect(popover).not.toBeNull();
    expect(popover.hasAttribute("popover")).toBe(true);
    expect(popover.textContent).toContain("play / pause");
    expect(player.querySelector("details.cast-player__shortcuts")).toBeNull();
  });

  it.each([
    { top: 100, bottom: 140, style: { top: "648px", bottom: "auto", right: "24px" } },
    { top: 700, bottom: 740, style: { top: "auto", bottom: "-424px", right: "24px" } },
  ])("opens the shortcuts next to their button at $top", ({ top, bottom, style }) => {
    const player = mountPlayer(makePayload());
    const button = player.querySelector(".cast-player__shortcuts-btn") as HTMLButtonElement;
    const popover = document.getElementById(button.getAttribute("popovertarget")!) as HTMLElement;
    Object.assign(popover, { togglePopover: vi.fn() });
    vi.spyOn(document.documentElement, "clientWidth", "get").mockReturnValue(1024);
    vi.spyOn(document.documentElement, "clientHeight", "get").mockReturnValue(768);
    vi.spyOn(window, "scrollY", "get").mockReturnValue(500);
    vi.spyOn(button, "getBoundingClientRect").mockReturnValue({ top, bottom, right: 1000 } as DOMRect);

    button.click();

    expect(popover.style).toMatchObject(style);
    expect(popover.hasAttribute("data-open")).toBe(false);
    vi.restoreAllMocks();
  });

  it("no-sources renders a disabled state with an unavailable message", () => {
    const player = mountPlayer(makePayload({ sources: [] }));
    const button = player.querySelector(".cast-player__play") as HTMLButtonElement;
    const range = player.querySelector(".cast-player__seek") as HTMLInputElement;
    expect(button.disabled).toBe(true);
    expect(range.disabled).toBe(true);
    expect(player.querySelector(".cast-player__unavailable")).not.toBeNull();
  });

  it("keyboard shortcuts toggle and seek when the player has focus", () => {
    const player = mountPlayer(makePayload({ duration: 100 }));
    const audio = audioOf(player);
    audio.currentTime = 20;
    player.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audio.currentTime).toBe(25);
    player.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }));
    expect(audio.currentTime).toBe(20);
    player.dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true }));
    expect(audio.currentTime).toBe(0);
    player.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true }));
    expect(audio.currentTime).toBe(100);
    const button = player.querySelector(".cast-player__play") as HTMLButtonElement;
    player.dispatchEvent(new KeyboardEvent("keydown", { key: "k", bubbles: true }));
    expect(button.getAttribute("aria-label")).toBe("Pause");
  });

  it("keyboard shortcuts are page-global: a keydown on the body acts on the player", () => {
    const player = mountPlayer(makePayload({ duration: 100 }));
    const audio = audioOf(player);
    const button = player.querySelector(".cast-player__play") as HTMLButtonElement;
    // Focus is NOT on the player (it sits on the body) — the reader is scrolling
    // the transcript. The shortcut must still act on the only/active player.
    audio.currentTime = 30;
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audio.currentTime).toBe(35);
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true }));
    expect(button.getAttribute("aria-label")).toBe("Pause");
  });

  it("multiple players: global shortcuts stay inert until one is engaged, then route to it", () => {
    const a = mountPlayer(makePayload({ audioId: 7, duration: 100 }), "cast-player-a");
    const b = mountPlayer(makePayload({ audioId: 8, duration: 100 }), "cast-player-b");
    const audioA = audioOf(a);
    const audioB = audioOf(b);
    audioA.currentTime = 10;
    audioB.currentTime = 20;
    // No player engaged yet: a body keypress is ambiguous and must move neither.
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audioA.currentTime).toBe(10);
    expect(audioB.currentTime).toBe(20);
    // Engaging player B (clicking its play) makes it the page-global target.
    (b.querySelector(".cast-player__play") as HTMLButtonElement).click();
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audioA.currentTime).toBe(10);
    expect(audioB.currentTime).toBe(25);
  });

  it("multiple players: a keyboard shortcut on one player makes it the page-global target", () => {
    const a = mountPlayer(makePayload({ audioId: 7, duration: 100 }), "cast-player-a");
    const b = mountPlayer(makePayload({ audioId: 8, duration: 100 }), "cast-player-b");
    const audioA = audioOf(a);
    const audioB = audioOf(b);
    audioA.currentTime = 10;
    audioB.currentTime = 50;
    // A shortcut delivered to player A specifically (focus inside A) engages it.
    a.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audioA.currentTime).toBe(15);
    // A later body keypress now targets A, the last engaged player — not B.
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audioA.currentTime).toBe(20);
    expect(audioB.currentTime).toBe(50);
  });

  it("multiple players: a transcript/chapter navigation (even while playing) makes it the global target", () => {
    const a = mountPlayer(makePayload({ audioId: 7, duration: 100 }), "cast-player-a");
    const b = mountPlayer(
      makePayload({
        audioId: 8,
        duration: 100,
        transcript: { cues: [{ start: 60, end: 65, speaker: "", text: "x" }] },
      }),
      "cast-player-b",
    );
    const audioA = audioOf(a);
    const audioB = audioOf(b);
    // Engage A first so it is the active player.
    (a.querySelector(".cast-player__play") as HTMLButtonElement).click();
    audioA.currentTime = 10;
    // Navigate a cue in B (what a transcript-line click does via seekToCue).
    // Even with no "play" event — B may already be playing — this hands the
    // page-global target to B.
    b.controller?.seekToCue(0);
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audioB.currentTime).toBeCloseTo(65.01); // 60 + epsilon, then +5
    expect(audioA.currentTime).toBe(10);
  });

  it("multiple players: a low-level seek (the initial ?t= deep-link) does NOT mark a player active", () => {
    const a = mountPlayer(makePayload({ audioId: 7, duration: 100 }), "cast-player-a");
    const b = mountPlayer(makePayload({ audioId: 8, duration: 100 }), "cast-player-b");
    const audioA = audioOf(a);
    const audioB = audioOf(b);
    audioA.currentTime = 10;
    audioB.currentTime = 50;
    // applyStartAt() seeks via the low-level seek() during page setup; that must
    // not count as engagement, so with two players and none engaged a body
    // keypress stays inert rather than acting on whichever player deep-linked.
    b.controller?.seek(70);
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audioA.currentTime).toBe(10);
    expect(audioB.currentTime).toBe(70); // only the deep-link seek, no shortcut
  });

  it("does not hijack modified shortcut keys (browser/OS navigation)", () => {
    const player = mountPlayer(makePayload({ duration: 100 }));
    const audio = audioOf(player);
    audio.currentTime = 50;
    // Cmd/Ctrl/Alt/Shift + an arrow is a browser/OS nav chord — leave it alone.
    const event = new KeyboardEvent("keydown", {
      key: "ArrowLeft",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    document.body.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
    expect(audio.currentTime).toBe(50);
  });

  it("does not hijack keys while typing in a page input outside the player", () => {
    const player = mountPlayer(makePayload({ duration: 100 }));
    const audio = audioOf(player);
    audio.currentTime = 40;
    const input = document.createElement("input");
    document.body.appendChild(input);
    const event = new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true, cancelable: true });
    input.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
    expect(audio.currentTime).toBe(40);
  });

  it("is focusable and the play button moves focus to it so shortcuts are reachable", () => {
    const player = mountPlayer(makePayload({ duration: 100 }));
    expect(player.tabIndex).toBe(0);
    expect(player.getAttribute("aria-keyshortcuts")).toContain("Space");
    const play = player.querySelector(".cast-player__play") as HTMLButtonElement;
    play.click();
    expect(document.activeElement).toBe(player);
    // With the player focused, a player shortcut now acts on it.
    const audio = audioOf(player);
    audio.currentTime = 10;
    player.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(audio.currentTime).toBe(15);
  });

  it("does not make the disabled (no-sources) player focusable", () => {
    const player = mountPlayer(makePayload({ sources: [] }));
    expect(player.hasAttribute("tabindex")).toBe(false);
  });

  it("does not intercept arrows when the range is focused", () => {
    const player = mountPlayer(makePayload({ duration: 100 }));
    const range = player.querySelector(".cast-player__seek") as HTMLInputElement;
    const audio = audioOf(player);
    audio.currentTime = 20;
    const event = new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true, cancelable: true });
    Object.defineProperty(event, "target", { value: range });
    player.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
    expect(audio.currentTime).toBe(20);
  });
});

describe("cast-audio-player public API", () => {
  it("exposes read-only getters and getShareState", () => {
    const player = mountPlayer(makePayload({ duration: 60 }));
    audioOf(player).currentTime = 12;
    expect(player.currentTime).toBe(12);
    expect(player.duration).toBe(60);
    expect(player.getShareState()).toEqual({ currentTime: 12, duration: 60, audioId: 7 });
  });

  it("emits a throttled, bubbling, composed cast:timeupdate (~250ms)", () => {
    vi.useFakeTimers();
    vi.setSystemTime(0);
    installSyncRaf(); // useFakeTimers re-fakes rAF; keep it synchronous
    const player = mountPlayer(makePayload({ duration: 100 }));
    const events: number[] = [];
    document.addEventListener("cast:timeupdate", (e) => events.push((e as CustomEvent).detail.currentTime));
    const audio = audioOf(player);

    audio.currentTime = 1;
    audio.dispatchEvent(new Event("timeupdate")); // first fires immediately
    expect(events).toEqual([1]);

    audio.currentTime = 2;
    audio.dispatchEvent(new Event("timeupdate")); // throttled
    expect(events).toEqual([1]);

    vi.advanceTimersByTime(250);
    expect(events.length).toBe(2);
    vi.useRealTimers();
  });
});

describe("cast-audio-player lifecycle", () => {
  it("registers and destroys the controller across disconnect", () => {
    const player = mountPlayer(makePayload());
    expect(player.controller).toBeDefined();
    player.remove();
    expect(player.controller).toBeUndefined();
  });

  it("warns and last-wins on duplicate id", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const first = mountPlayer(makePayload(), "cast-player-7");
    const firstController = first.controller;
    const second = mountPlayer(makePayload(), "cast-player-7");
    expect(warn).toHaveBeenCalled();
    expect(second.controller).not.toBe(firstController);
    warn.mockRestore();
  });
});

describe("cast-audio-player lazy transcript hydration", () => {
  it("does not fetch on connect; fetches once when requestTranscript() is called", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ cues: [{ start: 0, end: 1, speaker: "", text: "late" }] }),
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const player = mountPlayer(makePayload({ transcript: { url: "/api/audios/7/player-transcript/" } }));
    // No eager fetch on connect (revision 4).
    expect(fetchMock).not.toHaveBeenCalled();
    expect(player.controller?.hasTranscript).toBe(true);
    expect(player.controller?.transcriptLoaded).toBe(false);
    // The player is the sole fetcher; it fetches exactly once when asked.
    player.controller?.requestTranscript();
    await vi.waitFor(() => expect(player.controller?.getCues().length).toBe(1));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(player.controller?.transcriptLoaded).toBe(true);
    vi.unstubAllGlobals();
  });

  it("calls transcriptFailed (no cues, retry allowed) when the fetch is not ok", async () => {
    const fetchMock = vi.fn(() => Promise.resolve({ ok: false }));
    vi.stubGlobal("fetch", fetchMock as unknown as typeof fetch);
    const player = mountPlayer(makePayload({ transcript: { url: "/api/audios/7/player-transcript/" } }));
    const errors: string[] = [];
    player.controller?.addEventListener("transcripterror", () => errors.push("err"));
    player.controller?.requestTranscript();
    await vi.waitFor(() => expect(errors).toEqual(["err"]));
    expect(player.controller?.transcriptLoaded).toBe(false);
    expect(player.controller?.transcriptLoading).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    vi.unstubAllGlobals();
  });
});

describe("cast-audio-player share with timestamp", () => {
  it("opens a share dialog prefilled with the current time and a ?t= link", () => {
    const player = mountPlayer(makePayload({ duration: 600 }));
    const audio = audioOf(player);
    audio.currentTime = 125; // 2:05
    const share = player.querySelector(".cast-player__share") as HTMLButtonElement;
    const dialog = player.querySelector("dialog.cast-share") as HTMLDialogElement;
    // the dialog has an accessible name via aria-labelledby -> the Share heading
    const labelledby = dialog.getAttribute("aria-labelledby");
    expect(labelledby).toBeTruthy();
    expect(dialog.querySelector(`#${labelledby}`)?.textContent).toBe("Share");
    share.click();
    expect(dialog.hasAttribute("open")).toBe(true); // jsdom has no showModal -> open fallback
    const time = dialog.querySelector(".cast-share__time") as HTMLInputElement;
    const url = dialog.querySelector(".cast-share__url") as HTMLInputElement;
    expect(time.value).toBe("2:05");
    expect(url.value).toContain("t=125");

    // Close mirrors the open fallback (jsdom has no showModal/close -> open attr).
    const close = dialog.querySelector(".cast-share__close") as HTMLButtonElement;
    close.click();
    expect(dialog.hasAttribute("open")).toBe(false);
  });

  it("round-trips a four-digit minute position through the share dialog", () => {
    const originalUrl = window.location.href;
    try {
      window.history.replaceState(null, "", "/episode/");
      const payload = makePayload({ duration: 70000, permalink: "/episode/" });
      const player = mountPlayer(payload);
      audioOf(player).currentTime = 60005;
      player.querySelector<HTMLButtonElement>(".cast-player__share")!.click();
      const time = player.querySelector<HTMLInputElement>(".cast-share__time")!;
      const url = player.querySelector<HTMLInputElement>(".cast-share__url")!;
      expect(time.value).toBe("1000:05");
      expect(time.checkValidity()).toBe(true);
      const sharedUrl = new URL(url.value);
      expect(sharedUrl.searchParams.get("t")).toBe("60005");

      time.value = "999999999999999:59";
      time.dispatchEvent(new Event("input"));
      expect(new URL(url.value).searchParams.has("t")).toBe(false);
      expect(time.checkValidity()).toBe(false);

      player.remove();
      window.history.replaceState(null, "", sharedUrl);
      expect(audioOf(mountPlayer(payload)).currentTime).toBe(60005);
    } finally {
      window.history.replaceState(null, "", originalUrl);
    }
  });

  it.each(["missing", "rejected", "fulfilled"])("handles a %s clipboard write", async (outcome) => {
    const previousClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = outcome === "rejected" ? vi.fn().mockRejectedValue(new Error("Denied")) : vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: outcome === "missing" ? undefined : { writeText }, configurable: true,
    });
    try {
      const player = mountPlayer(makePayload());
      player.querySelector<HTMLButtonElement>(".cast-player__share")!.click();
      const url = player.querySelector<HTMLInputElement>(".cast-share__url")!;
      const copy = player.querySelector<HTMLButtonElement>(".cast-share__copy")!;
      copy.click();
      await Promise.resolve();
      if (outcome === "fulfilled") {
        expect(writeText).toHaveBeenCalledWith(url.value);
        expect(copy.textContent).toBe("Copied!");
      } else {
        expect(document.activeElement).toBe(url);
        expect([url.selectionStart, url.selectionEnd]).toEqual([0, url.value.length]);
        expect(copy.textContent).toBe("Copy");
      }
    } finally {
      if (previousClipboard) Object.defineProperty(navigator, "clipboard", previousClipboard);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("no share button in the disabled (no-sources) state", () => {
    const player = mountPlayer(makePayload({ sources: [] }));
    expect(player.querySelector(".cast-player__share")).toBeNull();
  });
});

describe("cast-audio-player transport-share opt-out", () => {
  function mountWithShare(share: string | null) {
    const payload = makePayload({ duration: 600 });
    const dataId = `cast-player-data-${payload.audioId}`;
    const script = document.createElement("script");
    script.type = "application/json";
    script.id = dataId;
    script.textContent = JSON.stringify(payload);
    document.body.appendChild(script);
    const player = document.createElement("cast-audio-player");
    player.id = "cast-player-7";
    player.setAttribute("data-payload", dataId);
    if (share !== null) {
      player.setAttribute("data-share", share);
    }
    document.body.appendChild(player);
    return player as HTMLElement & {
      getShareState(): { currentTime: number; duration: number | null; audioId: number };
    };
  }

  it('suppresses the in-transport share button and dialog when data-share="none"', () => {
    const player = mountWithShare("none");
    expect(player.querySelector(".cast-player__share")).toBeNull();
    expect(player.querySelector("dialog.cast-share")).toBeNull();
    // The other transport affordances still render.
    expect(player.querySelector(".cast-player__play")).not.toBeNull();
    expect(player.querySelector(".cast-player__shortcuts-btn")).not.toBeNull();
  });

  it("keeps the read-only getShareState() API working with the button suppressed", () => {
    const player = mountWithShare("none");
    (player.querySelector("audio") as HTMLAudioElement).currentTime = 21;
    expect(player.getShareState()).toEqual({ currentTime: 21, duration: 600, audioId: 7 });
  });

  it("renders the in-transport share button by default (no data-share attribute)", () => {
    const player = mountWithShare(null);
    expect(player.querySelector(".cast-player__share")).not.toBeNull();
    expect(player.querySelector("dialog.cast-share")).not.toBeNull();
  });
});

describe("cast-audio-player ?t= deep link", () => {
  it("seeks to the ?t= seconds on load", () => {
    window.history.replaceState({}, "", "/?t=42");
    const player = mountPlayer(makePayload({ duration: 600, permalink: window.location.origin + "/" }));
    expect(audioOf(player).currentTime).toBe(42);
    window.history.replaceState({}, "", "/");
  });
});

describe("transcript request ownership and validation", () => {
  const cue = (text = "new") => ({start: 0.25, end: 0.75, speaker: "Synthetic", text});
  const answer = (text = "new") => ({ok: true, json: async () => ({cues: [cue(text)]})}) as Response;
  const settle = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };

  it.each([false, true])("isolates reconnect from an old completion, rejection=%s", async (rejectOld) => {
    let oldResolve!: (response: Response) => void;
    let oldReject!: (reason: Error) => void;
    let newResolve!: (response: Response) => void;
    const oldResponse = new Promise<Response>((resolve, reject) => {oldResolve = resolve; oldReject = reject;});
    const newResponse = new Promise<Response>((resolve) => {newResolve = resolve;});
    const fetchMock = vi.fn().mockReturnValueOnce(oldResponse).mockReturnValueOnce(newResponse);
    vi.stubGlobal("fetch", fetchMock);
    const player = mountPlayer(makePayload({transcript: {url: "/old"}}));
    const old = player.controller!;
    old.requestTranscript();
    player.remove();
    document.getElementById("cast-player-data-7")!.textContent = JSON.stringify(makePayload({transcript: {url: "/new"}}));
    document.body.appendChild(player);
    const current = player.controller!;
    expect(current).not.toBe(old);
    current.requestTranscript();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true);
    if (rejectOld) oldReject(new Error("old failure")); else oldResolve(answer("old"));
    await settle();
    expect(current.getCues()).toEqual([]);
    expect(current.transcriptLoading).toBe(true);
    current.requestTranscript();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    newResolve(answer()); await settle();
    expect(current.getCues()).toEqual([cue()]);
    expect(current.transcriptLoaded).toBe(true);
    vi.unstubAllGlobals();
  });

  it.each([null, 7, {}, {start: 0, end: 1, text: "missing speaker"},
    {start: 0, end: 1, speaker: 3, text: "bad speaker"}, {start: 0, end: 1, speaker: "", text: null},
    {start: NaN, end: 1, speaker: "", text: "nan"}, {start: 0, end: Infinity, speaker: "", text: "infinite"},
    {start: -1, end: 1, speaker: "", text: "negative"}, {start: 2, end: 1, speaker: "", text: "reversed"},
    {start: 1, end: 1, speaker: "", text: "empty range"}])("rejects malformed cues atomically: %j", async (invalid) => {
    const fetchMock = vi.fn().mockResolvedValueOnce({ok: true, json: async () => ({cues: [cue(), invalid]})})
      .mockResolvedValue(answer());
    vi.stubGlobal("fetch", fetchMock);
    const player = mountPlayer(makePayload({transcript: {url: "/synthetic"}}));
    const errors = vi.fn(); player.controller!.addEventListener("transcripterror", errors);
    player.controller!.requestTranscript(); await settle();
    expect(errors).toHaveBeenCalledTimes(1);
    expect(player.controller!.transcriptLoading).toBe(false);
    expect(player.controller!.transcriptLoaded).toBe(false);
    expect(player.controller!.getCues()).toEqual([]);
    player.controller!.requestTranscript(); await settle();
    expect(player.controller!.getCues()).toEqual([cue()]);
    player.controller!.seekToCue(0);
    expect(audioOf(player).currentTime).toBe(0.26);
    vi.unstubAllGlobals();
  });

  it.each(["headers", "body"])("bounds transcript %s, then retries without an old timer failing the new request", async (phase) => {
    vi.useFakeTimers();
    try {
      const never = new Promise<Response>(() => {});
      const fetchMock = vi.fn().mockReturnValueOnce(phase === "headers" ? never : Promise.resolve({ok: true, json: () => never}))
        .mockResolvedValue(answer());
      vi.stubGlobal("fetch", fetchMock);
      const player = mountPlayer(makePayload({transcript: {url: "/synthetic"}}));
      const errors = vi.fn(); player.controller!.addEventListener("transcripterror", errors);
      player.controller!.requestTranscript(); await vi.advanceTimersByTimeAsync(15000);
      expect(errors).toHaveBeenCalledTimes(1);
      expect(player.controller!.transcriptLoading).toBe(false);
      expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true);
      player.controller!.requestTranscript(); await vi.advanceTimersByTimeAsync(0);
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(player.controller!.getCues()).toEqual([cue()]);
      await vi.advanceTimersByTimeAsync(15000);
      expect(errors).toHaveBeenCalledTimes(1);
    } finally { vi.clearAllTimers(); vi.useRealTimers(); vi.unstubAllGlobals(); }
  });
});

describe("accessible playback recovery", () => {
  it.each(["button", "controller"])("announces a rejected %s play and clears it on successful retry", async (trigger) => {
    const player = mountPlayer(makePayload());
    const audio = audioOf(player);
    vi.spyOn(audio, "play").mockRejectedValueOnce(new DOMException("synthetic private details", "NotAllowedError"));
    const button = player.querySelector<HTMLButtonElement>(".cast-player__play")!;
    if (trigger === "button") button.click(); else await player.controller!.play();
    await Promise.resolve(); await Promise.resolve();
    const status = player.querySelector('[role="status"]')!;
    expect(status.textContent).toContain("Playback failed");
    expect(status.textContent).not.toContain("synthetic private details");
    expect(button.disabled).toBe(false);
    expect(button.getAttribute("aria-label")).toBe("Play");
    button.click(); await Promise.resolve();
    expect(status.textContent).toBe("Playing");
  });

  it("announces media errors but keeps an interrupted play silent", async () => {
    const player = mountPlayer(makePayload()); const audio = audioOf(player);
    vi.spyOn(audio, "play").mockRejectedValueOnce(new DOMException("interrupted", "AbortError"));
    await player.controller!.play();
    const status = player.querySelector('[role="status"]')!;
    expect(status.textContent).toBe("");
    audio.dispatchEvent(new Event("error"));
    expect(status.textContent).toContain("Playback failed");
    audio.dispatchEvent(new Event("playing"));
    expect(status.textContent).toBe("Playing");
  });
});

it("retains playback failure through a queued native pause until playback resumes", async () => {
  const player = mountPlayer(makePayload());
  const audio = audioOf(player);
  await player.controller!.play();
  expect(audio.paused).toBe(false);
  vi.spyOn(audio, "pause").mockImplementation(() => {
    queueMicrotask(() => audio.dispatchEvent(new Event("pause")));
  });
  audio.dispatchEvent(new Event("error"));
  const status = player.querySelector('[role="status"]')!;
  expect(status.textContent).toContain("Playback failed");
  await Promise.resolve();
  expect(status.textContent).toContain("Playback failed");
  audio.dispatchEvent(new Event("waiting"));
  expect(status.textContent).toContain("Playback failed");
  audio.dispatchEvent(new Event("playing"));
  expect(status.textContent).toBe("Playing");
  audio.dispatchEvent(new Event("pause"));
  expect(status.textContent).toBe("Paused");
  player.remove();
  await Promise.resolve();
});

it.each(["summary", "prevented", "composing", "media"])("retains %s keyboard ownership before player routing", (owner) => {
  const player = mountPlayer(makePayload()); const audio = audioOf(player);
  audio.currentTime = 10;
  let target: HTMLElement = document.body;
  if (owner === "summary") {
    const details = document.createElement("details"); details.innerHTML = "<summary><span>Disclosure</span></summary>";
    document.body.appendChild(details); target = details.querySelector("span")!;
  } else if (owner === "media") {
    target = document.createElement("video"); target.setAttribute("controls", ""); document.body.appendChild(target);
  }
  for (const key of [" ", "ArrowRight"]) {
    const event = new KeyboardEvent("keydown", {key, bubbles: true, cancelable: true, isComposing: owner === "composing"});
    if (owner === "prevented") event.preventDefault();
    target.dispatchEvent(event);
  }
  expect(audio.paused).toBe(true); expect(audio.currentTime).toBe(10);
  document.body.dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowRight", bubbles: true}));
  expect(audio.currentTime).toBe(15);
  document.body.dispatchEvent(new KeyboardEvent("keydown", {key: " ", bubbles: true}));
  expect(audio.paused).toBe(false);
});


it("seeks distinct fractional chapter boundaries without rounding", () => {
  const player = mountPlayer(makePayload({duration: 200, chapters: [{start: 60.1, title: "First"}, {start: 60.9, title: "Second"}]}));
  player.controller!.seekToChapter(0);
  expect(audioOf(player).currentTime).toBe(60.1);
  expect(player.controller!.currentChapterIndex).toBe(0);
  player.controller!.seekToChapter(1);
  expect(audioOf(player).currentTime).toBe(60.9);
  expect(player.controller!.currentChapterIndex).toBe(1);
});

describe("playing-post URL identity", () => {
  const sharedUrl = (player: HTMLElement) => {
    (player.querySelector(".cast-player__share") as HTMLButtonElement).click();
    return player.querySelector<HTMLInputElement>('.cast-share__url')!;
  };
  it("shares episode A after history navigates to B, with and without timestamp", () => {
    const previousClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const copy = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {value: {writeText: copy}, configurable: true});
    try {
      window.history.replaceState({}, "", "/episode-a/");
      const player = mountPlayer(makePayload({permalink: window.location.origin + "/episode-a/"}));
      audioOf(player).currentTime = 12;
      window.history.replaceState({}, "", "/episode-b/?t=99");
      const input = sharedUrl(player);
      expect(new URL(input.value).pathname).toBe("/episode-a/");
      expect(new URL(input.value).searchParams.get("t")).toBe("12");
      (player.querySelector(".cast-share__copy") as HTMLButtonElement).click();
      expect(copy).toHaveBeenLastCalledWith(input.value);
      const toggle = player.querySelector<HTMLInputElement>('.cast-share__start input') || player.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
      toggle.checked = false; toggle.dispatchEvent(new Event("change"));
      expect(new URL(input.value).pathname).toBe("/episode-a/");
      expect(new URL(input.value).searchParams.has("t")).toBe(false);
      (player.querySelector(".cast-share__copy") as HTMLButtonElement).click();
      expect(copy).toHaveBeenLastCalledWith(input.value);
    } finally {
      window.history.replaceState({}, "", "/");
      if (previousClipboard) Object.defineProperty(navigator, "clipboard", previousClipboard);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it.each([undefined, "javascript:alert(1)", "data:text/html,test", "https://["])("captures a connection-time share fallback for %s", (permalink) => {
    try {
      window.history.replaceState({}, "", "/connection/");
      const player = mountPlayer(makePayload({permalink}));
      window.history.replaceState({}, "", "/later/");
      expect(new URL(sharedUrl(player).value).pathname).toBe("/connection/");
    } finally { window.history.replaceState({}, "", "/"); }
  });

  it("applies deep links only to the matching source across overview cards and reconnects", () => {
    try {
      const origin = window.location.origin;
      window.history.replaceState({}, "", "/episode-a/?t=42");
      const a = mountPlayer(makePayload({permalink: origin + "/episode-a/"}));
      expect(audioOf(a).currentTime).toBe(42);
      const b = mountPlayer(makePayload({audioId: 8, permalink: origin + "/episode-b/"}), "player-b");
      expect(audioOf(b).currentTime).toBe(0);
      b.controller!.seekToChapter(0); // no chapter means no implicit URL seek
      b.remove();
      window.history.replaceState({}, "", "/episode-b/?t=17");
      document.body.appendChild(b);
      expect(b.currentTime).toBe(17);
      window.history.replaceState({}, "", "/overview/?t=120");
      const overview = mountPlayer(makePayload({audioId: 9, permalink: origin + "/episode-b/"}), "overview-b");
      expect(overview.currentTime).toBe(0);
      const legacy = mountPlayer(makePayload({audioId: 10, permalink: undefined}), "legacy");
      expect(legacy.currentTime).toBe(0);
    } finally { window.history.replaceState({}, "", "/"); }
  });

  it("requires identifying permalink query parameters and seeks once after metadata", () => {
    try {
      const origin = window.location.origin;
      window.history.replaceState({}, "", "/listen/?episode=b&t=11");
      const wrong = mountPlayer(makePayload({permalink: origin + "/listen/?episode=a"}));
      expect(wrong.currentTime).toBe(0);
      const matching = mountPlayer(makePayload({audioId: 8, duration: null, permalink: origin + "/listen/?episode=b"}), "matching");
      const audio = audioOf(matching);
      expect(matching.currentTime).toBe(0);
      Object.defineProperty(audio, "duration", {value: 100, configurable: true});
      audio.dispatchEvent(new Event("durationchange"));
      expect(matching.currentTime).toBe(11);
      matching.controller!.seek(25);
      audio.dispatchEvent(new Event("durationchange"));
      expect(matching.currentTime).toBe(25);
    } finally { window.history.replaceState({}, "", "/"); }
  });
});
