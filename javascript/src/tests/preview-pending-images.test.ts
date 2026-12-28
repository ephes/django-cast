import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const MARKER = "#cast-pending";
const FAILED = "#cast-failed";
const SCRIPT =
  `<script data-cast-pending="${MARKER}" data-cast-failed="${FAILED}"` +
  ' data-waiting="waiting" data-gave-up="gave up" data-broken="broken"></script>';

function picture(name: string): string {
  return `<a href="${name}" class="photo"><picture><source srcset="${name} 100w"><img src="${name}"></picture></a>`;
}

function respond(html: string, ok = true) {
  return { ok, text: async () => html };
}

const pending = picture(`/small.jpg${MARKER}`);
const fetchMock = vi.fn();
const reload = vi.fn();

async function load(html: string) {
  document.body.innerHTML = html + SCRIPT;
  vi.resetModules();
  await import("../../../src/cast/static/cast/js/preview-pending-images.js");
}

function notice(): string | undefined {
  return document.querySelector('[role="status"]')?.textContent ?? undefined;
}

describe("preview-pending-images", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("location", { href: "http://localhost/preview/?mode=", reload });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    fetchMock.mockReset();
    reload.mockReset();
    document.body.innerHTML = "";
  });

  it("takes over each picture as soon as it is ready and keeps the rest of the page", async () => {
    await load(picture("/done.jpg") + pending + pending);
    const elements = Array.from(document.querySelectorAll("picture"));
    fetchMock.mockResolvedValueOnce(respond(picture("/done.jpg") + picture("/a.jpg") + pending + SCRIPT));
    await vi.advanceTimersByTimeAsync(1000);

    expect(fetchMock).toHaveBeenCalledWith("http://localhost/preview/?mode=", { credentials: "same-origin" });
    expect(Array.from(document.images).map((image) => image.getAttribute("src"))).toEqual([
      "/done.jpg",
      "/a.jpg",
      `/small.jpg${MARKER}`,
    ]);
    expect(document.querySelectorAll("a")[1].getAttribute("href")).toBe("/a.jpg");
    expect(notice()).toBe("waiting");

    fetchMock.mockResolvedValueOnce(respond(picture("/done.jpg") + picture("/a.jpg") + picture("/b.jpg")));
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.body.innerHTML.replace(SCRIPT, "")).not.toContain(MARKER);
    expect(Array.from(document.querySelectorAll("picture"))).toEqual(elements);
    expect(notice()).toBeUndefined();
    expect(reload).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("ignores pictures that scripts of the page add later", async () => {
    await load(pending);
    document.body.insertAdjacentHTML("afterbegin", "<picture class='modal'></picture>");
    fetchMock.mockResolvedValue(respond(picture("/a.jpg")));
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.images[0].getAttribute("src")).toBe("/a.jpg");
  });

  it("compares with what the server sent, not with what scripts of the page made of it", async () => {
    await load(picture("/done.jpg?signed=1") + pending + pending);
    document.images[0].alt = "copied into the modal by the gallery";
    fetchMock.mockResolvedValueOnce(respond(picture("/done.jpg?signed=2") + picture("/a.jpg?signed=2") + pending + SCRIPT));
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.images[1].getAttribute("src")).toBe("/a.jpg?signed=2");

    fetchMock.mockResolvedValueOnce(
      respond(picture("/done.jpg?signed=3") + picture("/a.jpg?signed=3") + picture("/b.jpg?signed=3")),
    );
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.images[2].getAttribute("src")).toBe("/b.jpg?signed=3");
    expect(reload).not.toHaveBeenCalled();
  });

  it("leaves the modal of a gallery alone", async () => {
    const empty = "data:image/gif;base64,R0lGOD";
    const modal = `<a href="/small.jpg${MARKER}"><picture class="modal"><img alt="" src="${empty}"></picture></a>`;
    await load(pending + pending + modal);
    // The gallery copies the image that was clicked into its modal.
    document.images[2].setAttribute("src", `/small.jpg${MARKER}`);
    fetchMock.mockResolvedValueOnce(respond(picture("/a.jpg") + pending + modal + SCRIPT));
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.images[2].getAttribute("src")).toBe(`/small.jpg${MARKER}`);

    fetchMock.mockResolvedValueOnce(respond(picture("/a.jpg") + picture("/b.jpg") + modal.replace(MARKER, "")));
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.images[1].getAttribute("src")).toBe("/b.jpg");
    expect(reload).not.toHaveBeenCalled();
    expect(notice()).toBeUndefined();
  });

  it("reloads once when only some images are in a picture", async () => {
    await load(`${pending}<img alt="" src="/small.jpg${MARKER}">`);
    fetchMock.mockResolvedValueOnce(respond(`${picture("/a.jpg")}<img alt="" src="/small.jpg${MARKER}">${SCRIPT}`));
    await vi.advanceTimersByTimeAsync(1000);
    expect(reload).not.toHaveBeenCalled();
    fetchMock.mockResolvedValueOnce(respond(`${picture("/a.jpg")}<img alt="" src="/b.jpg">`));
    await vi.advanceTimersByTimeAsync(1000);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("marks a broken image of a theme without picture elements", async () => {
    await load(`<img src="/done.jpg"><img src="/broken.jpg${FAILED}">`);
    expect(Array.from(document.images).map((image) => image.style.outline !== "")).toEqual([false, true]);
  });

  it("tries again after an error", async () => {
    await load(pending);
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    fetchMock.mockResolvedValueOnce(respond("server error", false));
    fetchMock.mockResolvedValueOnce(respond(picture("/a.jpg")));
    await vi.advanceTimersByTimeAsync(3000);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(document.images[0].getAttribute("src")).toBe("/a.jpg");
    expect(reload).not.toHaveBeenCalled();
  });

  const old = picture("/old.jpg");
  it.each([
    ["removed", old + pending, pending, picture("/a.jpg")],
    ["added", pending, pending + pending, picture("/a.jpg") + picture("/b.jpg")],
    ["moved", old + pending, pending + old, picture("/a.jpg") + old],
  ])("reloads once everything is ready if an image was %s in another tab", async (_change, before, during, after) => {
    await load(before);
    fetchMock.mockResolvedValueOnce(respond(during + SCRIPT));
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.body.innerHTML).toContain(before);
    expect(reload).not.toHaveBeenCalled();

    fetchMock.mockResolvedValueOnce(respond(after));
    await vi.advanceTimersByTimeAsync(1000);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("reloads a theme that shows images without picture elements", async () => {
    await load(`<img src="/small.jpg${MARKER}">`);
    fetchMock.mockResolvedValueOnce(respond('<img src="/a.jpg">'));
    await vi.advanceTimersByTimeAsync(1000);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("marks an image that could not be scaled without asking the server", async () => {
    await load(picture("/done.jpg") + picture(`/broken.jpg${FAILED}`));
    expect(notice()).toBe("broken");
    expect(Array.from(document.images).map((image) => image.style.outline !== "")).toEqual([false, true]);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("names a broken image once the others are ready", async () => {
    await load(pending + pending);
    fetchMock.mockResolvedValueOnce(respond(picture("/a.jpg") + picture(`/broken.jpg${FAILED}`) + SCRIPT));
    await vi.advanceTimersByTimeAsync(1000);
    expect(notice()).toBe("broken");
    expect(document.images[1].style.outline).not.toBe("");
  });

  it("polls a slow server less often", async () => {
    await load(pending);
    fetchMock.mockImplementation(
      () => new Promise((resolve) => setTimeout(() => resolve(respond(pending + SCRIPT)), 2000)),
    );
    await vi.advanceTimersByTimeAsync(1000 + 2000 + 7900);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(200);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("gives up when nothing happens for ten minutes", async () => {
    await load(pending);
    fetchMock.mockResolvedValue(respond(pending + SCRIPT));
    await vi.advanceTimersByTimeAsync(11 * 60 * 1000);
    expect(notice()).toBe("gave up");
    const calls = fetchMock.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock).toHaveBeenCalledTimes(calls);
  });
});
