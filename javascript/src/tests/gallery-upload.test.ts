import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { addArrayBuffer, FakeRequest, running, settled } from "./photo-mock";

const scripts = ["photo-upload", "gallery-upload"].map((name) =>
  readFileSync(resolve(`../src/cast/static/cast/js/wagtail/${name}.js`), "utf8"),
);

/* As much of Wagtail's list of blocks as the script uses. */
class FakeList {
  children: any[] = [];
  container = [document.querySelector("#gallery")!];
  insert(value: object, index: number) { this.children.splice(index, 0, { getState: () => ({ value }) }); }
  deleteBlock(index: number) { this.children.splice(index, 1); }
}

describe("the upload into a gallery of the page editor", () => {
  let gallery: FakeList;
  let listeners: [string, EventListener, unknown][] = [];
  const box = () => document.querySelector(".cast-gallery-upload")!;
  const status = () => box().querySelector("[role=status]")!.textContent;
  const [retry, without] = [1, 2].map((index) => () => box().querySelectorAll("button")[index]);
  const images = () => gallery.children.map((child) => child.getState().value.image);
  const save = () => document.querySelector<HTMLButtonElement>("#save")!;

  beforeEach(() => {
    addArrayBuffer();
    FakeRequest.all = [];
    vi.stubGlobal("XMLHttpRequest", FakeRequest);
    vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);  // no second attempt by itself
    Element.prototype.scrollIntoView = () => {};
    const add = window.addEventListener.bind(window);
    vi.spyOn(window, "addEventListener").mockImplementation(((name: string, listener: EventListener, options: any) => {
      listeners.push([name, listener, options]);
      add(name, listener, options);
    }) as typeof window.addEventListener);
    document.body.innerHTML = `<form><div id="block"><div id="gallery"></div></div>
      <button type="submit" id="save"></button></form><script id="cast-gallery-upload"></script>`;
    const names = ["uploading", "gallery_done", "gallery_without", "gallery_unsaved"];
    const all = Object.fromEntries([
      ...["gallery_held", "network", "retry", "gallery_add"].map((name) => [name, name]),
      ...names.flatMap((name) => [[name, `${name} %s`], [`${name}_one`, `${name} 1`]]),
    ]);
    document.getElementById("cast-gallery-upload")!.textContent = JSON.stringify({ texts: all, upload_url: "/upload/" });
    let Definition: any;
    Object.assign(window, {
      wagtailStreamField: { blocks: { ListBlockDefinition: class { render() { return (gallery = new FakeList()); } } } },
      telepath: { register: (_: string, definition: object) => (Definition = definition) },
      wagtailConfig: { CSRF_TOKEN: "token" },
    });
    scripts.forEach((script) => new Function(script)());
    new Definition().render();
    gallery.insert({ image: "old", caption: "" }, 0);
    gallery.insert({ image: null, caption: "" }, 1);
  });
  afterEach(() => {
    listeners.forEach(([name, listener, options]) => window.removeEventListener(name, listener, options as boolean));
    listeners = [];
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function choose(...names: string[]) {
    const input = box().querySelector("input")!;
    const files = names.map((name, index) => new File([name], name, { lastModified: index + 1 }));
    Object.defineProperty(input, "files", { value: files, configurable: true });
    input.dispatchEvent(new Event("change"));
    await settled();
    await settled();
  }
  /* Answer every request, those for the photos named here with an error. */
  async function upload(status: number, ...broken: string[]) {
    while (running().length) {
      const [request] = running();
      const name = request.body.get("title");
      const isBroken = broken.includes(name as string);
      request.aborted = isBroken && !status;
      request.answer(isBroken ? status : 201, isBroken ? { detail: "Broken." } : { id: 1, chooser: name });
      await settled();
    }
  }

  it("keeps the photos in their order when one of them comes later", async () => {
    await choose("1.jpg", "2.jpg", "3.jpg");
    await upload(0, "2");
    expect(images()).toEqual(["old", null]);
    expect([status(), retry().hidden, without().hidden]).toEqual(["gallery_held", false, false]);
    retry().click();
    await upload(201);
    expect(images()).toEqual(["old", "1", "2", "3"]);
    expect([status(), retry().hidden, without().hidden]).toEqual(["gallery_done 3", true, true]);
  });

  it("goes on without a photo if the person says so", async () => {
    await choose("1.jpg", "2.jpg", "3.jpg");
    await upload(0, "2");
    expect(without().textContent).toBe("gallery_without 1");
    without().click();
    expect(images()).toEqual(["old", "1", "3"]);
    expect(box().querySelectorAll("li")).toHaveLength(0);
  });

  it("does not wait for a photo that the server refuses", async () => {
    await choose("1.jpg", "2.jpg");
    await upload(400, "1");
    expect(images()).toEqual(["old", "2"]);
    expect(box().querySelector("li")!.textContent).toBe("1.jpg: Broken.");
  });

  it("asks before the page is saved without photos that are still on their way", async () => {
    const [saved, toWagtail] = [vi.fn((event: Event) => event.preventDefault()), vi.fn()];
    document.querySelector("form")!.addEventListener("submit", saved);
    save().addEventListener("click", toWagtail);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    save().click();
    expect([confirm.mock.calls.length, saved.mock.calls.length]).toEqual([0, 1]);

    const choosing = choose("1.jpg", "2.jpg");
    save().click();  // while the time of the photos is still being read
    expect(confirm).toHaveBeenLastCalledWith("gallery_unsaved 2");
    await choosing;
    save().click();
    expect(confirm).toHaveBeenLastCalledWith("gallery_unsaved 2");
    expect([saved.mock.calls.length, toWagtail.mock.calls.length]).toEqual([1, 1]);
    await upload(0, "2");
    save().click();
    expect(saved).toHaveBeenCalledTimes(1);
    confirm.mockReturnValue(true);
    save().click();
    expect(saved).toHaveBeenCalledTimes(2);

    document.getElementById("block")!.setAttribute("aria-hidden", "true");  // Wagtail's way to delete a block
    save().click();
    expect([confirm.mock.calls.length, saved.mock.calls.length]).toEqual([4, 3]);
  });
});
