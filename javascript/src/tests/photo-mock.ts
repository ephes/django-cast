/* Requests that the test answers. */
export class FakeRequest extends EventTarget {
  static all: FakeRequest[] = [];
  upload = new EventTarget();
  status = 0;
  responseText = "";
  body!: FormData;
  headers: Record<string, string> = {};
  aborted = false;
  open() { FakeRequest.all.push(this); }
  setRequestHeader(name: string, value: string) { this.headers[name] = value; }
  send(body: FormData) { this.body = body; }
  abort() { this.aborted = true; this.answer(0, ""); }
  answer(status: number, content: object | string) {
    this.status = status;
    this.responseText = typeof content === "string" ? content : JSON.stringify(content);
    this.dispatchEvent(new Event("loadend"));
  }
}

export const running = () => FakeRequest.all.filter((request) => request.status === 0 && !request.aborted);
export const settled = () => new Promise((done) => setTimeout(done));

/* jsdom does not have it. */
export function addArrayBuffer() {
  Blob.prototype.arrayBuffer ??= function () {
    return new Promise((done) => {
      const reader = new FileReader();
      reader.onload = () => done(reader.result as ArrayBuffer);
      reader.readAsArrayBuffer(this);
    });
  };
}
