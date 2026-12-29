import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import $ from "jquery";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const script = (type: string, suffix: string) => readFileSync(
  resolve(`../src/cast/static/cast/js/wagtail/${type}-chooser${suffix}.js`), "utf8",
);
type Request = {
  data: Record<string, string>;
  success: (data: string) => void;
  error: (response: { status: number }, status: string, error: string) => void;
  abort: ReturnType<typeof vi.fn>;
};
// The links of wagtailadmin/shared/pagination_nav.html: the page is only in the address, and
// "Previous" on the first page has no address. tests/audio_video_views_test.py checks the template.
const pagination = `<nav class="pagination"><ul><li class="prev"><a>Previous</a></li>
  <li class="next"><a href="?q=old&p=2">Next</a></li></ul></nav>`;
function markup(name: string, extra = "") {
  return `<div class="modal"><div class="modal-body" data-owner="${name}">
    <form class="media-search" action="/search/${name}"><input id="id_q" value="${name}">
      <select id="collection_chooser_collection_id"><option>${name}</option><option>B</option></select></form>
    <div id="search-results"><a class="media-choice" href="/chosen/${name}">choose</a>
      ${pagination}</div>
    <a class="suggested-tag" href="#">tag-${name}</a>
    <section id="upload-${name}"><form class="media-upload" action="/upload/${name}">
      <li><div class="field-content"><input id="id_media-chooser-upload-title" name="media-chooser-upload-title" value="Title"></div></li>
      <input id="id_media-chooser-upload-tags" name="media-chooser-upload-tags"><input id="id_media-chooser-upload-original" name="media-chooser-upload-original" type="file">${extra}<button type="submit">Upload</button>
    </form></section></div></div>`;
}
const errorTexts = { forbidden: "No permission", failed: "Failed" };
function loadErrorScript() {
  Object.assign(window, { castChooserErrors: errorTexts });
  new Function("$", readFileSync(resolve("../src/cast/static/cast/js/wagtail/media-chooser-errors.js"), "utf8"))($);
}
let requests: Request[];
function mount(type: string, name: string, extra = "") {
  loadErrorScript();
  $(document.body).append(markup(name, extra));
  const body = $(`[data-owner="${name}"]`);
  const modal = { body, container: body.parent(), loadUrl: vi.fn(), loadResponseText: vi.fn(), close: vi.fn(), respond: vi.fn() };
  const handlers = new Function("$", "FormData", `${script(type, "-modal")}; return ${type.toUpperCase()}_CHOOSER_MODAL_ONLOAD_HANDLERS;`)($, FormData);
  handlers.chooser(modal, { error_message: "Report this", error_label: "Error" });
  return { body, modal, handlers };
}
// jsdom does not scroll. The elements that a message was scrolled to are the contexts of the calls.
const scroll = vi.fn();
const { scrollIntoView } = Element.prototype;
beforeEach(() => {
  requests = [];
  scroll.mockClear();
  Element.prototype.scrollIntoView = scroll;
  document.body.innerHTML = "";
  vi.useFakeTimers();
  Object.assign($.fn, { tagit: vi.fn().mockReturnThis() });
  vi.spyOn($, "ajax").mockImplementation(((options: Request) => {
    const request = { ...options, abort: vi.fn(() => options.error?.({ status: 0 }, "abort", "abort")) };
    requests.push(request);
    return request;
  }) as unknown as typeof $.ajax);
});
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); Element.prototype.scrollIntoView = scrollIntoView; });

describe.each(["audio", "video"])("%s chooser modal", (type) => {
  it("isolates search, page, tag, links and upload errors with duplicate IDs", () => {
    const a = mount(type, "a");
    const b = mount(type, "b");
    b.body.find(".media-search").trigger("submit");
    expect(requests[0].data).toEqual({ q: "b", collection_id: "b" });
    requests[0].success('<a class="media-choice" href="/chosen/result">result</a><nav class="pagination"><a href="?q=b&p=3">next</a></nav>');
    expect(a.body.find("#search-results").text()).toContain("choose");
    b.body.find(".pagination a").trigger("click");
    expect(requests[1].data).toEqual({ p: "3", q: "b", collection_id: "b" });
    b.body.find(".suggested-tag").trigger("click");
    expect(a.body.find("#id_q").val()).toBe("a");
    expect(requests[2].data).toEqual({ tag: "tag-b", collection_id: "b" });
    b.body.find(".media-upload").trigger("submit");
    requests[3].error({ status: 503 }, "error", "Unavailable");
    expect(b.body.find(".help-critical").text()).toContain("503");
    expect(a.body.find(".help-critical")).toHaveLength(0);
    b.body.find(".media-choice").trigger("click");
    requests[4].success("chosen");
    expect(b.modal.loadResponseText).toHaveBeenCalledExactlyOnceWith("chosen");
    expect(a.modal.loadUrl).not.toHaveBeenCalled();
  });
  it("pages with the links of Wagtail and ignores the one without an address", () => {
    const { body } = mount(type, "a");
    body.find(".pagination .prev a").trigger("click");
    expect(requests).toHaveLength(0);
    body.find(".pagination .next a").trigger("click");
    expect(requests).toHaveLength(1);
    expect(requests[0].data).toEqual({ p: "2", q: "a", collection_id: "a" });
  });
  it("aborts superseded results and ignores late responses", () => {
    const { body } = mount(type, "a");
    const collection = body.find("#collection_chooser_collection_id");
    collection.trigger("change");
    collection.val("B").trigger("change");
    expect(requests[0].abort).toHaveBeenCalledOnce();
    requests[1].success("new");
    requests[0].success("old");
    expect(body.find("#search-results").text()).toBe("new");
  });
  it("invalidates at input time and cancels debounce on tag/page/submit", () => {
    const { body } = mount(type, "a");
    body.find(".media-search").trigger("submit");
    body.find("#id_q").val("typed").trigger("input");
    requests[0].success("stale during debounce");
    expect(body.find("#search-results").text()).not.toContain("stale");
    body.find(".suggested-tag").trigger("click");
    vi.advanceTimersByTime(250);
    expect(requests).toHaveLength(2);
    body.find("#id_q").trigger("input");
    body.find(".pagination .next a").trigger("click");
    vi.advanceTimersByTime(250);
    expect(requests).toHaveLength(3);
    body.find("#id_q").trigger("input");
    body.find(".media-search").trigger("submit");
    vi.advanceTimersByTime(250);
    expect(requests).toHaveLength(4);
  });
});

describe.each(["audio", "video"])("%s chooser lifetime", (type) => {
  it.each(["close", "dialog", "chosen", "step", "reinitialize"])("retires pending timers, requests and handlers on %s", (reason) => {
    const { body, modal, handlers } = mount(type, "a");
    body.find(".media-search").trigger("submit");
    const request = requests[0];
    body.find("#id_q").trigger("input");
    if (reason === "close") modal.container.trigger("hide.bs.modal");
    if (reason === "dialog") modal.container[0].dispatchEvent(new CustomEvent("w-dialog:hide"));
    if (reason === "chosen") handlers[`${type}_chosen`](modal, { result: {} });
    if (reason === "step") handlers.select_format(modal);
    if (reason === "reinitialize") handlers.chooser(modal, {});
    request.success("retired");
    vi.advanceTimersByTime(600);
    expect(body.find("#search-results").text()).not.toContain("retired");
    expect(requests).toHaveLength(1);
    expect(request.abort).toHaveBeenCalledOnce();
    if (reason !== "reinitialize" && reason !== "step") {
      body.find("#collection_chooser_collection_id").trigger("change");
      expect(requests).toHaveLength(1);
    }
  });
  it("retires a detached modal before queued work can write", async () => {
    const { body, modal } = mount(type, "a");
    body.find(".media-upload").trigger("submit");
    body.find("#id_q").trigger("input");
    modal.container[0].remove();
    requests[0].error({ status: 503 }, "error", "late");
    requests[0].success("late response");
    await Promise.resolve();
    vi.advanceTimersByTime(600);
    expect(modal.loadResponseText).not.toHaveBeenCalled();
    expect(body.find(".help-critical")).toHaveLength(0);
    expect(requests).toHaveLength(1);
    expect(requests[0].abort).toHaveBeenCalledOnce();
  });
});

describe.each(["audio", "video"])("%s chooser upload", (type) => {
  it("admits one POST, releases on error, and advances exactly once on success", () => {
    const { body, modal } = mount(type, "a");
    const form = body.find(".media-upload");
    const button = form.find("button");
    form.trigger("submit").trigger("submit");
    expect(requests).toHaveLength(1);
    expect(button.prop("disabled")).toBe(true);
    requests[0].error({ status: 503 }, "error", "retry");
    expect(button.prop("disabled")).toBe(false);
    form.trigger("submit");
    expect(requests).toHaveLength(2);
    // A delayed callback from the failed attempt cannot settle the retry.
    requests[0].success("obsolete");
    requests[0].error({ status: 503 }, "error", "obsolete");
    expect(button.prop("disabled")).toBe(true);
    expect(modal.loadResponseText).not.toHaveBeenCalled();
    requests[1].success("chosen");
    requests[1].success("chosen twice");
    form.triggerHandler("submit");
    expect(modal.loadResponseText).toHaveBeenCalledExactlyOnceWith("chosen");
    expect(requests).toHaveLength(2);
  });
  it("discards upload callbacks and cancels its request on close", () => {
    const { body, modal } = mount(type, "a");
    body.find(".media-upload").trigger("submit");
    modal.container.trigger("hide.bs.modal");
    requests[0].success("late");
    requests[0].error({ status: 503 }, "error", "late");
    expect(requests[0].abort).toHaveBeenCalledOnce();
    expect(modal.loadResponseText).not.toHaveBeenCalled();
    expect(body.find(".help-critical")).toHaveLength(0);
  });
});

type MediaState = { id: number; title: string; edit_url: string };
type Chooser = {
  setState: (state: MediaState | null) => void;
  getState: () => MediaState | null;
  getValue: () => number | null;
  getTextLabel: () => string;
  openChooserModal: () => void;
};
function widget(type: string) {
  document.body.innerHTML = `<form id="editor"><div id="media-chooser" class="blank">
    <input id="media" type="hidden"><span class="title"></span>
    <a class="edit-link" hidden>Edit</a><span class="unchosen"><button type="button" class="action-choose">
      Choose &lt;a&gt; medium</button></span>
    <button type="button" data-chooser-action-clear>Clear</button></div></form>`;
  const workflow = vi.fn();
  Object.assign(window, { chooserUrls: { audioChooser: "/audio/", videoChooser: "/video/" } });
  const chooser: Chooser = new Function("$", "ModalWorkflow", `${type.toUpperCase()}_CHOOSER_MODAL_ONLOAD_HANDLERS = {}; ${script(type, "")}; return create${type === "audio" ? "Audio" : "Video"}Chooser('media');`)($, workflow);
  function choose(state: MediaState) {
    chooser.openChooserModal();
    workflow.mock.lastCall![0].responses[`${type}Chosen`](state);
  }
  return { chooser, choose, workflow, input: $("#media"), clear: $("[data-chooser-action-clear]") };
}
const chosen: MediaState = { id: 7, title: "Synthetic media", edit_url: "/edit/7/" };
describe.each(["audio", "video"])("%s chooser widget", (type) => {
  it("clears public, submitted and displayed state together and accepts null state", () => {
    const { chooser, choose, input, clear } = widget(type);
    choose(chosen);
    expect(chooser.getValue()).toBe(7);
    clear.trigger("click");
    expect(input.val()).toBe("");
    expect(chooser.getState()).toBeNull();
    expect(chooser.getValue()).toBeNull();
    expect(chooser.getTextLabel()).toBe("");
    expect($("#media-chooser").hasClass("blank")).toBe(true);
    expect($(".edit-link").attr("href")).toBeUndefined();
    expect($(".edit-link").attr("hidden")).toBeDefined();
    chooser.setState(chosen);
    chooser.setState(null);
    expect(input.val()).toBe("");
    expect(chooser.getState()).toBeNull();
  });
  it("bubbles one native change per user value change while hydration and repeats stay silent", () => {
    const { chooser, choose, clear } = widget(type);
    const changed = vi.fn();
    document.querySelector("#editor")!.addEventListener("change", changed);
    chooser.setState(chosen);
    chooser.setState(null);
    expect(changed).not.toHaveBeenCalled();
    choose(chosen);
    expect(changed).toHaveBeenCalledOnce();
    choose({ ...chosen });
    expect(changed).toHaveBeenCalledOnce();
    clear.trigger("click");
    expect(changed).toHaveBeenCalledTimes(2);
    clear.trigger("click");
    expect(changed).toHaveBeenCalledTimes(2);
  });
});

describe.each(["audio", "video"])("%s chooser integration boundaries", (type) => {
  it("cancels choice navigation on close and ignores its late modal step", () => {
    const { body, modal } = mount(type, "a");
    body.find(".media-choice").trigger("click");
    modal.container.trigger("hide.bs.modal");
    requests[0].success("late chosen step");
    expect(requests[0].abort).toHaveBeenCalledOnce();
    requests[0].error({ status: 503 }, "error", "late");
    expect(modal.loadResponseText).not.toHaveBeenCalled();
    expect(body.find(".help-critical")).toHaveLength(0);
  });
  it("shows a current choice request failure only in its owning modal", () => {
    const a = mount(type, "a");
    const b = mount(type, "b");
    b.body.find(".media-choice").trigger("click");
    requests[0].error({ status: 503 }, "error", "failed");
    expect(b.body.find(".help-critical").text()).toBe("Failed");
    expect(a.body.find(".help-critical")).toHaveLength(0);
  });
  it.each([[403, "No permission"], [500, "Failed"]])("replaces the results of a search that ends with %i", (status, text) => {
    const a = mount(type, "a");
    const b = mount(type, "b");
    b.body.find(".media-search").trigger("submit");
    requests[0].error({ status }, "error", "failed");
    expect(b.body.find("#search-results").text()).toBe(text);
    expect(a.body.find(".help-critical")).toHaveLength(0);
    // A search that was replaced by another one must not report anything.
    b.body.find(".media-search").trigger("submit");
    b.body.find(".media-search").trigger("submit");
    requests[2].success("found");
    requests[1].error({ status }, "error", "late");
    expect(b.body.find("#search-results").text()).toBe("found");
  });
  it("explains a forbidden upload and allows another try", () => {
    const { body } = mount(type, "a");
    body.find(".media-upload").trigger("submit");
    requests[0].error({ status: 403 }, "error", "Forbidden");
    expect(body.find(".media-upload .help-critical").text()).toBe("No permission");
    expect(scroll.mock.contexts).toEqual([body.find(".media-upload .help-critical")[0]]);
    expect(body.find(":submit").prop("disabled")).toBe(false);
  });
  it.each([[403, "No permission"], [500, "Failed"]])("opens a window with the reason if the server answers %i", (status, text) => {
    const { chooser, workflow } = widget(type);
    loadErrorScript();
    const modal = { loadBody: vi.fn() };
    workflow.mockReturnValue(modal);
    chooser.openChooserModal();
    workflow.mock.lastCall![0].onError({ status }, "error", "");
    const content = $("<div>").html(modal.loadBody.mock.lastCall![0].html);
    expect(content.find("h1").text()).toBe("Choose <a> medium");
    expect(content.find('[role="alert"]').text()).toBe(text);
  });
  it("fences a replaced body immediately, before the mutation observer runs", () => {
    const { body } = mount(type, "a");
    body.find(".media-search").trigger("submit");
    body.html('<div id="search-results">replacement step</div>');
    requests[0].success("obsolete step");
    expect(body.text()).toBe("replacement step");
    expect(requests[0].abort).toHaveBeenCalledOnce();
  });
  it("keeps missing-title validation local and admits a corrected upload", () => {
    const a = mount(type, "a");
    const b = mount(type, "b");
    b.body.find('[name="media-chooser-upload-title"]').val("");
    b.body.find(".media-upload").trigger("submit").trigger("submit");
    vi.advanceTimersByTime(600);
    expect(requests).toHaveLength(0);
    expect(b.body.find(".error-message")).toHaveLength(1);
    expect(b.body.find(".error-message")[0].contains(scroll.mock.contexts.at(-1) as Element)).toBe(true);
    expect(a.body.find(".error-message")).toHaveLength(0);
    expect(b.body.find(":submit").prop("disabled")).toBe(false);
    b.body.find('[name="media-chooser-upload-title"]').val("Corrected");
    b.body.find(".media-upload").trigger("submit");
    expect(requests).toHaveLength(1);
  });
  it("populates only its own prefixed title from the changed upload file", () => {
    const a = mount(type, "a");
    const b = mount(type, "b");
    const title = b.body.find('[name="media-chooser-upload-title"]');
    title.val("");
    const file = b.body.find('input[type="file"]');
    Object.defineProperty(file[0], "value", { value: "C:\\fakepath\\synthetic.mp4", configurable: true });
    file.trigger("change");
    expect(title.val()).toBe("synthetic.mp4");
    expect(a.body.find('[name="media-chooser-upload-title"]').val()).toBe("Title");
  });
  it.runIf(type === "video")("ignores the poster image when populating the title", () => {
    const { body } = mount(type, "a", '<input name="media-chooser-upload-poster" type="file">');
    const title = body.find('[name="media-chooser-upload-title"]');
    title.val("");
    const poster = body.find('[name="media-chooser-upload-poster"]');
    Object.defineProperty(poster[0], "value", { value: "C:\\fakepath\\poster.jpg", configurable: true });
    poster.trigger("change");
    expect(title.val()).toBe("");
    const original = body.find('[name="media-chooser-upload-original"]');
    Object.defineProperty(original[0], "value", { value: "C:\\fakepath\\clip.mp4", configurable: true });
    original.trigger("change");
    expect(title.val()).toBe("clip.mp4");
  });
  it("hydrates a duplicated cleared state through the shipped telepath adapter silently", () => {
    const { chooser, choose, clear } = widget(type);
    choose(chosen);
    clear.trigger("click");
    const changed = vi.fn();
    document.querySelector("#editor")!.addEventListener("change", changed);
    const register = vi.fn();
    const create = new Function("$", `${script(type, "")}; return create${type === "audio" ? "Audio" : "Video"}Chooser;`)($);
    new Function("window", `create${type === "audio" ? "Audio" : "Video"}Chooser`, script(type, "-telepath"))({ telepath: { register } }, create);
    const Adapter = register.mock.lastCall![1];
    const adapter = new Adapter(`<div id="__ID__-chooser"><span class="title">stale</span><a class="edit-link" href="/stale">Edit</a></div><input id="__ID__">`, "__ID__");
    const placeholder = document.createElement("div");
    document.querySelector("#editor")!.append(placeholder);
    const duplicate = adapter.render(placeholder, "copy", "copy", chooser.getState());
    expect(duplicate.getState()).toBeNull();
    expect(duplicate.getValue()).toBeNull();
    expect(duplicate.getTextLabel()).toBe("");
    expect($("#copy").val()).toBe("");
    expect($("#copy-chooser").hasClass("blank")).toBe(true);
    expect(changed).not.toHaveBeenCalled();
  });
});
