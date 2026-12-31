"""Pushes that wait for the link. They are sent in order and survive a restart.

Docker sends the layers first and the manifest last. The layers stay in the store, and the manifest
becomes an entry here. A background thread then delivers the layers and the manifest.
"""

import json
import os
import threading
import time

from rnoci.common import error_text, log, move_into_place, short
from rnoci.link import Denied, Unreachable
from rnoci.store import layers_in

FIELDS = ("repo", "reference", "digest", "type")


class Delivery:
    """Lets the thread that serves docker wait for the result."""

    def __init__(self):
        self.done = threading.Event()
        self.status = None
        self.message = b""


class Outbox:
    def __init__(self, store, link):
        self.store = store
        self.link = link
        self.deliveries = {}                 # entry name -> Delivery, while docker waits for it
        self.last_number = 0
        self.new_entry = threading.Event()
        threading.Thread(target=self._work, daemon=True).start()

    def add(self, repo, reference, digest, media_type):
        self.last_number = max(time.time_ns(), self.last_number + 1)     # sorts by age
        name = f"{self.last_number}.json"
        self.deliveries[name] = Delivery()
        temporary = self.store.path("uploads", name)
        with open(temporary, "w") as file:
            json.dump({"repo": repo, "reference": reference, "digest": digest, "type": media_type}, file)
        move_into_place(temporary, self.store.path("outbox", name))
        self.new_entry.set()
        return name

    def wait(self, name, seconds):
        """Return the finished Delivery, or None when the push has to wait for the link."""
        delivery = self.deliveries[name]
        deadline = time.time() + seconds
        while not delivery.done.wait(0.25):
            link_is_down = self.link.failures >= 2
            if link_is_down or time.time() > deadline:
                break
        del self.deliveries[name]
        return delivery if delivery.done.is_set() else None

    # ------------------------------------------------------------------ background thread

    def _work(self):
        while True:
            self.new_entry.clear()
            entries = self._read_entries()
            if not entries:
                self.new_entry.wait()
                continue

            name, entry = entries[0]
            if self._has_newer_push(entry, entries[1:]):
                self._finish(name, 201)
                continue
            try:
                status, message = self._deliver(entry)
                self._finish(name, status, message)
            except Unreachable:
                self.new_entry.wait(15)      # keep the entry and try again
            except Denied as error:
                self._finish(name, 403, str(error).encode())
            except Exception as error:
                self._finish(name, 502, str(error).encode())

    def _read_entries(self):
        entries = []
        for name in sorted(os.listdir(self.store.path("outbox"))):
            try:
                with open(self.store.path("outbox", name)) as file:
                    content = json.load(file)
                entries.append((name, {field: content[field] for field in FIELDS}))
            except (ValueError, KeyError, TypeError):
                self._finish(name, 400, b"this outbox entry cannot be read")
        return entries

    @staticmethod
    def _has_newer_push(entry, later_entries):
        """On a slow link, do not send a version that has been replaced already."""
        return any(later["repo"] == entry["repo"] and later["reference"] == entry["reference"]
                   for _, later in later_entries)

    def _deliver(self, entry):
        repo, reference = entry["repo"], entry["reference"]
        manifest, media_type = self.store.load_manifest(entry["digest"])
        for digest in layers_in(manifest):
            status, _, message = self.link.call("req", "HEAD", f"/v2/{repo}/blobs/{digest}", {}, b"")
            if status == 200:
                continue                     # the registry has this layer
            if status == 403:
                return status, message       # do not send a layer that will be refused
            if not os.path.exists(self.store.path("blobs", digest)):
                return 400, f"layer {digest} is neither here nor on the registry".encode()
            status, message = self.store.send_blob(repo, digest)
            if status != 201:
                return status, message

        status, _, message = self.link.call(
            "req", "PUT", f"/v2/{repo}/manifests/{reference}", {"Content-Type": media_type}, manifest)
        if status == 201:
            log(f"delivered {repo}:{short(reference)}")
        return status, message

    def _finish(self, name, status, message=b""):
        path = self.store.path("outbox", name)
        if status == 201:
            os.remove(path)
        else:
            log(f"push refused ({status}): {error_text(message)[:200]}")
            os.replace(path, self.store.path("failed", name))

        delivery = self.deliveries.get(name)
        if delivery:
            delivery.status, delivery.message = status, message
            delivery.done.set()


def list_queue(data_folder):
    """Print what `rnoci queue` shows."""
    for folder, state in (("outbox", "waiting"), ("failed", "refused")):
        path = os.path.join(data_folder, "cache", folder)
        for name in sorted(os.listdir(path)) if os.path.isdir(path) else []:
            try:
                with open(os.path.join(path, name)) as file:
                    entry = json.load(file)
                print(state, f"{entry['repo']}:{entry['reference']}")
            except (ValueError, KeyError, TypeError):
                print(state, f"{name} (cannot be read)")
