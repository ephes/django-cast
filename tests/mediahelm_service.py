"""A stand-in for the conversion service that answers over HTTP like its documentation says.

It converts only while ``machines_are_on``. Tests can let it refuse requests and lose its jobs.
"""

import json
import threading
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from uuid import uuid4

from PIL import Image

KEY = "secret-key-of-the-site"


def scaled(content, rendition):
    with Image.open(BytesIO(content)) as image:
        box = rendition.get("max") or (rendition.get("width", image.width), image.height)
        image = image.convert("RGB")
        image.thumbnail(box)
        output = BytesIO()
        image.save(output, rendition["format"])
    return {"width": image.width, "height": image.height}, output.getvalue()


class Service:
    def __init__(self):
        self.jobs = {}
        self.requests = []  # (method, path)
        self.bodies = []  # of the requests that create jobs
        self.machines_are_on = True
        self.failure = None  # what a job ends with: {"code": ..., "retry": ...}
        self.refusals = []  # (method, status, code, retry) for the next request with that method
        self.damages_downloads = False
        self.on_download = lambda: None

    def refuse(self, method, status, code="", *, retry=True):
        self.refusals.append((method, status, code, retry))

    def expire(self):
        self.jobs.clear()

    def count(self, method, ending=""):
        return sum(seen == method and path.endswith(ending) for seen, path in self.requests)

    def work(self, job):
        if job["state"] not in {"queued", "running"} or not self.machines_are_on:
            return
        if self.failure:
            job.update(state="failed", error=self.failure)
            return
        content = bytes(job["content"])
        if job["kind"] == "image":
            results = [scaled(content, rendition) for rendition in job["request"]["renditions"]]
        else:
            results = [({"width": 1920, "height": 1080, "duration": 10.0}, b"converted " + content)]
        job["results"] = [result for _, result in results]
        job["outputs"] = [
            {**size, "size": len(result), "sha256": sha256(result).hexdigest()} for size, result in results
        ]
        job["state"] = "succeeded"

    def answer(self, job):
        hidden = {"content", "results", "request"}
        shown = {name: value for name, value in job.items() if name not in hidden}
        return {**shown, "received": len(job["content"])}

    def handle(self, method, path, body, authorization):
        """Return status and body, which is JSON unless it is bytes."""
        self.requests.append((method, path))
        for refusal in self.refusals:
            if refusal[0] == method:
                self.refusals.remove(refusal)
                _, status, code, retry = refusal
                return status, {"error": {"code": code, "retry": retry}} if code else b"<h1>Proxy</h1>"
        if authorization != f"Bearer {KEY}":
            return 401, {"error": {"code": "unauthorized", "retry": False}}
        parts = path.partition("?")[0].strip("/").split("/")
        if method == "POST":
            return self.create(json.loads(body))
        job = self.jobs.get(parts[2])
        if method == "DELETE":
            self.jobs.pop(parts[2], None)
            return 204, b""
        if job is None:
            return 404, {"error": {"code": "not_found", "retry": False}}
        if method == "PUT":
            offset = int(path.partition("offset=")[2])
            if offset != len(job["content"]):
                return 409, {"error": {"code": "wrong_offset", "retry": True, "received": len(job["content"])}}
            job["content"] += body
            if len(job["content"]) == job["size"]:
                job["state"] = "queued"
            return 200, self.answer(job)
        if parts[-2] == "outputs":
            self.on_download()
            result = job["results"][int(parts[-1])]
            return 200, result[:-1] + b"?" if self.damages_downloads else result
        self.work(job)
        return 200, self.answer(job)

    def create(self, wanted):
        self.bodies.append(wanted)
        key, kind, size = (wanted.pop(name) for name in ("key", "kind", "size"))
        for job in self.jobs.values():
            if job["key"] == key:
                assert (job["kind"], job["size"], job["request"]) == (kind, size, wanted)
                return 200, self.answer(job)
        job = {"id": str(uuid4()), "key": key, "kind": kind, "size": size, "state": "waiting", "error": None}
        job.update(request=wanted, content=bytearray(), outputs=[])
        self.jobs[job["id"]] = job
        return 201, self.answer(job)


@contextmanager
def running_service():
    service = Service()

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, answer = service.handle(self.command, self.path, body, self.headers["Authorization"])
            content = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = do_PUT = do_DELETE = answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    service.url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield service
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
