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

describe("the page that posts photos", () => {
  let listeners: [string, EventListener][] = [];
  beforeEach(() => {
    addArrayBuffer();
    FakeRequest.all = [];
    send.mockReset().mockReturnValue(new Promise(() => {}));
    vi.stubGlobal("XMLHttpRequest", FakeRequest);
    vi.stubGlobal("fetch", send);
    Element.prototype.scrollIntoView = () => {};
    const add = window.addEventListener.bind(window);
    vi.spyOn(window, "addEventListener").mockImplementation(((name: string, listener: EventListener) => {
      listeners.push([name, listener]);
      add(name, listener);
    }) as typeof window.addEventListener);
    const options = { texts, upload_url: "/upload/", page_url: "/page/", post_url: "/post/", remove_url: "/remove/" };
    document.body.innerHTML = template + '<script type="application/json" id="cast-photos-options"></script>';
    document.getElementById("cast-photos-options")!.textContent = JSON.stringify(options);
    scripts.forEach((script) => new Function(script)());
  });
  afterEach(() => {
    listeners.forEach(([name, listener]) => window.removeEventListener(name, listener));
    listeners = [];
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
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

  it("does not forget photos that it is still reading", async () => {
    const reading = choose("a.jpg");
    part("draft").click();
    expect(part("notice").hidden).toBe(true);
    await reading;
    await upload();
    expect(bodies()).toEqual([expect.objectContaining({ photos: [1], publish: false })]);
  });

  it("shows the buttons again when all photos were taken out in the meantime", async () => {
    await choose("a.jpg");
    part("publish").click();
    document.querySelector<HTMLButtonElement>(".cast-photos__tile button")!.click();
    expect(part("notice").textContent).toBe("choose_first");
    expect([part("publish").hidden, part("wait").hidden]).toEqual([false, true]);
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
    const posts = send.mock.calls.filter(([, options]) => options.body).map(([, options]) => JSON.parse(options.body));
    expect(new Set(posts.map((body) => body.key)).size).toBe(1);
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
    expect(bodies()[0]).toEqual({ key: FakeRequest.all[0].body.get("key") });
    expect(document.querySelectorAll(".cast-photos__tile")).toHaveLength(1);
  });
});
