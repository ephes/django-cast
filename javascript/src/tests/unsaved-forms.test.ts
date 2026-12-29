import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { beforeAll, beforeEach, describe, expect, it } from "vitest";

const script = readFileSync(resolve("../src/cast/static/cast/js/wagtail/unsaved-forms.js"), "utf8");

function edit(selector: string) {
  document.querySelector(selector)!.dispatchEvent(new Event("input", { bubbles: true }));
}
function submit(selector: string, cancel = false) {
  const form = document.querySelector(selector)!;
  if (cancel) form.addEventListener("submit", (event) => event.preventDefault(), { once: true });
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
}
function leavingAsks() {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

describe("unsaved forms of the transcript page", () => {
  let listeners: [EventTarget, string, EventListener][] = [];
  beforeAll(() => {
    // Every test loads the script anew, so the listeners of the previous one have to go.
    for (const target of [document, window]) {
      const add = target.addEventListener.bind(target);
      target.addEventListener = ((name: string, listener: EventListener) => {
        listeners.push([target, name, listener]);
        add(name, listener);
      }) as typeof target.addEventListener;
    }
  });
  beforeEach(() => {
    for (const [target, name, listener] of listeners) target.removeEventListener(name, listener);
    listeners = [];
    document.body.innerHTML = `
      <form id="filter" method="get"><select name="review_filter"></select></form>
      <form id="passages" method="POST"><input type="hidden" name="action"><select name="segment"></select></form>
      <form id="speakers" method="POST"><input type="hidden" name="action"><select name="speaker"></select></form>
      <input id="search">`;
    new Function(script)();
  });

  it("asks before a link drops a decision", () => {
    expect(leavingAsks()).toBe(false);
    edit("#passages select");
    expect(leavingAsks()).toBe(true);
  });
  it("does not ask when only the filter or a field without a form changed", () => {
    edit("#filter select");
    edit("#search");
    expect(leavingAsks()).toBe(false);
  });
  it("lets a form save itself, and asks when another one is unsaved", () => {
    edit("#passages select");
    submit("#passages");
    expect(leavingAsks()).toBe(false);
    edit("#passages select");
    submit("#speakers");
    expect(leavingAsks()).toBe(true);
  });
  it("still counts a form as unsaved when the editor stayed on the page", () => {
    edit("#passages select");
    edit("#speakers select");
    submit("#passages");
    expect(leavingAsks()).toBe(true);
    edit("#speakers select");
    submit("#speakers");
    expect(leavingAsks()).toBe(true);
  });
  it("asks when the server refused a form and shows its choices again", () => {
    document.querySelector("#speakers")!.setAttribute("data-cast-unsaved", "");
    expect(leavingAsks()).toBe(true);
    submit("#speakers");
    expect(leavingAsks()).toBe(false);
  });
  it("does not take a cancelled submission for a saved form", () => {
    edit("#passages select");
    submit("#passages", true);
    expect(leavingAsks()).toBe(true);
  });
});
