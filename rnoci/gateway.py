"""The gateway runs next to the registry and serves the proxies on the mesh.

It answers four requests. Each one can be repeated safely, because on a bad link the answer can
get lost after the work is done:

    req     a small registry request, such as reading a manifest or a part of a layer
    stat    how many bytes of this layer do you have already?
    put     here is the next part of the layer
    commit  that was all of it: check it and store it in the registry
"""

import os
import threading
import time

import RNS

from rnoci.common import (APP_NAME, BLOB_URL, LIST_URL, MANIFEST_URL, MAX_PART, digest_of, digest_of_file,
                          file_size, human_size, is_digest, is_name, load_identity, log, short)
from rnoci.registry import Registry
from rnoci.updates import pack_updates

FORGET_UPLOADS_AFTER = 7 * 24 * 3600

MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json"))


class Gateway:
    def __init__(self, registry, data_folder, allowed=(), public_read=False, announce_tags=True):
        self.registry = registry
        self.allowed = {bytes.fromhex(identity) for identity in allowed}
        self.public_read = public_read
        self.announce_tags = announce_tags

        self.uploads = os.path.join(data_folder, "incoming")
        os.makedirs(self.uploads, exist_ok=True)
        self.locks = {}                      # digest -> lock, so that parts are written one by one
        self.locks_guard = threading.Lock()

        self.updates = {}                    # (repo, tag) -> (digest, time)
        self.tag_changed = threading.Event()
        self.destination = None

    # ------------------------------------------------------------------ Reticulum side

    def start(self, identity):
        self.destination = RNS.Destination(
            identity, RNS.Destination.IN, RNS.Destination.SINGLE, APP_NAME, "gateway")
        self._serve("req", self.on_request)
        self._serve("stat", self.on_stat)
        self._serve("put", self.on_put)
        self._serve("commit", self.on_commit)
        log(f"gateway address: {self.destination.hash.hex()}")

    def _serve(self, name, handler):
        def respond(path, data, request_id, link_id, remote_identity, requested_at):
            return self.answer(name, handler, data, remote_identity)

        # We check access ourselves, so that a refused client hears why.
        self.destination.register_request_handler(
            name, response_generator=respond, allow=RNS.Destination.ALLOW_ALL)

    def answer(self, name, handler, data, remote_identity):
        try:
            if not self.may_use(name, data, remote_identity):
                return {"denied": True, "identified": remote_identity is not None}
            return {"ok": handler(*data)}
        except Exception as error:
            log(f"error while handling {name}: {error!r}")
            return {"error": str(error)[:200]}

    def may_use(self, name, data, remote_identity):
        if remote_identity is not None and remote_identity.hash in self.allowed:
            return True
        only_reads = name == "req" and data[0] in ("GET", "HEAD")
        return self.public_read and only_reads

    # ------------------------------------------------------------------ small requests

    def on_request(self, method, path, headers, body):
        path_only = path.partition("?")[0]
        manifest = MANIFEST_URL.fullmatch(path_only)
        blob = BLOB_URL.fullmatch(path_only)
        if not self.is_supported(method, path_only, headers):
            return [405, {}, b""]

        wanted = ("Accept", "Range", "Content-Type")
        headers = {name: value for name, value in headers.items() if name in wanted}
        limit = MAX_PART if blob else 8 * MAX_PART
        if method != "PUT":
            body = None
        status, answer_headers, answer = self.registry.request(method, path, headers, body, limit=limit)

        if method == "PUT" and status == 201:
            repo, reference = manifest.groups()
            log(f"pushed {repo}:{reference}")
            if not is_digest(reference):
                self.note_update(repo, reference, digest_of(body))
        return [status, answer_headers, answer]

    @staticmethod
    def is_supported(method, path, headers):
        if MANIFEST_URL.fullmatch(path):
            return method in ("GET", "HEAD", "PUT")
        if BLOB_URL.fullmatch(path):
            # Layers are read part by part. A whole one would block the link.
            return method == "HEAD" or (method == "GET" and "Range" in headers)
        return method == "GET" and LIST_URL.fullmatch(path) is not None

    # ------------------------------------------------------------------ uploads

    def on_stat(self, digest):
        return file_size(self._upload_path(digest))

    def on_put(self, digest, offset, data):
        """Append a part and return how much we have. The proxy continues from that number."""
        path = self._upload_path(digest)
        with self._lock_for(digest):
            received = file_size(path)
            if offset == received and len(data) <= MAX_PART:
                with open(path, "ab") as file:
                    file.write(data)
                received += len(data)
            return received

    def on_commit(self, repo, digest):
        if not is_name(repo):
            raise ValueError("bad repository name")
        path = self._upload_path(digest)
        with self._lock_for(digest):
            already_there = self.registry.request("HEAD", f"/v2/{repo}/blobs/{digest}")[0] == 200
            if already_there:
                if os.path.exists(path):
                    os.remove(path)
                return [201, {}, b""]
            if not os.path.exists(path):
                return [404, {}, b"nothing uploaded"]
            if digest_of_file(path) != digest:
                os.remove(path)
                return [400, {}, b"digest mismatch"]

            status, headers, body = self.registry.upload_blob(repo, digest, path)
            if status == 201:
                log(f"stored {short(digest)} ({human_size(file_size(path))}) in {repo}")
                os.remove(path)
            return [status, headers, body]

    def forget_old_uploads(self):
        for name in os.listdir(self.uploads):
            path = os.path.join(self.uploads, name)
            if time.time() - os.path.getmtime(path) > FORGET_UPLOADS_AFTER:
                os.remove(path)

    def _upload_path(self, digest):
        if not is_digest(digest):
            raise ValueError("bad digest")
        return os.path.join(self.uploads, digest.removeprefix("sha256:"))

    def _lock_for(self, digest):
        with self.locks_guard:
            return self.locks.setdefault(digest, threading.Lock())

    # ------------------------------------------------------------------ tag updates

    def note_update(self, repo, tag, digest):
        known_digest, _ = self.updates.get((repo, tag), (None, 0))
        if digest != known_digest:
            self.updates[(repo, tag)] = (digest, int(time.time()))
            self.tag_changed.set()

    def watch_tags(self, references, every):
        """Notice tags that change in the registry itself, for example after a push from CI."""
        while True:
            for reference in references:
                repo, _, tag = reference.rpartition(":")
                try:
                    status, headers, _ = self.registry.request(
                        "HEAD", f"/v2/{repo}/manifests/{tag}", {"Accept": MANIFEST_TYPES})
                    digest = headers.get("docker-content-digest", "")
                    if status == 200 and is_digest(digest):
                        self.note_update(repo, tag, digest)
                except Exception as error:
                    log(f"could not check {reference}: {error}")
            time.sleep(every)

    def announce_forever(self, every, at_least_apart):
        """Announce now, then after each change, and once in a while in case a message got lost."""
        while True:
            self.tag_changed.clear()
            updates = self.updates if self.announce_tags else {}
            self.destination.announce(app_data=pack_updates(updates))
            time.sleep(at_least_apart)
            self.tag_changed.wait(every)


def run_gateway(args):
    RNS.Reticulum(args.config, loglevel=args.loglevel)
    registry = Registry(args.registry, os.environ.get("REGISTRY_USER"),
                        os.environ.get("REGISTRY_PASSWORD"), args.ca_file)
    gateway = Gateway(registry, args.data, args.allow, args.public_read, announce_tags=not args.private)
    gateway.forget_old_uploads()
    gateway.start(load_identity(os.path.join(args.data, "gateway.identity")))
    log(f"registry: {registry.url}, clients allowed: {len(gateway.allowed)}")

    if args.track:
        threading.Thread(target=gateway.watch_tags, args=(args.track, args.poll), daemon=True).start()
    gateway.announce_forever(args.announce_every, args.announce_gap)
