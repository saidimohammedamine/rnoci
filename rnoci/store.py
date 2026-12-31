"""Everything the proxy keeps on disk, and moving layers to and from the gateway.

    blobs       complete layers, checked against their digest
    partial     layers that are still being downloaded
    manifests   manifests, by digest
    tags        the last digest we saw for each tag, for when the link is down
    uploads     layers that docker is sending us right now
    outbox      pushes that wait for the link (see outbox.py)
    failed      pushes that the gateway refused
"""

import hashlib
import json
import os
import threading
import time
import uuid

from rnoci.common import (MAX_PART, digest_of, digest_of_file, file_size, human_size, is_digest, log,
                          move_into_place, short)

FOLDERS = ("blobs", "partial", "manifests", "tags", "uploads", "outbox", "failed")


def layers_in(manifest):
    """Digest and size of every blob a manifest needs. Empty for a multi-platform index."""
    content = json.loads(manifest)
    entries = list(content.get("layers") or [])
    if content.get("config"):
        entries.append(content["config"])
    return {entry["digest"]: int(entry["size"]) for entry in entries
            if is_digest(str(entry.get("digest"))) and not entry.get("urls")}


class Store:
    def __init__(self, folder, link):
        self.folder = folder
        self.link = link
        self.known_sizes = {}                # digest -> size, learned from manifests
        self.locks = {}
        self.locks_guard = threading.Lock()
        for name in FOLDERS:
            os.makedirs(os.path.join(folder, name), exist_ok=True)

    def path(self, folder, name=""):
        return os.path.join(self.folder, folder, name.removeprefix("sha256:"))

    # ------------------------------------------------------------------ downloading layers

    def size_of(self, repo, digest):
        """Size of a layer we are about to send to docker, or None if nobody has it."""
        if digest in self.known_sizes:
            return self.known_sizes[digest]
        return self.size_if_present(repo, digest)

    def size_if_present(self, repo, digest):
        """Like size_of(), but only trusts what is really here or in the registry."""
        if os.path.exists(self.path("blobs", digest)):
            return file_size(self.path("blobs", digest))
        status, headers, _ = self.link.call_now("req", "HEAD", f"/v2/{repo}/blobs/{digest}", {}, b"")
        return int(headers["content-length"]) if status == 200 else None

    def read_blob(self, repo, digest, size, start=0):
        """Yield a layer piece by piece, fetching what is missing."""
        complete, partial = self.path("blobs", digest), self.path("partial", digest)
        position = start
        while position < size:
            source = complete if os.path.exists(complete) else partial
            if file_size(source) <= position:
                self._fetch_next_part(repo, digest, size)
                continue
            try:
                with open(source, "rb") as file:
                    file.seek(position)
                    data = file.read(MAX_PART)
            except FileNotFoundError:
                continue                     # it was completed and moved a moment ago
            position += len(data)
            yield data

    def _fetch_next_part(self, repo, digest, size):
        complete, partial = self.path("blobs", digest), self.path("partial", digest)
        with self._lock_for(digest):
            if os.path.exists(complete):
                return                       # another request was faster
            received = file_size(partial)
            if received < size:
                received += self._download_part(repo, digest, partial, received, size)
            if received < size:
                return

            if digest_of_file(partial) != digest:
                os.remove(partial)
                raise RuntimeError(f"{short(digest)} arrived damaged, removed it")
            move_into_place(partial, complete)
            log(f"received {short(digest)} ({human_size(size)})")

    def _download_part(self, repo, digest, partial, start, size):
        end = min(start + self.link.part_size, size) - 1
        began = time.time()
        status, _, data = self.link.call(
            "req", "GET", f"/v2/{repo}/blobs/{digest}", {"Range": f"bytes={start}-{end}"}, b"")
        if status not in (200, 206) or len(data) != end - start + 1:
            raise RuntimeError(f"registry answered {status} for a part of {short(digest)}")
        self.link.adapt_part_size(len(data), time.time() - began)
        with open(partial, "ab") as file:
            file.write(data)
        return len(data)

    def _lock_for(self, digest):
        with self.locks_guard:
            return self.locks.setdefault(digest, threading.Lock())

    # ------------------------------------------------------------------ uploading layers

    def send_blob(self, repo, digest):
        """Send a layer to the gateway, starting from what it already has."""
        path = self.path("blobs", digest)
        size = file_size(path)
        position = self.link.call("stat", digest)
        if position:
            log(f"resuming {short(digest)} at {human_size(position)} of {human_size(size)}")
        if size == 0:
            self.link.call("put", digest, 0, b"")

        with open(path, "rb") as file:
            while position < size:
                file.seek(position)
                data = file.read(self.link.part_size)
                began = time.time()
                position = self.link.call("put", digest, position, data)
                self.link.adapt_part_size(len(data), time.time() - began)

        status, _, message = self.link.call("commit", repo, digest, timeout=900)
        if status == 201:
            log(f"sent {short(digest)} ({human_size(size)})")
        return status, message

    # ------------------------------------------------------------------ manifests and tags

    def save_manifest(self, manifest, media_type):
        self.known_sizes.update(layers_in(manifest))
        digest = digest_of(manifest)
        with open(self.path("manifests", digest) + ".type", "w") as file:
            file.write(media_type)
        temporary = self.path("uploads", uuid.uuid4().hex)
        with open(temporary, "wb") as file:
            file.write(manifest)
        move_into_place(temporary, self.path("manifests", digest))
        return digest

    def load_manifest(self, digest):
        """Return (manifest, media type), or None if we do not have it."""
        try:
            with open(self.path("manifests", digest), "rb") as file:
                manifest = file.read()
            with open(self.path("manifests", digest) + ".type") as file:
                return manifest, file.read()
        except FileNotFoundError:
            return None

    def save_tag(self, repo, tag, digest):
        with open(self._tag_path(repo, tag), "w") as file:
            file.write(digest)

    def load_tag(self, repo, tag):
        try:
            with open(self._tag_path(repo, tag)) as file:
                return file.read()
        except FileNotFoundError:
            return None

    def _tag_path(self, repo, tag):
        return self.path("tags", hashlib.sha256(f"{repo}:{tag}".encode()).hexdigest())
