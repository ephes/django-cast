"""A stand-in for Voxhelm behind real HTTP that follows its rules for uploads and jobs.

They come from Voxhelm's ``config/body_limit.py``, ``jobs/staging.py``, ``jobs/requests.py``
and ``jobs/submission.py`` (December 2026).
"""

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from .tasks_status_helpers import VALID_DOTE_ARTIFACT, VALID_PODLOVE_ARTIFACT, VALID_VTT_ARTIFACT

ARTIFACTS = {"podlove": VALID_PODLOVE_ARTIFACT, "dote": VALID_DOTE_ARTIFACT, "vtt": VALID_VTT_ARTIFACT}
AUDIO_SUFFIXES = (".flac", ".m4a", ".mp3", ".mpeg", ".mpga", ".oga", ".ogg", ".wav")
FRAMING_HEADROOM = 1024 * 1024
TOKEN = "secret-key"


class Refused(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


class FakeVoxhelm:
    def __init__(self):
        self.max_upload_bytes = 16 * 1024**3
        self.uploads = {}
        self.jobs = []
        self.requests = []
        self.lose_answer_to = ""  # The path whose next request is processed, but never answered.
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.handle(self)

            do_POST = do_GET

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    # HTTP

    def handle(self, http):
        self.requests.append(f"{http.command} {http.path}")
        try:
            if http.headers["Authorization"] != f"Bearer {TOKEN}":
                raise Refused("Invalid bearer token.", 401)
            status, answer = self.answer(http)
        except Refused as refusal:
            status = refusal.status
            answer = {"error": {"message": refusal.message, "type": "invalid_request_error"}}
            http.close_connection = True
        if self.lose_answer_to == http.path:
            self.lose_answer_to = ""
            http.close_connection = True
            return
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        http.send_response(status)
        http.send_header("Content-Length", str(len(body)))
        http.end_headers()
        http.wfile.write(body)

    def answer(self, http):
        if http.path == "/v1/uploads":
            return 201, self.stage(http)
        if http.path == "/v1/jobs":
            return self.submit(json.loads(http.rfile.read(int(http.headers["Content-Length"]))))
        kind, identifier = http.path.removeprefix("/v1/").split("/")
        if kind == "artifacts":
            return 200, ARTIFACTS[identifier]
        return 200, self.public(next(job for job in self.jobs if job["id"] == identifier))

    # POST /v1/uploads

    def stage(self, http):
        if http.headers["Content-Length"] is None:
            raise Refused("Staged uploads require a Content-Length header.", 411)
        length = int(http.headers["Content-Length"])
        if length > self.max_upload_bytes + FRAMING_HEADROOM:
            raise Refused("Request body exceeds the limit for this endpoint.", 413)
        boundary = http.headers["Content-Type"].removeprefix("multipart/form-data; boundary=").encode()
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            head += http.rfile.readline()
        assert head.startswith(b"--" + boundary + b'\r\nContent-Disposition: form-data; name="file"; filename="')
        filename = head.split(b'filename="')[1].split(b'"')[0].decode()
        content_type = head.split(b"Content-Type: ")[1].split(b"\r\n")[0].decode()
        tail = b"\r\n--" + boundary + b"--\r\n"
        size = missing = length - len(head) - len(tail)
        digest = hashlib.sha256()
        while missing:
            chunk = http.rfile.read(min(missing, 64 * 1024))
            if not chunk:
                raise Refused("The client disconnected.")
            digest.update(chunk)
            missing -= len(chunk)
        assert http.rfile.read(len(tail)) == tail
        if size > self.max_upload_bytes:
            raise Refused("Uploaded file exceeded the configured 0 MiB batch staging limit.")
        if not filename.endswith(AUDIO_SUFFIXES):
            raise Refused("Unsupported uploaded media type for batch staging.")
        if size == 0:
            raise Refused("Uploaded audio file is empty.")
        upload = {"id": str(uuid4()), "filename": filename, "content_type": content_type, "size_bytes": size}
        self.uploads[upload["id"]] = {**upload, "sha256": digest.hexdigest(), "job": None, "expired": False}
        return {**upload, "object": "staged_media"}

    # POST /v1/jobs

    def submit(self, payload):
        assert payload["priority"] in {"low", "normal", "high"}
        if payload["input"]["kind"] == "url":
            raise Refused("Media URL host is not allowed.")
        if "known_speakers" in payload.get("diarization", {}):
            raise Refused("Media URL host is not allowed.")
        # The priority and the context are no part of a job's identity.
        identity = {key: value for key, value in payload.items() if key not in {"priority", "context"}}
        for job in reversed(self.jobs):
            if job["state"] != "failed" and job["identity"] == identity:
                return 200, self.public(job)
        upload = self.uploads.get(payload["input"]["upload_id"])
        if upload is None:
            raise Refused("Unknown input.upload_id.")
        if upload["job"] is not None:
            raise Refused("input.upload_id has already been attached to a job.")
        if upload["expired"]:
            raise Refused("input.upload_id has expired. Stage the media again.")
        job = {"id": f"job-{len(self.jobs) + 1}", "state": "queued", "payload": payload, "identity": identity}
        self.jobs.append(job)
        upload["job"] = job["id"]
        return 201, self.public(job)

    @staticmethod
    def public(job):
        answer = {"id": job["id"], "state": job["state"]}
        if job["state"] == "succeeded":
            answer["result"] = {"artifacts": {name: f"/v1/artifacts/{name}" for name in ARTIFACTS}}
        if job["state"] == "failed":
            answer["error"] = {"message": "The worker failed."}
        return answer

    # What Voxhelm's workers do

    def succeed(self):
        self.jobs[-1]["state"] = "succeeded"
        del self.uploads[self.jobs[-1]["payload"]["input"]["upload_id"]]

    def fail(self, *, remote_worker):
        """A failed remote job releases its upload, a local one has already deleted it."""
        self.jobs[-1]["state"] = "failed"
        upload_id = self.jobs[-1]["payload"]["input"]["upload_id"]
        if remote_worker:
            self.uploads[upload_id]["job"] = None
        else:
            del self.uploads[upload_id]
