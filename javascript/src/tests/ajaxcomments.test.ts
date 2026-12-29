import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

describe("ajaxcomments", () => {
  beforeEach(() => {
    // Each test re-imports the IIFE, which registers fresh document-level click
    // listeners. Swap in a clean <body> so listeners from previous imports don't
    // accumulate and fire duplicate handlers against the same mocked Response.
    document.body.replaceWith(document.createElement("body"));
    // JSDOM doesn't implement scrollTo; the script calls it via setTimeout.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (window as any).scrollTo = vi.fn();
    // Provide a real function so tests can `vi.spyOn(window, "fetch")`; the
    // submit-path tests overwrite this directly with their own mock.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (globalThis as any).fetch = (() => {
      throw new Error("fetch not mocked");
    }) as typeof fetch;
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("posts via fetch and clears the form on success", async () => {
    document.body.innerHTML = `
      <div id="comments-1" class="comments empty"></div>
      <div id="comment-added-message-1" style="display:none"></div>
      <form class="js-comments-form" action="/ajax" id="comment-form-1">
        <input type="hidden" name="object_pk" value="1" />
        <textarea name="comment">hello</textarea>
        <button type="submit" name="post">Post</button>
      </form>
    `;

    const fetchMock = vi.fn(async (_url: string, options: RequestInit) => {
      const body = options.body as FormData;
      expect(body.get("comment")).toBe("hello");
      expect(body.get("preview")).toBeNull();
      return {
        json: async () => ({
          success: true,
          object_id: "1",
          parent_id: null,
          comment_id: "42",
          use_threadedcomments: false,
          html: `<div id="c42" class="comment">ok</div>`,
        }),
      } as Response;
    });
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (globalThis as any).fetch = fetchMock;

    // Make sure the script initializes immediately in tests.
    Object.defineProperty(document, "readyState", { value: "complete", configurable: true });
    vi.resetModules();
    await import("../comments/ajaxcomments");

    const form = document.querySelector("form.js-comments-form") as HTMLFormElement;
    const button = form.querySelector('button[name="post"]') as HTMLButtonElement;

    const evt = new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: button });
    form.dispatchEvent(evt);

    await flush();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect((form.elements.namedItem("comment") as HTMLTextAreaElement).value).toBe("");
    expect(document.getElementById("comments-1")?.classList.contains("empty")).toBe(false);
    expect(document.getElementById("c42")).not.toBeNull();
  });

  it.each([true, false])("says next to the form that a comment was refused (message in the template: %s)", async (message) => {
    document.body.innerHTML = `
      <form class="js-comments-form" action="/ajax" id="comment-form-1">
        <input type="hidden" name="object_pk" value="1" />
        <textarea name="comment">hello</textarea>
        <button type="submit" name="post">Post</button>
        ${message ? '<div id="comment-failed-message-1" role="alert" style="display: none;">Not sent</div>' : ""}
      </form>
    `;
    const alert = vi.spyOn(window, "alert").mockImplementation(() => {});
    vi.spyOn(console, "error").mockImplementation(() => {});
    const refused = () => new Response("<h1>Bad Request</h1>", { status: 400, headers: { "Content-Type": "text/html" } });
    const fetchMock = vi.spyOn(window, "fetch").mockResolvedValueOnce(refused());
    Object.defineProperty(document, "readyState", { value: "complete", configurable: true });
    vi.resetModules();
    await import("../comments/ajaxcomments");
    const form = document.querySelector("form.js-comments-form") as HTMLFormElement;
    const submit = () => form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));

    submit();
    await vi.waitFor(() => expect(console.error).toHaveBeenCalled());
    expect((form.elements.namedItem("comment") as HTMLTextAreaElement).value).toBe("hello");
    expect(alert).toHaveBeenCalledTimes(message ? 0 : 1);
    const failed = document.getElementById("comment-failed-message-1");
    if (!message) return;
    expect(failed?.style.display).toBe("");

    // Gone while the next attempt runs, and it stays away if the page handles the failure itself.
    window.addEventListener("cast:comments:error", (event) => event.preventDefault(), { once: true });
    fetchMock.mockResolvedValueOnce(refused());
    submit();
    expect(failed?.style.display).toBe("none");
    await vi.waitFor(() => expect(console.error).toHaveBeenCalledTimes(2));
    expect(failed?.style.display).toBe("none");
    expect(alert).not.toHaveBeenCalled();
  });

  it("adds preview=1 when submitting via the preview button", async () => {
    document.body.innerHTML = `
      <div id="comments-1" class="comments empty"></div>
      <form class="js-comments-form" action="/ajax" id="comment-form-1">
        <input type="hidden" name="object_pk" value="1" />
        <textarea name="comment">hello</textarea>
        <button type="submit" name="preview">Preview</button>
      </form>
    `;

    const fetchMock = vi.fn(async (_url: string, options: RequestInit) => {
      const body = options.body as FormData;
      expect(body.get("preview")).toBe("1");
      return {
        json: async () => ({
          success: true,
          object_id: "1",
          parent_id: null,
          comment_id: "42",
          use_threadedcomments: false,
          html: `<div class="comment">preview</div>`,
        }),
      } as Response;
    });
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (globalThis as any).fetch = fetchMock;

    Object.defineProperty(document, "readyState", { value: "complete", configurable: true });
    vi.resetModules();
    await import("../comments/ajaxcomments");

    const form = document.querySelector("form.js-comments-form") as HTMLFormElement;
    const button = form.querySelector('button[name="preview"]') as HTMLButtonElement;

    const evt = new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: button });
    form.dispatchEvent(evt);

    await flush();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(document.querySelector(".comment-preview-area")).not.toBeNull();
  });

  // delete: confirm -> POST to data-delete-action -> remove #c{id}
  it("deletes a comment on confirm", async () => {
    document.body.innerHTML = `
      <form class="js-comments-form" data-object-id="7">
        <input type="hidden" name="csrfmiddlewaretoken" value="tok" />
      </form>
      <div class="comments" data-object-id="7">
        <div id="c5" class="comment-item">
          <div class="comment-text">hi</div>
          <a class="comment-delete-link" data-comment-id="5" data-delete-action="/comments/delete/ajax/">delete</a>
        </div>
      </div>`;
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const fetchMock = vi.spyOn(window, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ success: true, action: "delete", comment_id: "5" }), { status: 200 }),
    );
    vi.resetModules();
    await import("../comments/ajaxcomments"); // re-runs the IIFE/init() against the DOM above
    document.querySelector(".comment-delete-link")!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    await flush();
    expect(fetchMock).toHaveBeenCalledWith("/comments/delete/ajax/", expect.objectContaining({ method: "POST" }));
    expect(document.getElementById("c5")).toBeNull();
  });

  // edit: open inline editor, submit -> POST to data-edit-action -> swap #c{id} with returned html
  it("edits a comment inline and swaps in the returned html", async () => {
    document.body.innerHTML = `
      <form class="js-comments-form" data-object-id="7">
        <input type="hidden" name="csrfmiddlewaretoken" value="tok" />
      </form>
      <div class="comments" data-object-id="7">
        <div id="c5" class="comment-item">
          <div class="comment-text">old</div>
          <textarea class="comment-raw" data-revision="original-revision" hidden>old</textarea>
          <a class="comment-edit-link" data-comment-id="5" data-edit-action="/comments/edit/ajax/">edit</a>
        </div>
      </div>`;
    const fetchMock = vi.spyOn(window, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({ success: true, action: "edit", comment_id: "5", is_public: true, edited: true,
          html: '<div id="c5" class="comment-item"><div class="comment-text">new</div></div>' }),
        { status: 200 },
      ),
    );
    vi.resetModules();
    await import("../comments/ajaxcomments"); // re-runs the IIFE/init() against the DOM above
    document.querySelector(".comment-edit-link")!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    const textarea = document.querySelector("#c5 .comment-edit-form textarea") as HTMLTextAreaElement;
    expect(textarea.value).toBe("old");
    textarea.value = "new";
    document.querySelector("#c5 .comment-edit-save")!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    await flush();
    const body = (fetchMock.mock.calls[0][1] as RequestInit).body as FormData;
    expect(body.get("comment")).toBe("new");
    expect(body.get("comment_id")).toBe("5");
    expect(document.querySelector("#c5 .comment-text")!.textContent).toBe("new");
  });
  const boot = async () => {
    Object.defineProperty(document, "readyState", { value: "complete", configurable: true });
    vi.resetModules();
    await import("../comments/ajaxcomments");
  };
  const deferred = () => {
    let resolve!: (response: Response) => void;
    return { promise: new Promise<Response>((done) => { resolve = done; }), resolve: (response: Response) => resolve(response) };
  };
  const actionMarkup = () => {
    document.body.innerHTML = `<form class="js-comments-form" data-object-id="7"></form>
      <div class="comments" data-object-id="7"><div id="c5">
      <div class="comment-text">old</div><textarea class="comment-raw" data-revision="original-revision" hidden>old</textarea>
      <a class="comment-edit-link" data-comment-id="5" data-edit-action="/edit">Edit</a>
      <a class="comment-delete-link" data-comment-id="5" data-delete-action="/delete">Delete</a></div></div>`;
  };
  const success = () => new Response(JSON.stringify({success: true, revision: "saved-revision", object_id: "7", comment_id: "5",
    html: '<div id="c5"><div class="comment-text">saved</div></div>'}), {status: 200});
  const click = (selector: string) => document.querySelector<HTMLElement>(selector)!.click();

  it.each(["comment", "parent"])("preserves a newer posted draft when %s changes", async (changed) => {
    document.body.innerHTML = `<div id="comments-7" class="comments"></div>
      <form class="js-comments-form" action="/post"><input name="object_pk" value="7">
      <input name="parent" value="17"><textarea name="comment">submitted</textarea><button type="submit">Post</button></form>`;
    const pending = deferred();
    vi.spyOn(window, "fetch").mockReturnValue(pending.promise);
    await boot();
    const form = document.querySelector("form")!;
    form.dispatchEvent(new SubmitEvent("submit", {bubbles: true, cancelable: true}));
    const field = form.elements.namedItem(changed) as HTMLInputElement;
    field.value = changed === "parent" ? "18" : "newer draft";
    pending.resolve(success());
    await flush();
    expect(field.value).toBe(changed === "parent" ? "18" : "newer draft");
    expect((form.elements.namedItem(changed === "parent" ? "comment" : "parent") as HTMLInputElement).value)
      .toBe(changed === "parent" ? "" : "17");
    expect(document.querySelector("#c5")).not.toBeNull();
  });

  it("owns one inline save and keeps text typed during its acknowledgment", async () => {
    actionMarkup();
    const pending = deferred();
    const fetchMock = vi.spyOn(window, "fetch").mockReturnValueOnce(pending.promise).mockResolvedValue(success());
    await boot(); click(".comment-edit-link");
    const textarea = document.querySelector<HTMLTextAreaElement>(".comment-edit-textarea")!;
    textarea.value = "submitted";
    click(".comment-edit-save");
    document.querySelector(".comment-edit-save")!.dispatchEvent(new MouseEvent("click", {bubbles: true}));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    textarea.value = "newer draft";
    pending.resolve(success()); await flush();
    expect(textarea.isConnected).toBe(true);
    expect(textarea.value).toBe("newer draft");
    expect(document.querySelector('[role="status"]')?.textContent).toContain("newer changes");
    click(".comment-edit-save"); await flush();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect((fetchMock.mock.calls[1][1]?.body as FormData).get("revision")).toBe("saved-revision");
    expect((fetchMock.mock.calls[1][1]?.body as FormData).get("comment")).toBe("newer draft");
    expect(document.querySelector(".comment-edit-form")).toBeNull();
  });

  it("keeps a conflicting draft and shows current text before an explicit retry", async () => {
    actionMarkup();
    const fetchMock = vi.spyOn(window, "fetch").mockResolvedValueOnce(new Response(JSON.stringify({
      success: false, conflict: true, current_comment: "<b>Accepted text</b>", revision: "current-revision",
    }), {status: 409})).mockResolvedValue(success());
    await boot(); click(".comment-edit-link");
    const textarea = document.querySelector<HTMLTextAreaElement>(".comment-edit-textarea")!;
    textarea.value = "unsent draft";
    click(".comment-edit-save"); await flush();
    expect((fetchMock.mock.calls[0][1]?.body as FormData).get("revision")).toBe("original-revision");
    expect(textarea.value).toBe("unsent draft");
    expect(document.querySelector(".comment-edit-status")?.textContent).toContain("<b>Accepted text</b>");
    expect(document.querySelector(".comment-edit-status b")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    click(".comment-edit-save"); await flush();
    expect((fetchMock.mock.calls[1][1]?.body as FormData).get("revision")).toBe("current-revision");
    expect((fetchMock.mock.calls[1][1]?.body as FormData).get("comment")).toBe("unsent draft");
  });

  it("ignores a cancelled editor's late save after a new editor opens", async () => {
    actionMarkup(); const pending = deferred();
    vi.spyOn(window, "fetch").mockReturnValue(pending.promise);
    await boot(); click(".comment-edit-link"); click(".comment-edit-save"); click(".comment-edit-cancel");
    click(".comment-edit-link");
    const textarea = document.querySelector<HTMLTextAreaElement>(".comment-edit-textarea")!;
    textarea.value = "replacement editor";
    pending.resolve(success()); await flush();
    expect(textarea.isConnected).toBe(true);
    expect(textarea.value).toBe("replacement editor");
    expect(document.querySelector(".comment-text")?.textContent).toBe("old");
  });

  it.each(["edit", "delete"])("recovers %s from network, malformed JSON and HTTP failure", async (action) => {
    actionMarkup(); vi.spyOn(window, "confirm").mockReturnValue(true);
    const fetchMock = vi.spyOn(window, "fetch")
      .mockRejectedValueOnce(new Error("synthetic private details"))
      .mockResolvedValueOnce(new Response("malformed", {status: 200}))
      .mockResolvedValueOnce(new Response("forbidden", {status: 403}))
      .mockResolvedValue(success());
    await boot();
    if (action === "edit") { click(".comment-edit-link"); document.querySelector<HTMLTextAreaElement>(".comment-edit-textarea")!.value = "draft"; }
    const control = action === "edit" ? ".comment-edit-save" : ".comment-delete-link";
    for (let i = 0; i < 3; i++) {
      click(control); await flush();
      expect(document.querySelector("#c5")).not.toBeNull();
      expect(document.querySelector('[role="status"]')?.textContent).toContain("Could not");
      expect(document.body.textContent).not.toContain("synthetic private details");
      if (action === "edit") expect(document.querySelector<HTMLTextAreaElement>(".comment-edit-textarea")!.value).toBe("draft");
    }
    click(control); await flush();
    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(action === "delete" ? document.querySelector("#c5") : document.querySelector(".comment-edit-form")).toBeNull();
  });

  it.each(["edit", "delete"])("bounds %s headers and body and permits retry", async (action) => {
    for (const phase of ["headers", "body"]) {
      document.body.replaceWith(document.createElement("body"));
      actionMarkup(); vi.spyOn(window, "confirm").mockReturnValue(true);
      vi.useFakeTimers();
      try {
        const never = new Promise<Response>(() => {});
        const fetchMock = vi.spyOn(window, "fetch").mockReset().mockReturnValueOnce(phase === "headers" ? never : Promise.resolve({ok: true, json: () => never} as unknown as Response))
          .mockResolvedValue(success());
        await boot();
        if (action === "edit") click(".comment-edit-link");
        const control = action === "edit" ? ".comment-edit-save" : ".comment-delete-link";
        click(control); await vi.advanceTimersByTimeAsync(15000);
        expect(document.querySelector('[role="status"]')?.textContent).toContain("Could not");
        expect(fetchMock.mock.calls[0][1]?.signal?.aborted).toBe(true);
        click(control); await vi.advanceTimersByTimeAsync(0);
        expect(fetchMock).toHaveBeenCalledTimes(2);
        expect(action === "delete" ? document.querySelector("#c5") : document.querySelector(".comment-edit-form")).toBeNull();
      } finally { vi.clearAllTimers(); vi.useRealTimers(); }
    }
  });

  it.each([false, true])("scopes threaded reply/cancel to its object, missing form=%s", async (missing) => {
    document.body.innerHTML = [1,2].map((id) => `<div id="comments-${id}" class="comments" data-object-id="${id}">
      <ul><li class="comment-preview">Preview ${id}</li><li class="comment-wrapper" id="thread-${id}">
      <a class="comment-reply-link" data-comment-id="${id}01">Reply</a></li></ul></div>
      <form class="js-comments-form" data-object-id="${id}"><input name="object_pk" value="${id}">
      <input name="parent" value=""><textarea name="comment">Draft ${id}</textarea>
      <a class="comment-cancel-reply-link">Cancel</a></form>`).join("");
    await boot();
    const forms = Array.from(document.querySelectorAll("form"));
    if (missing) forms[1].remove();
    click("#thread-2 .comment-reply-link");
    expect(forms[0].closest(".comments")).toBeNull();
    expect(document.querySelector("#comments-1 .comment-preview")).not.toBeNull();
    expect((forms[0].elements.namedItem("comment") as HTMLTextAreaElement).value).toBe("Draft 1");
    if (missing) return;
    expect(forms[1].parentElement?.id).toBe("thread-2");
    expect(new FormData(forms[1]).get("parent")).toBe("201");
    expect(new FormData(forms[1]).get("object_pk")).toBe("2");
    click("#thread-2 .comment-cancel-reply-link");
    expect(forms[1].parentElement?.id).toBe("comments-form-orig-position-2");
    expect(new FormData(forms[1]).get("parent")).toBe("");
  });

  it("keeps a newer draft when its acknowledged edit awaits moderation, without offering impossible retries", async () => {
    actionMarkup(); const pending = deferred();
    const fetchMock = vi.spyOn(window, "fetch").mockReturnValue(pending.promise);
    await boot(); click(".comment-edit-link"); click(".comment-edit-save");
    const textarea = document.querySelector<HTMLTextAreaElement>(".comment-edit-textarea")!;
    textarea.value = "newer unsaved draft";
    pending.resolve(new Response(JSON.stringify({success: true, is_public: false,
      html: '<div id="c5"><div class="comment-text">moderated edit</div></div>'}), {status: 200}));
    await flush();
    expect(textarea.isConnected).toBe(true);
    expect(textarea.value).toBe("newer unsaved draft");
    expect(document.body.textContent).toContain("awaiting moderation");
    expect(document.body.textContent).toContain("draft is kept here to copy");
    expect(document.querySelector<HTMLButtonElement>(".comment-edit-save")!.disabled).toBe(true);
    click(".comment-edit-save");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  const postAndAnswer = async (answer: Record<string, unknown>, extraBody = "") => {
    document.body.innerHTML = `
      <div id="comments-1" class="comments empty"></div>
      <span id="comment-added-message-1" style="display:none"></span>
      ${extraBody}
      <form class="js-comments-form" action="/ajax" id="comment-form-1">
        <input type="hidden" name="object_pk" value="1" />
        <textarea name="comment">hello</textarea>
        <button type="submit" name="post">Post</button>
      </form>
    `;
    const fetchMock = vi.fn(async () => ({
      json: async () => ({
        success: true,
        object_id: "1",
        parent_id: null,
        comment_id: "42",
        use_threadedcomments: false,
        html: `<div id="c42" class="comment">held</div>`,
        ...answer,
      }),
    }) as Response);
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (globalThis as any).fetch = fetchMock;
    Object.defineProperty(document, "readyState", { value: "complete", configurable: true });
    vi.resetModules();
    await import("../comments/ajaxcomments");
    const form = document.querySelector("form.js-comments-form") as HTMLFormElement;
    const button = form.querySelector('button[name="post"]') as HTMLButtonElement;
    form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: button }));
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    return form;
  };

  const moderatedMessage = '<div id="comment-moderated-message-1" style="display:none"></div>';

  it("shows the approval notice and does not insert a held comment for visitors", async () => {
    const form = await postAndAnswer({ awaiting_approval: true }, moderatedMessage);
    expect(document.getElementById("comment-moderated-message-1")?.style.display).toBe("inline");
    expect(document.getElementById("comment-added-message-1")?.style.display).toBe("none");
    expect(document.getElementById("c42")).toBeNull();
    expect(document.getElementById("comments-1")?.classList.contains("empty")).toBe(true);
    expect((form.elements.namedItem("comment") as HTMLTextAreaElement).value).toBe("");
    // The notice itself is scrolled into view, at its own offset.
    const notice = document.getElementById("comment-moderated-message-1") as HTMLElement;
    vi.spyOn(notice, "getBoundingClientRect").mockReturnValue({ top: 777 } as DOMRect);
    await new Promise((resolve) => setTimeout(resolve, 300));
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    expect((window as any).scrollTo).toHaveBeenCalledWith({ top: 777 + window.scrollY - 40, behavior: "smooth" });
  });

  it("never falls back to the posted message for a held comment", async () => {
    await postAndAnswer({ awaiting_approval: true });
    expect(document.getElementById("comment-added-message-1")?.style.display).toBe("none");
    expect(document.getElementById("c42")).toBeNull();
  });

  it("inserts a held comment for staff, marked by the approval notice", async () => {
    await postAndAnswer({ awaiting_approval: true, is_moderated: true }, moderatedMessage);
    expect(document.getElementById("comment-moderated-message-1")?.style.display).toBe("inline");
    expect(document.getElementById("c42")).not.toBeNull();
  });

  it("shows the posted message for a published comment", async () => {
    await postAndAnswer({ awaiting_approval: false }, moderatedMessage);
    expect(document.getElementById("comment-added-message-1")?.style.display).toBe("inline");
    expect(document.getElementById("comment-moderated-message-1")?.style.display).toBe("none");
    expect(document.getElementById("c42")).not.toBeNull();
  });

  describe("focus", () => {
    const press = (form: HTMLFormElement) => {
      const button = form.querySelector('button[name="post"]') as HTMLButtonElement;
      button.focus();
      form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: button }));
    };
    const field = (form: HTMLFormElement) => form.elements.namedItem("comment") as HTMLTextAreaElement;

    it("goes on from the new comment", async () => {
      const form = await postAndAnswer({}, moderatedMessage);
      document.getElementById("c42")!.remove();
      field(form).value = "second";
      press(form);
      await flush();
      expect(document.activeElement).toBe(document.getElementById("c42"));
    });

    it("goes back to the form if the comment is held", async () => {
      const form = await postAndAnswer({ awaiting_approval: true }, moderatedMessage);
      field(form).value = "second";
      press(form);
      await flush();
      expect(document.activeElement).toBe(field(form));
    });

    it("stays where the reader has gone in the meantime", async () => {
      const form = await postAndAnswer({}, `<input id="search" />${moderatedMessage}`);
      field(form).value = "second";
      press(form);
      document.getElementById("search")!.focus();
      await flush();
      expect(document.activeElement?.id).toBe("search");
    });

    it("goes into the form after a click on reply", async () => {
      const form = await postAndAnswer({ awaiting_approval: true }, moderatedMessage);
      document.getElementById("comments-1")!.innerHTML =
        '<ul><li class="comment-wrapper"><div id="c7"><a class="comment-reply-link" data-comment-id="7" href="#c7">Reply</a></div></li></ul>';
      document.querySelector<HTMLElement>(".comment-reply-link")!.click();
      expect(document.querySelector("li.comment-wrapper")!.contains(form)).toBe(true);
      expect(document.activeElement).toBe(field(form));
    });
  });

  it("hides the message about the comment before when the next one is sent", async () => {
    const form = await postAndAnswer({ awaiting_approval: true }, moderatedMessage);
    const message = document.getElementById("comment-moderated-message-1") as HTMLElement;
    expect(message.style.display).toBe("inline");
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    (globalThis as any).fetch = vi.fn(async () => ({
      json: async () => ({ success: false, object_id: "1", errors: { comment: "Too long" } }),
    }) as Response);
    form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));
    await flush();
    expect(message.style.display).toBe("none");
  });

  describe("signature of a page that has been open for long", () => {
    const now = () => Math.floor(Date.now() / 1000);
    const signedForm = (objectPk: string, timestamp: number | string, hash: string) =>
      `<form class="js-comments-form" action="/post"><input type="hidden" name="content_type" value="cast.episode">
        <input type="hidden" name="object_pk" value="${objectPk}"><input type="hidden" name="timestamp" value="${timestamp}">
        <input type="hidden" name="security_hash" value="${hash}"><textarea name="comment">hello</textarea></form>`;
    const submit = async (timestamp: number | string, page: () => Promise<Response>) => {
      document.body.innerHTML = signedForm("7", timestamp, "old-hash");
      const fetchMock = vi.spyOn(window, "fetch")
        .mockImplementation((url) => (url === "/post" ? Promise.resolve(success()) : page()));
      await boot();
      const form = document.querySelector("form")!;
      form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true }));
      await flush(); await flush();
      const posts = fetchMock.mock.calls.filter(([url]) => url === "/post").map(([, init]) => init?.body as FormData);
      return { form, posts, pageLoads: fetchMock.mock.calls.length - posts.length };
    };

    it("is replaced by a new one for the same object before posting", async () => {
      const fresh = String(now());
      const { form, posts, pageLoads } = await submit(now() - 7300, async () =>
        new Response(signedForm("8", fresh, "other-hash") + signedForm("7", fresh, "new-hash")));
      expect(pageLoads).toBe(1);
      expect(posts).toHaveLength(1);
      expect([posts[0].get("timestamp"), posts[0].get("security_hash")]).toEqual([fresh, "new-hash"]);
      expect([posts[0].get("comment"), posts[0].get("object_pk")]).toEqual(["hello", "7"]);
      // The next comment on this page starts with the new signature.
      expect(new FormData(form).get("security_hash")).toBe("new-hash");
    });

    it("is kept while it is recent", async () => {
      const { posts, pageLoads } = await submit(now() - 60, async () => new Response(""));
      expect(pageLoads).toBe(0);
      expect(posts[0].get("security_hash")).toBe("old-hash");
    });

    it.each([
      ["the request fails", () => Promise.reject(new Error("offline"))],
      ["the page is an error", async () => new Response(signedForm("7", "1", "new-hash"), { status: 500 })],
      ["the page has no form for the object", async () => new Response(signedForm("8", "1", "new-hash"))],
      ["the form carries no signature", async () => new Response(signedForm("7", "", ""))],
    ])("is sent as it is when %s", async (_case, page) => {
      const old = String(now() - 7300);
      const { posts, pageLoads } = await submit(old, page as () => Promise<Response>);
      expect(pageLoads).toBe(1);
      expect([posts[0].get("timestamp"), posts[0].get("security_hash")]).toEqual([old, "old-hash"]);
    });
  });
});
