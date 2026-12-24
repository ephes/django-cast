import { beforeEach, describe, expect, it, vi } from "vitest";

import "@/audio/custom-player";
import "@/audio/podlove-player";
import { _clearRegistry } from "@/audio/player-registry";
import { ENGLISH_TEXTS } from "@/audio/texts";
import type { AudioController } from "@/audio/audio-controller";
import { installMediaMock, installSyncRaf } from "./media-mock";

// Every text becomes its key in brackets, so a text that ignores `data-texts` stands out.
const MARKED = Object.fromEntries(
  Object.entries(ENGLISH_TEXTS).map(([key, text]) => [key, `[${key}${(text.match(/%\(\w+\)s/g) ?? []).join("")}]`]),
);

function mount(texts: string | null, overrides = {}) {
  const payload = {
    audioId: 1, title: "", subtitle: "", duration: 3661, poster: "",
    sources: [{ type: "audio/mp4", src: "/a.m4a" }],
    chapters: [{ start: 0, title: "" }],
    transcript: { cues: [{ start: 0, end: 2, speaker: "", text: "42 42" }, { start: 2, end: 4, speaker: "", text: "42" }] },
    ...overrides,
  };
  const script = document.createElement("script");
  script.type = "application/json";
  script.id = "data";
  script.textContent = JSON.stringify(payload);
  const player = document.createElement("cast-audio-player") as HTMLElement & { controller: AudioController };
  player.id = "player";
  player.setAttribute("data-payload", "data");
  if (texts !== null) player.setAttribute("data-texts", texts);
  const [transcript, chapters] = ["cast-transcript", "cast-chapters"].map((tag) => {
    const panel = document.createElement(tag);
    panel.setAttribute("for", "player");
    return panel;
  });
  document.body.append(script, transcript, player, chapters);
  return { player, transcript, chapters };
}

// The visible and the spoken texts below an element.
function textsOf(root: Element): string[] {
  const found: string[] = [];
  for (const element of [root, ...root.querySelectorAll("*")]) {
    if (element.tagName === "SCRIPT") continue;
    for (const name of ["aria-label", "aria-valuetext", "title", "placeholder"]) {
      found.push(element.getAttribute(name) ?? "");
    }
    for (const node of element.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) found.push(node.textContent ?? "");
    }
  }
  return found;
}

function search(transcript: Element, query: string): void {
  const input = transcript.querySelector("input") as HTMLInputElement;
  input.value = query;
  input.dispatchEvent(new Event("input"));
}

beforeEach(() => {
  document.body.innerHTML = "";
  _clearRegistry();
  installMediaMock();
  installSyncRaf();
});

describe("player texts", () => {
  it("shows no text that is missing in data-texts", async () => {
    const seen = new Set<string>();
    const collect = () => textsOf(document.body).forEach((text) => seen.add(text));

    const { player, transcript } = mount(JSON.stringify(MARKED));
    const audio = player.querySelector("audio") as HTMLAudioElement;
    collect();
    (transcript.querySelector(".cast-panel__toggle") as HTMLButtonElement).click();
    search(transcript, "42");
    collect();
    search(transcript, "42 42");
    collect();
    (player.querySelector(".cast-player__play") as HTMLButtonElement).click();
    collect();
    for (const type of ["waiting", "playing", "error"]) {
      audio.dispatchEvent(new Event(type));
      collect();
    }
    (player.querySelector(".cast-player__play") as HTMLButtonElement).click();
    player.controller.pause();
    collect();
    for (const seconds of [0, 7322]) {
      audio.currentTime = seconds;
      audio.dispatchEvent(new Event("timeupdate"));
      collect();
    }

    const time = player.querySelector(".cast-share__time") as HTMLInputElement;
    time.value = "x";
    time.dispatchEvent(new Event("input"));
    seen.add(time.validationMessage);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: async () => {} } });
    (player.querySelector(".cast-share__copy") as HTMLButtonElement).click();
    await vi.waitFor(() => {
      collect();
      expect([...seen].join()).toContain("[copied]");
    });

    document.body.innerHTML = "";
    _clearRegistry();
    vi.stubGlobal("fetch", () => new Promise(() => {}));
    const lazy = mount(JSON.stringify(MARKED), { duration: null, transcript: { url: "/cues" } });
    (lazy.transcript.querySelector(".cast-panel__toggle") as HTMLButtonElement).click();
    collect();
    lazy.player.controller.transcriptFailed();
    collect();
    lazy.player.controller.setCues([]);
    collect();
    vi.unstubAllGlobals();

    document.body.innerHTML = "";
    _clearRegistry();
    mount(JSON.stringify(MARKED), { sources: [] });
    collect();

    const all = [...seen].join("\n");
    expect(Object.keys(MARKED).filter((key) => !all.includes(`[${key}`))).toEqual([]);
    expect([...seen].filter((text) => /[a-z]{2}/i.test(text.replace(/\[[^\]]*\]/g, "")))).toEqual([]);
  });

  it.each([null, "{", '{"transcript": "Transkript"}'])("falls back to English for %s", (texts) => {
    const { chapters } = mount(texts);
    expect(chapters.querySelector(".cast-panel__toggle")?.textContent).toBe("Chapters");
  });

  it("shows the texts of the page in the Podlove loader", () => {
    const element = document.createElement("podlove-player");
    element.setAttribute("data-load-mode", "click");
    element.setAttribute("data-url", "/audio/1/");
    element.setAttribute("data-texts", '{"load": "Player laden", "missingEmbed": "Kein Skript"}');
    document.body.appendChild(element);
    const button = element.querySelector("button") as HTMLButtonElement;
    expect(button.textContent).toBe("Player laden");
    expect(button.getAttribute("aria-label")).toBe("Load audio player");
    (element as any).initializePlayer();
    expect(element.querySelector("[role=alert]")?.textContent).toBe("Kein Skript");
  });
});
