import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { addArrayBuffer, FakeRequest, running, settled } from "./photo-mock";

const script = readFileSync(resolve("../src/cast/static/cast/js/wagtail/photo-upload.js"), "utf8");

type Item = {
  file: File; key: string; state: string; progress: number; tries: number;
  id?: number; error?: string; loggedOut?: boolean;
};
type Uploader = {
  items: Item[]; pending: Item[]; pause: number; token: string;
  add(files: File[]): Promise<Item[]>; retry(): void; remove(item: Item): void;
  post(url: string, data: object): Promise<{ status: number; answer: any }>;
};
type Api = {
  Uploader: new (options: object) => Uploader;
  counted(texts: Record<string, string>, name: string, count: number): string;
  messages(answer: object): string; takenAt(file: File): Promise<number | null>; uuid(): string;
};

const texts = {
  other_account: "other account", network: "network", server: "server", forbidden: "forbidden", logged_out: "logged out",
  chosen: "%s photos", chosen_one: "1 photo",
};
let api: Api;

function file(name: string, lastModified = 0, content: BlobPart = name) {
  return new File([content], name, { type: "image/jpeg", lastModified });
}
/* A TIFF with the date of recording, as it stands in a photo. */
function exif(date: string, little: boolean, fraction = "", offset = "") {
  const view = new DataView(new ArrayBuffer(120));
  const ascii = (at: number, text: string) => [...text].forEach((c, i) => view.setUint8(at + i, c.charCodeAt(0)));
  const start = 10;
  ascii(4, "Exif");
  ascii(start, little ? "II" : "MM");
  view.setUint16(start + 2, 42, little);
  view.setUint32(start + 4, 8, little);
  view.setUint16(start + 8, 1, little);
  view.setUint16(start + 10, 0x8769, little);
  view.setUint32(start + 18, 26, little);
  view.setUint16(start + 26, 3, little);
  view.setUint16(start + 28, 0x9003, little);
  view.setUint32(start + 32, 20, little);
  view.setUint32(start + 36, 70, little);
  view.setUint16(start + 40, 0x9291, little);
  view.setUint32(start + 44, 4, little);
  ascii(start + 48, fraction);
  view.setUint16(start + 52, 0x9011, little);
  view.setUint32(start + 56, offset.length, little);
  view.setUint32(start + 60, 92, little);
  ascii(start + 70, date);
  ascii(start + 92, offset);
  return view.buffer;
}
function create(options = {}) {
  return new api.Uploader({
    upload_url: "/upload/", page_url: "/page/", texts, token: "old", data: () => ({ collection: 3 }),
    onChange: () => {}, ...options,
  });
}
const states = (uploader: Uploader) => uploader.items.map((item) => item.state);

describe("uploads of many photos", () => {
  beforeAll(() => {
    addArrayBuffer();
    new Function(script)();
    api = (window as any).castPhotos;
  });
  beforeEach(() => {
    FakeRequest.all = [];
    vi.stubGlobal("XMLHttpRequest", FakeRequest);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("reads when a photo was taken, in both byte orders", async () => {
    const expected = new Date(2026, 11, 1, 10, 5, 7).getTime();
    expect(await api.takenAt(file("a.jpg", 1, exif("2026:12:01 10:05:07", true)))).toBe(expected);
    expect(await api.takenAt(file("a.jpg", 1, exif("2026:12:01 10:05:07", false)))).toBe(expected);
    // Digits after the point: 045 is earlier than 123.
    expect(await api.takenAt(file("a.jpg", 1, exif("2026:12:01 10:05:07", true, "045")))).toBe(expected + 45);
    expect(await api.takenAt(file("a.jpg", 1, exif("0000:00:00 unknown!", true)))).toBeNull();
    expect(await api.takenAt(file("a.jpg", 1, exif("2026", true).slice(0, 30)))).toBeNull();
    expect(await api.takenAt(file("a.jpg", 1))).toBeNull();
  });

  it("knows the time zone if the photo names it", async () => {
    const taken = (time: string, offset: string, fraction = "") =>
      api.takenAt(file("a.jpg", 1, exif(`2026:10:25 ${time}`, true, fraction, offset)));
    // The night in which the clocks go back
    expect(await taken("02:55:00", "+02:00")).toBe(Date.UTC(2026, 9, 25, 0, 55));
    expect(await taken("02:05:00", "+01:00", "5")).toBe(Date.UTC(2026, 9, 25, 1, 5) + 500);
    expect(await taken("20:00:00", "-03:30")).toBe(Date.UTC(2026, 9, 25, 23, 30));
    expect(await taken("20:00:00", "   :  ")).toBe(new Date(2026, 9, 25, 20).getTime());
  });

  it("sorts the photos and sends two at a time, each with a key of its own", async () => {
    const uploader = create();
    await uploader.add([file("c.jpg", 3), file("a.jpg", 1), file("img10.jpg", 2), file("img9.jpg", 2)]);
    expect(uploader.items.map((item) => item.file.name)).toEqual(["a.jpg", "img9.jpg", "img10.jpg", "c.jpg"]);
    expect(states(uploader)).toEqual(["uploading", "uploading", "waiting", "waiting"]);
    const [first] = FakeRequest.all;
    expect(first.body.get("title")).toBe("a");
    expect(first.body.get("collection")).toBe("3");
    expect(first.headers["X-CSRFToken"]).toBe("old");
    expect(new Set(uploader.items.map((item) => item.key)).size).toBe(4);
    first.answer(201, { id: 7 });
    await settled();
    expect(uploader.items[0]).toMatchObject({ state: "done", id: 7, progress: 1 });
    expect(running()).toHaveLength(2);
    // The same photo again: the phone has made a new file of it.
    expect(await uploader.add([file("a.jpg", 99)])).toEqual([]);
  });

  it("repeats a photo with the same key, and gives up after three attempts", async () => {
    const uploader = create({ pause: 0 });
    await uploader.add([file("a.jpg")]);
    for (let attempt = 0; attempt < 3; attempt++) {
      running()[0].answer(attempt ? 502 : 0, "");
      FakeRequest.all.forEach((request) => (request.aborted = true));
      await settled();
      await settled();
    }
    expect(FakeRequest.all).toHaveLength(3);
    expect(new Set(FakeRequest.all.map((request) => request.body.get("key"))).size).toBe(1);
    expect(uploader.items[0]).toMatchObject({ state: "failed", error: "server" });
    uploader.retry();
    FakeRequest.all[3].answer(201, { id: 1 });
    await settled();
    expect(states(uploader)).toEqual(["done"]);
  });

  it("does not wait for ever when the network says nothing", async () => {
    const uploader = create();
    vi.useFakeTimers();
    const adding = uploader.add([file("a.jpg")]);
    await vi.waitFor(() => expect(FakeRequest.all).toHaveLength(1));
    await adding;
    await vi.advanceTimersByTimeAsync(61000);
    expect(FakeRequest.all[0].aborted).toBe(true);
  });

  it("does not repeat what the server refuses", async () => {
    const uploader = create({ max_size: 5, too_big: "too big" });
    await uploader.add([file("1", 1), file("much too large", 2), file("3", 3), file("4", 4), file("5", 5)]);
    expect(uploader.items[1]).toMatchObject({ state: "refused", error: "too big" });
    running()[0].answer(400, { errors: { file: [{ message: "No photo." }], title: [{ message: "No title." }] } });
    running()[0].answer(413, "<html>");
    await settled();
    running()[0].answer(403, { code: "permission_denied" });
    running()[0].answer(200, "<html>");
    await settled();
    expect(uploader.items.map((item) => item.error)).toEqual([
      "No photo. No title.", "too big", "too big", "forbidden", undefined,
    ]);
    uploader.retry();
    expect(states(uploader)).toEqual(["refused", "refused", "refused", "refused", "pausing"]);
  });

  it("takes a new token after a new login, and says when the session is gone", async () => {
    const page = vi.fn().mockResolvedValueOnce({
      text: async () => '<div data-photos-token><input name="csrfmiddlewaretoken" value="new"></div>',
    }).mockResolvedValue({ text: async () => "<h1>Log in</h1>" });
    vi.stubGlobal("fetch", page);
    const uploader = create();
    await uploader.add([file("a.jpg")]);
    FakeRequest.all[0].answer(403, "<h1>CSRF</h1>");
    await settled();
    expect(FakeRequest.all[1].headers["X-CSRFToken"]).toBe("new");
    FakeRequest.all[1].answer(403, "<h1>CSRF</h1>");
    await settled();
    expect(uploader.items[0]).toMatchObject({ state: "failed", error: "logged out", loggedOut: true });
  });

  it("tries again when the new token does not arrive", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    const uploader = create({ pause: 0 });
    await uploader.add([file("a.jpg")]);
    FakeRequest.all[0].answer(403, "<h1>CSRF</h1>");
    await settled();
    await settled();
    expect(states(uploader)).toEqual(["uploading"]);
    expect(await uploader.post("/post/", {})).toEqual({ status: 0, answer: null });
  });

  it("says who began it, and stops for another account", async () => {
    const uploader = create();  // like the page editor, which does not know the account
    await uploader.add([file("a", 1), file("b", 2), file("c", 3)]);
    expect(FakeRequest.all[0].body.has("account")).toBe(false);
    FakeRequest.all[0].answer(201, { id: 1, account: "7" });
    await settled();
    expect(FakeRequest.all[2].body.get("account")).toBe("7");
    FakeRequest.all[2].answer(409, { code: "other_account", detail: "Another account." });
    await settled();
    expect(uploader.items[2]).toMatchObject({ state: "failed", error: "other account", loggedOut: true });
  });

  it("uploads a photo as a new one if the first is no longer there", async () => {
    const uploader = create();
    await uploader.add([file("a")]);
    FakeRequest.all[0].answer(409, { code: "removed", detail: "No longer in the library." });
    await settled();
    expect(uploader.items[0]).toMatchObject({ state: "refused", error: "No longer in the library." });
    await uploader.add([file("a")]);
    expect(uploader.items).toHaveLength(1);
    expect(FakeRequest.all[1].body.get("key")).not.toBe(FakeRequest.all[0].body.get("key"));
  });

  it("stops the upload of a removed photo and goes on with the next", async () => {
    const uploader = create();
    await uploader.add([file("a", 1), file("b", 2), file("c", 3)]);
    uploader.remove(uploader.items[0]);
    await settled();
    expect(FakeRequest.all[0].aborted).toBe(true);
    expect(uploader.items.map((item) => [item.file.name, item.state])).toEqual([["b", "uploading"], ["c", "uploading"]]);
  });

  it("sends the post, although the page has addresses called like its methods", async () => {
    const send = vi.fn().mockResolvedValueOnce({ status: 201, text: async () => '{"url": "/done/"}' })
      .mockRejectedValueOnce(new TypeError("offline"));
    vi.stubGlobal("fetch", send);
    const uploader = create({ post_url: "/post/", remove_url: "/remove/" });
    expect(await uploader.post("/post/", { title: "Today" })).toEqual({ status: 201, answer: { url: "/done/" } });
    expect(send.mock.calls[0][1].body).toBe('{"title":"Today"}');
    expect(await uploader.post("/post/", {})).toEqual({ status: 0, answer: null });
  });

  it("counts, and makes keys that are UUIDs", () => {
    expect(api.counted(texts, "chosen", 1)).toBe("1 photo");
    expect(api.counted(texts, "chosen", 3)).toBe("3 photos");
    expect(api.uuid()).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(api.messages({ detail: "Not found." })).toBe("Not found.");
  });
});
