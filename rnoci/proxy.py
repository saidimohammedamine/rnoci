"""The local registry that docker and Kubernetes talk to.

It speaks the part of the OCI distribution API that push and pull need:
https://github.com/opencontainers/distribution-spec/blob/main/spec.md
"""

import json
import os
import re
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import RNS

from rnoci.common import (ANSWER_WITHIN, BLOB_URL, LIST_URL, MANIFEST_URL, UPLOAD_URL, digest_of_file,
                          file_size, is_digest, load_identity, log, move_into_place, short)
from rnoci.link import Denied, GatewayLink, Unreachable
from rnoci.outbox import Outbox
from rnoci.store import Store
from rnoci.updates import UpdateListener

BLOCK = 1 << 20


class ProxyHandler(BaseHTTPRequestHandler):
    """Handles one request. The three attributes below are set once, when the proxy starts."""

    protocol_version = "HTTP/1.1"
    link = None
    store = None
    outbox = None

    # ------------------------------------------------------------------ finding the right method

    def handle_request(self):
        self.answer_started = False
        try:
            self.route()
        except ConnectionError:
            self.close_connection = True     # docker hung up
        except Exception as error:
            self.report(error)

    do_GET = do_HEAD = do_PUT = do_POST = do_PATCH = do_DELETE = handle_request

    def route(self):
        path, _, query = self.path.partition("?")
        reading = self.command in ("GET", "HEAD")

        if path in ("/v2", "/v2/") and reading:
            return self.reply(200, {"Content-Type": "application/json"}, b"{}")

        if match := MANIFEST_URL.fullmatch(path):
            if reading:
                return self.get_manifest(*match.groups())
            if self.command == "PUT":
                return self.put_manifest(*match.groups())

        if match := BLOB_URL.fullmatch(path):
            if self.command == "HEAD":
                return self.head_blob(*match.groups())
            if self.command == "GET":
                return self.get_blob(*match.groups())

        if match := UPLOAD_URL.fullmatch(path):
            repo, session = match.groups()
            if self.command == "POST" and not session:
                return self.start_upload(repo)
            if session:
                return self.continue_upload(repo, session, urllib.parse.parse_qs(query))

        if LIST_URL.fullmatch(path) and reading:
            return self.get_list()

        self.fail(405, "UNSUPPORTED", "not supported by rnoci")

    # ------------------------------------------------------------------ pull

    def get_manifest(self, repo, reference):
        if is_digest(reference):
            stored = self.store.load_manifest(reference)
            if stored:
                return self.send_manifest(reference, *stored)
        try:
            status, headers, manifest = self.link.call_now(
                "req", "GET", f"/v2/{repo}/manifests/{reference}", {"Accept": self.accepted_types()}, b"")
        except Unreachable:
            return self.get_manifest_offline(repo, reference)
        if status != 200:
            return self.reply(status, headers, manifest)

        media_type = headers.get("content-type", "application/octet-stream")
        digest = self.store.save_manifest(manifest, media_type)
        if not is_digest(reference):
            self.store.save_tag(repo, reference, digest)
        elif reference != digest:
            raise RuntimeError("manifest does not match its digest")
        self.send_manifest(digest, manifest, media_type)

    def get_manifest_offline(self, repo, reference):
        looks_for_signature = re.fullmatch(r"sha256-[0-9a-f]{64}.*", reference)
        if looks_for_signature:
            return self.fail(404, "MANIFEST_UNKNOWN", "optional signature data, not reachable")

        digest = None if is_digest(reference) else self.store.load_tag(repo, reference)
        stored = self.store.load_manifest(digest) if digest else None
        if stored:
            log(f"gateway unreachable, using the last known {repo}:{reference}")
            return self.send_manifest(digest, *stored)

        log(f"gateway unreachable, {repo}:{short(reference)} is not known here")
        if self.command == "HEAD":
            return self.reply(404)           # docker asks this before a push: "no" lets it go on
        self.fail(503, "UNAVAILABLE", "the gateway cannot be reached")

    def send_manifest(self, digest, manifest, media_type):
        self.reply(200, {"Content-Type": media_type, "Docker-Content-Digest": digest}, manifest)

    def accepted_types(self):
        return ", ".join(self.headers.get_all("Accept") or [])

    def head_blob(self, repo, digest):
        try:
            size = self.store.size_if_present(repo, digest)
        except Unreachable:
            size = None                      # docker is about to push: let it, we keep the layer
        if size is None:
            return self.fail(404, "BLOB_UNKNOWN", "blob unknown to registry")
        self.reply(200, self.blob_headers(digest, size))

    def get_blob(self, repo, digest):
        size = self.store.size_of(repo, digest)
        if size is None:
            return self.fail(404, "BLOB_UNKNOWN", "blob unknown to registry")

        start, end = self.requested_range(size)
        if start >= end and size > 0:
            return self.reply(416, {"Content-Range": f"bytes */{size}"})
        headers = self.blob_headers(digest, end - start)
        if "Range" in self.headers:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        self.send_head(206 if "Range" in self.headers else 200, headers)

        self.answer_started = True
        left = end - start
        if left:
            for data in self.store.read_blob(repo, digest, size, start):
                self.wfile.write(data[:left])
                left -= len(data)
                if left <= 0:
                    break

    def requested_range(self, size):
        """Start and end of the bytes docker wants. The end is not included."""
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if not wanted:
            return 0, size
        first, last = wanted.groups()
        end = min(size, int(last) + 1) if last else size
        return int(first), end

    @staticmethod
    def blob_headers(digest, length):
        return {"Content-Type": "application/octet-stream", "Content-Length": str(length),
                "Docker-Content-Digest": digest, "Accept-Ranges": "bytes"}

    def get_list(self):
        try:
            status, headers, body = self.link.call_now("req", "GET", self.path, {}, b"")
        except Unreachable:
            if "/referrers/" not in self.path:
                raise
            return self.fail(404, "NOT_FOUND", "optional signature data, not reachable")
        headers.pop("content-length", None)
        self.reply(status, headers, body)

    # ------------------------------------------------------------------ push

    def start_upload(self, repo):
        self.read_all()
        session = uuid.uuid4().hex
        open(self.store.path("uploads", session), "wb").close()
        self.reply(202, self.upload_headers(repo, session))

    def continue_upload(self, repo, session, query):
        upload = self.store.path("uploads", session)
        if not os.path.exists(upload):
            return self.fail(404, "BLOB_UPLOAD_UNKNOWN", "upload session not found")

        if self.command == "GET":
            return self.reply(204, self.upload_headers(repo, session))
        if self.command == "DELETE":
            os.remove(upload)
            return self.reply(204)
        if self.command not in ("PATCH", "PUT"):
            return self.fail(405, "UNSUPPORTED", "not supported by rnoci")

        with open(upload, "ab") as file:
            for data in self.read_body():
                file.write(data)
        if self.command == "PATCH":
            return self.reply(202, self.upload_headers(repo, session))
        self.finish_upload(repo, upload, query.get("digest", [""])[0])

    def finish_upload(self, repo, upload, digest):
        if not is_digest(digest) or digest_of_file(upload) != digest:
            os.remove(upload)
            return self.fail(400, "DIGEST_INVALID", "the upload does not match its sha256 digest")
        # Only store it for now. The outbox sends it when the manifest arrives.
        move_into_place(upload, self.store.path("blobs", digest))
        self.reply(201, {"Location": f"/v2/{repo}/blobs/{digest}", "Docker-Content-Digest": digest})

    def put_manifest(self, repo, reference):
        manifest = self.read_all()
        media_type = self.headers.get("Content-Type", "application/octet-stream")
        digest = self.store.save_manifest(manifest, media_type)
        if not is_digest(reference):
            self.store.save_tag(repo, reference, digest)
        elif reference != digest:
            return self.fail(400, "DIGEST_INVALID", "the manifest does not match its digest")

        name = self.outbox.add(repo, reference, digest, media_type)
        delivery = self.outbox.wait(name, ANSWER_WITHIN)
        if delivery is None:
            log(f"QUEUED {repo}:{short(reference)}, it will be sent when the link allows")
        elif delivery.status != 201:
            code = "DENIED" if delivery.status == 403 else "UNKNOWN"
            return self.fail(delivery.status, code, delivery.message.decode(errors="replace")[:300])
        self.reply(201, {"Location": f"/v2/{repo}/manifests/{digest}", "Docker-Content-Digest": digest})

    def upload_headers(self, repo, session):
        received = file_size(self.store.path("uploads", session))
        return {"Location": f"/v2/{repo}/blobs/uploads/{session}", "Docker-Upload-UUID": session,
                "Range": f"0-{max(received - 1, 0)}"}

    # ------------------------------------------------------------------ reading and answering

    def read_all(self):
        return b"".join(self.read_body())

    def read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            yield from self.read_chunked_body()
        else:
            yield from self.read_exactly(int(self.headers.get("Content-Length") or 0))

    def read_chunked_body(self):
        while True:
            size = int(self.rfile.readline().split(b";")[0], 16)
            if size == 0:
                break
            yield from self.read_exactly(size)
            self.rfile.readline()            # the line break after each chunk
        while self.rfile.readline().strip():
            pass                             # optional trailers

    def read_exactly(self, size):
        while size:
            data = self.rfile.read(min(size, BLOCK))
            if not data:
                raise ConnectionError("upload was cut")
            size -= len(data)
            yield data

    def reply(self, status, headers=None, body=b""):
        headers = {"Content-Length": str(len(body)), **(headers or {})}
        self.send_head(status, headers)
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_head(self, status, headers):
        self.send_response(status)
        self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()

    def fail(self, status, code, message):
        body = json.dumps({"errors": [{"code": code, "message": message}]}).encode()
        self.reply(status, {"Content-Type": "application/json"}, body)

    def report(self, error):
        log(f"{self.command} {self.path.partition('?')[0]}: {error}")
        self.close_connection = True
        if self.answer_started:
            return                           # too late for an error message, so cut the connection
        try:
            if isinstance(error, Denied):
                self.fail(403, "DENIED", str(error))
            elif isinstance(error, Unreachable):
                self.fail(503, "UNAVAILABLE", str(error))
            else:
                self.fail(502, "UNKNOWN", str(error))
        except ConnectionError:
            pass                             # docker hung up first

    def log_message(self, *_):
        pass                                 # one line per request would hide the useful ones


def run_proxy(args):
    RNS.Reticulum(args.config, loglevel=args.loglevel)
    identity = load_identity(os.path.join(args.data, "client.identity"))
    link = GatewayLink(args.gateway, identity, args.patience)
    store = Store(os.path.join(args.data, "cache"), link)
    ProxyHandler.link = link
    ProxyHandler.store = store
    ProxyHandler.outbox = Outbox(store, link)
    RNS.Transport.register_announce_handler(UpdateListener(args.gateway, args.exec))

    host, _, port = args.listen.rpartition(":")
    server = ThreadingHTTPServer((host, int(port)), ProxyHandler)
    server.daemon_threads = True
    log(f"this machine's identity: {identity.hash.hex()} (allow it on the gateway)")
    log(f"registry ready on {args.listen}")
    server.serve_forever()
