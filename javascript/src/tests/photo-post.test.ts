import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { addArrayBuffer, FakeRequest, running, settled } from "./photo-mock";

const scripts = ["photo-upload", "photo-post"].map((name) =>
  readFileSync(resolve(`../src/cast/static/cast/js/wagtail/${name}.js`), "utf8"),
);
/* The page itself, without the tags of Django. Of alternatives both are there, and the scripts take the first. */
const template = readFileSync(resolve("../src/cast/templates/cast/photos/post.html"), "utf8")
  .split("{% block content %}")[1]
  .replace("{% csrf_token %}", '<input type="hidden" name="csrfmiddlewaretoken" value="token">')
  .replace("{{ blogs.0.can_publish|yesno:'true,false' }}", "true")
  .replace("{{ blogs.0.id|stringformat:'d' }}", "5")
  .replace(/\{%.*?%\}|\{#.*?#\}|\{\{.*?\}\}/g, "");
const names = Array.from(readFileSync(resolve("../src/cast/views/photos.py"), "utf8").matchAll(/^ {8}"(\w+)": _\(/gm));
const texts = Object.fromEntries(names.map(([, name]) => [name, name]));

const part = (name: string) => document.querySelector<HTMLInputElement>(`[data-photos-${name}]`)!;
const send = vi.fn();
const bodies = () => send.mock.calls.map(([, options]) => JSON.parse(options.body));
const answer = (status: number, content: object | string) => ({
  status, text: async () => (typeof content === "string" ? content : JSON.stringify(content)),
});
async function choose(...files: string[]) {
  const list = files.map((name, index) => new File([name], name, { lastModified: index + 1 }));
  Object.defineProperty(part("input"), "files", { value: list, configurable: true });
  part("input").dispatchEvent(new Event("change"));
  await settled();
  await settled();
}
async function upload(status = 201) {
  while (running().length) {
    const request = running()[0];
    request.aborted = !status;
    request.answer(status, status ? { id: FakeRequest.all.indexOf(request) + 1 } : "");
    await settled();
  }
}
function edit(name: string, value: string) {
  part(name).value = value;
  part(name).dispatchEvent(new Event("input", { bubbles: true }));
}

const tiles = () => Array.from(document.querySelectorAll<HTMLElement>(".cast-photos__tile"));
const removeFirst = () => tiles()[0].querySelector("button")!.click();
const LOST = () => Promise.reject(new TypeError("offline"));

describe("the page that posts photos", () => {
  let listeners: [string, EventListener][] = [];
  /* Without an argument this is the same page, loaded again in the same tab. */
  function open(account = "7") {
    listeners.forEach(([name, listener]) => window.removeEventListener(name, listener));
    listeners = [];
    const options = {
      texts, account, upload_url: "/upload/", page_url: "/page/", post_url: "/post/", remove_url: "/remove/",
    };
    document.body.innerHTML = template + '<script type="application/json" id="cast-photos-options"></script>';
    document.getElementById("cast-photos-options")!.textContent = JSON.stringify(options);
    scripts.forEach((script) => new Function(script)());
  }
  const leave = () => window.dispatchEvent(new Event("pagehide"));
  beforeEach(() => {
    addArrayBuffer();
    FakeRequest.all = [];
    sessionStorage.clear();
    send.mockReset().mockReturnValue(new Promise(() => {}));
    vi.stubGlobal("XMLHttpRequest", FakeRequest);
    vi.stubGlobal("fetch", send);
    Element.prototype.scrollIntoView = () => {};
    const add = window.addEventListener.bind(window);
    vi.spyOn(window, "addEventListener").mockImplementation(((name: string, listener: EventListener) => {
      listeners.push([name, listener]);
      add(name, listener);
    }) as typeof window.addEventListener);
    open();
  });
  afterEach(() => {
    listeners.forEach(([name, listener]) => window.removeEventListener(name, listener));
    listeners = [];
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("publishes as soon as the last photo has arrived", async () => {
    await choose("a.jpg", "b.jpg", "c.jpg");
    edit("title", "Today");
    part("publish").click();
    expect(part("wait-text").textContent).toBe("publish_later");
    expect(send).not.toHaveBeenCalled();
    await upload();
    expect(bodies()).toEqual([expect.objectContaining({ parent: 5, title: "Today", photos: [1, 2, 3], publish: true })]);
    expect(part("title").readOnly).toBe(true);
  });

  it("leaves the text of the buttons alone while photos upload, or Safari would drop the click", async () => {
    await choose("a.jpg", "b.jpg");
    const shown = [part("publish"), part("draft"), part("picker")].map((element) => element.firstChild);
    running()[0].upload.dispatchEvent(new ProgressEvent("progress", { loaded: 1, total: 2 }));
    [part("publish"), part("draft"), part("picker")].forEach((element, index) => {
      expect(element.firstChild).toBe(shown[index]);
    });
  });

  it("does not forget photos that it is still reading", async () => {
    const reading = choose("a.jpg");
    part("draft").click();
    expect(part("notice").hidden).toBe(true);
    await reading;
    await upload();
    expect(bodies()).toEqual([expect.objectContaining({ photos: [1], publish: false })]);
  });

  it("shows what was confirmed until the last photo has arrived, and lets nobody change it", async () => {
    await choose("a.jpg", "b.jpg");
    edit("text", "Confirmed");
    part("publish").click();
    expect([part("title"), part("text")].map((field) => field.readOnly)).toEqual([true, true]);
    expect([part("input").disabled, part("blog").disabled, part("wait").hidden]).toEqual([true, true, false]);
    removeFirst();
    await choose("c.jpg");
    document.getElementById("cast-photos")!.dispatchEvent(
      Object.assign(new Event("drop"), { dataTransfer: { files: [new File(["d"], "d.jpg")] } }),
    );
    await upload();
    expect(tiles()).toHaveLength(2);
    expect(bodies()).toEqual([expect.objectContaining({ text: "Confirmed", photos: [1, 2] })]);
  });

  it("stays open for changes on request, and the photos go on", async () => {
    await choose("a.jpg");
    part("publish").click();
    part("cancel").click();
    expect([part("text").readOnly, part("input").disabled, part("publish").hidden]).toEqual([false, false, false]);
    edit("text", "Better");
    await upload();
    expect(tiles()[0].dataset.state).toBe("done");
    expect(send).not.toHaveBeenCalled();
    part("draft").click();
    expect(bodies()).toEqual([expect.objectContaining({ text: "Better", publish: false })]);
  });

  it("does not publish words that somebody got into the text after all", async () => {
    await choose("a.jpg");
    edit("text", "Confirmed");
    part("publish").click();
    part("text").dispatchEvent(new Event("input", { bubbles: true }));  // the end of a word, nothing new
    expect(part("wait").hidden).toBe(false);
    edit("text", "Confirmed. And half a sen");
    expect([part("wait").hidden, part("publish").hidden]).toEqual([true, false]);
    await upload();
    expect(send).not.toHaveBeenCalled();
  });

  it("does not add photos to a post that was confirmed without them", async () => {
    await choose("a.jpg", "b.jpg");
    running()[0].answer(400, { errors: { file: [{ message: "Broken." }] } });
    await settled();
    vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
    await upload();
    await choose("c.jpg");
    await upload(0);
    send.mockImplementationOnce(LOST);
    part("publish").click();
    await settled();
    expect([part("notice").textContent, part("retry").hidden]).toEqual(["unclear", true]);
    const requests = FakeRequest.all.length;
    window.dispatchEvent(new Event("online"));
    await settled();
    expect(FakeRequest.all).toHaveLength(requests);
    expect(bodies()).toHaveLength(2);
    expect(bodies()[1]).toEqual(bodies()[0]);
    expect(bodies()[0].photos).toHaveLength(1);
  });

  it("goes on with photos and post when the network is back", async () => {
    vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
    await choose("a.jpg");
    part("publish").click();
    await upload(0);
    expect(part("notice").textContent).toBe("interrupted");
    expect(part("publish").hidden).toBe(false);
    window.dispatchEvent(new Event("online"));
    expect(part("wait-text").textContent).toBe("publish_later");
    await upload();
    expect(bodies()).toEqual([expect.objectContaining({ photos: [2], publish: true })]);
  });

  it("does not publish by itself what somebody has changed since", async () => {
    vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
    await choose("a.jpg");
    part("publish").click();
    await upload(0);
    expect(part("text").readOnly).toBe(false);
    edit("text", "Half a sen");
    window.dispatchEvent(new Event("online"));
    await upload();
    expect(send).not.toHaveBeenCalled();
    expect(part("notice").hidden).toBe(true);
  });

  it("changes nothing while nobody knows whether the post exists, not even after a logout", async () => {
    await choose("a.jpg");
    await upload();
    send.mockRejectedValueOnce(new TypeError("offline"));
    part("publish").click();
    await settled();
    expect(part("notice").textContent).toBe("unclear");
    send.mockResolvedValue(answer(403, "<h1>Log in</h1>"));
    part("publish").click();
    await settled();
    expect(part("notice").textContent).toBe("logged_out");
    expect(part("title").readOnly && part("input").disabled).toBe(true);
    // An answer that proves that there is no post
    send.mockResolvedValue(answer(400, { errors: { title: [{ message: "Too long." }] } }));
    part("publish").click();
    await settled();
    expect(part("notice").textContent).toBe("Too long.");
    expect(part("title").readOnly || part("input").disabled).toBe(false);
    const keys = () => send.mock.calls.filter(([url]) => url === "/post/").map(([, { body }]) => JSON.parse(body).key);
    expect(keys()).toHaveLength(3);
    expect(new Set(keys()).size).toBe(1);
    // What is confirmed now is something new.
    part("publish").click();
    expect(new Set(keys()).size).toBe(2);
  });

  it("may still publish what was saved as a draft without an answer", async () => {
    await choose("a.jpg");
    await upload();
    send.mockImplementationOnce(LOST);
    part("draft").click();
    await settled();
    part("publish").click();
    const [draft, published] = bodies();
    expect(published).toEqual({ ...draft, publish: true });
  });

  it("offers to try again when the server does not answer at all", async () => {
    await choose("a.jpg");
    await upload();
    vi.useFakeTimers();
    send.mockImplementation((_url, { signal }) => new Promise((_, refuse) => {
      signal.addEventListener("abort", () => refuse(signal.reason));
    }));
    part("publish").click();
    await vi.advanceTimersByTimeAsync(59000);
    expect([part("publish").hidden, part("wait-text").textContent]).toEqual([true, "sending"]);
    await vi.advanceTimersByTimeAsync(2000);
    expect([part("publish").hidden, part("notice").textContent]).toEqual([false, "unclear"]);
    part("publish").click();
    expect(bodies()[1]).toEqual(bodies()[0]);
  });

  it("stops when somebody else has logged in, and keeps what was written", async () => {
    await choose("a.jpg");
    await upload();
    edit("text", "A day out");
    send.mockResolvedValue(answer(409, { code: "other_account", detail: "Another account." }));
    part("publish").click();
    await settled();
    expect(bodies()[0].account).toBe("7");
    expect([part("notice").textContent, part("text").value, tiles().length]).toEqual(["other_account", "A day out", 1]);
    // After the first account has logged in again
    send.mockImplementationOnce(LOST);
    part("publish").click();
    await settled();
    part("publish").click();
    await settled();
    expect([part("notice").textContent, part("text").readOnly]).toEqual(["other_account", true]);
    expect(bodies()[2]).toEqual(bodies()[1]);
  });

  it("says so when a photo was not removed because somebody else has logged in", async () => {
    await choose("a.jpg");
    await upload();
    send.mockResolvedValue(answer(409, { code: "other_account" }));
    removeFirst();
    await settled();
    expect(part("notice").textContent).toBe("other_account");
  });

  describe("loaded again", () => {
    it("starts empty the first time and after a post", async () => {
      expect(part("restart").hidden).toBe(true);
      vi.spyOn(console, "error").mockImplementation(() => {});  // jsdom goes nowhere
      await choose("a.jpg");
      await upload();
      send.mockResolvedValue(answer(201, { url: "/done/" }));
      part("publish").click();
      await settled();
      leave();
      open();
      expect([part("restart").hidden, tiles().length]).toEqual([true, 0]);
    });

    it("has the text and the photos in their order, and asks for those that did not arrive", async () => {
      await choose("a.jpg", "b.jpg", "c.jpg");
      edit("title", "Today");
      edit("text", "A day out");
      const [first, second] = running();
      second.answer(201, { id: 22 });
      await settled();
      part("publish").click();
      leave();
      open();
      expect([part("title").value, part("text").value, part("restart").hidden]).toEqual(["Today", "A day out", false]);
      expect(tiles().map((tile) => tile.dataset.state)).toEqual(["failed", "done", "failed"]);
      expect(part("reasons").textContent).toBe("a.jpg, c.jpg lost");
      expect(part("retry").hidden).toBe(true);
      await settled();
      expect(bodies()).toEqual([]);  // Nothing goes on by itself.

      FakeRequest.all = [];
      await choose("a.jpg", "b.jpg", "c.jpg");
      expect(tiles().map((tile) => tile.querySelector(".cast-photos__name")!.textContent)).toEqual(
        ["a.jpg", "b.jpg", "c.jpg"],
      );
      expect(FakeRequest.all).toHaveLength(2);
      expect(running()[0].body.get("key")).toBe(first.body.get("key"));  // The server may have it.
      await upload();
      part("publish").click();
      expect(bodies()[0].photos).toEqual([1, 22, 2]);
    });

    it("repeats exactly what was sent, and nothing else", async () => {
      await choose("a.jpg", "b.jpg");
      await upload();
      edit("text", "Confirmed");
      part("publish").click();
      leave();
      open();
      expect([part("notice").textContent, part("text").readOnly, part("input").disabled]).toEqual(["unclear", true, true]);
      part("publish").click();
      expect(bodies()[1]).toEqual(bodies()[0]);
    });

    it("shows nothing to another account, and keeps it for the first", async () => {
      edit("text", "A day out");
      leave();
      open("8");
      expect([part("text").value, part("restart").hidden]).toEqual(["", true]);
      leave();
      open("7");
      expect(part("text").value).toBe("A day out");
    });

    it("can start over", async () => {
      vi.spyOn(console, "error").mockImplementation(() => {});
      edit("text", "A day out");
      leave();
      open();
      const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
      part("discard").click();
      leave();
      open();
      expect(part("text").value).toBe("A day out");
      part("discard").click();
      leave();
      open();
      expect(part("text").value).toBe("");
      expect(confirm).toHaveBeenCalledWith("discard");
    });

    it("says before starting over that the post may exist", async () => {
      await choose("a.jpg");
      await upload();
      send.mockImplementationOnce(LOST);
      part("publish").click();
      expect(part("restart").hidden).toBe(true);
      await settled();
      // The way out of an order that fails again and again. The page was not loaded again, so it does not say so.
      expect([part("restart").hidden, part("restored").hidden]).toEqual([false, true]);
      leave();
      open();
      expect([part("restart").hidden, part("restored").hidden]).toEqual([false, false]);
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
      part("discard").click();
      expect(confirm).toHaveBeenCalledWith("discard_unclear");
      part("publish").click();
      expect(part("restart").hidden).toBe(true);
    });

    it("asks for a photo that is no longer in the library, because the file is gone, too", async () => {
      await choose("a.jpg", "b.jpg");
      await upload();
      const key = FakeRequest.all[0].body.get("key");
      leave();
      open();
      send.mockResolvedValue(answer(400, { errors: { "photos.0": [{ message: "Gone." }] } }));
      part("publish").click();
      await settled();
      expect([part("reasons").textContent, part("retry").hidden]).toEqual(["a.jpg Gone.", true]);
      FakeRequest.all = [];
      await choose("a.jpg");
      expect(FakeRequest.all).toHaveLength(1);
      expect(FakeRequest.all[0].body.get("key")).not.toBe(key);
    });

    it("does without the pictures if the browser has no room for them, and without all if it has none", () => {
      const set = vi.spyOn(Object.getPrototypeOf(sessionStorage), "setItem").mockImplementation(() => { throw new Error("full"); });
      edit("text", "A day out");
      leave();
      expect(set).toHaveBeenCalledTimes(2);
      vi.spyOn(Object.getPrototypeOf(sessionStorage), "getItem").mockImplementation(() => { throw new Error("forbidden"); });
      open();
      expect(part("restart").hidden).toBe(true);
    });
  });

  it("uploads a photo again that somebody deleted from the library", async () => {
    await choose("a.jpg", "b.jpg");
    await upload();
    send.mockResolvedValue(answer(400, { errors: { "photos.1": [{ message: "Gone." }] } }));
    part("publish").click();
    await settled();
    expect(part("reasons").textContent).toBe("b.jpg Gone.");
    part("retry").click();
    await upload();
    const keys = FakeRequest.all.map((request) => request.body.get("key"));
    expect(new Set(keys).size).toBe(3);
  });

  it("takes a photo out again, on the server as well", async () => {
    await choose("a.jpg", "b.jpg");
    await upload();
    document.querySelector<HTMLButtonElement>(".cast-photos__tile button")!.click();
    expect(send.mock.calls[0][0]).toBe("/remove/");
    expect(bodies()[0]).toEqual({ account: "7", key: FakeRequest.all[0].body.get("key") });
    expect(document.querySelectorAll(".cast-photos__tile")).toHaveLength(1);
  });
});
